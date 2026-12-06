"""Frozen 40-case blind evaluation for Nocturne recall v4.

Read-only mirror of the production default search over a frozen baseline.
It uses the configured memory database and its current vector index, both
opened read-only, and applies the same semantic distance gate. The isolated
end-to-end script (recall_v4_e2e_eval.py) remains the authoritative gate
because it exercises the real search functions on a database snapshot.

Run from the repository root:
  .venv\\Scripts\\python.exe scripts\\experiments\\recall_v4_blind_eval.py
"""
from __future__ import annotations

import asyncio
import argparse
import json
import sqlite3
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

import config  # noqa: E402

_DATABASE_PREFIX = "sqlite+aiosqlite:///"
_database_url = str(config.get("database_url") or "")
if not _database_url.startswith(_DATABASE_PREFIX):
    raise SystemExit("blind eval requires a SQLite database_url")
SOURCE_DB = Path(unquote(_database_url[len(_DATABASE_PREFIX):]))
VECTOR_INDEX = SOURCE_DB.with_name("work-memory-vectors.db")
EMBED_CACHE = ROOT / ".tmp" / "nvidia_embedding_embedding_cache.db"
OUT_JSON = ROOT / ".tmp" / "recall_v4_blind_eval.json"

BENCHMARKS = [
    "v3.2-independent-evaluation.json",
    "v3.2-fresh-paraphrase-diagnostic.json",
    "v3.2-second-independent-synthetic-diagnostic.json",
]

import sqlite_vec  # noqa: E402
from db.search import (  # noqa: E402
    MAX_PARTIAL_FALLBACK_RESULTS,
    MIN_PARTIAL_MATCH_COVERAGE,
    SearchIndexer,
    _partial_match_coverage,
)
from db.search_terms import expand_query_alternatives, expand_query_for_semantic  # noqa: E402
from embedding import embed_texts  # noqa: E402
from hybrid_search import SEMANTIC_MAX_DISTANCE, _rrf_order, should_try_semantic  # noqa: E402

RRF_K = 60

FTS_SQL = """
SELECT sd.domain, sd.path, sd.node_uuid, sd.uri, sd.priority, sd.memory_id,
       sd.summary_content, sd.disclosure,
       bm25(search_documents_fts, 0.0, 0.0, 2.5, 0.0, 2.0, 2.5, 1.0, 1.0, 0.75) AS score
FROM search_documents sd
JOIN nodes n ON n.uuid = sd.node_uuid
JOIN search_documents_fts
  ON search_documents_fts.namespace = sd.namespace
 AND search_documents_fts.domain = sd.domain
 AND search_documents_fts.path = sd.path
WHERE search_documents_fts MATCH ?
  AND sd.namespace = ?
  AND n.lifecycle_status != 'obsolete'
ORDER BY score ASC, sd.priority ASC, length(sd.path) ASC
LIMIT ?
"""

FIELDS = ["domain", "path", "node_uuid", "uri", "priority", "memory_id",
          "summary_content", "disclosure", "score"]


def fts_rows(con, query, limit=10):
    match = SearchIndexer._to_sqlite_match_query(query)
    if not match:
        return []
    return [dict(zip(FIELDS, row)) for row in con.execute(FTS_SQL, (match, "", max(limit * 5, 50))).fetchall()]


def lexical_default(con, query, limit=10):
    """Current default search: strict AND plus curated aliases, no partial fallback."""
    strict = fts_rows(con, query, limit)
    strict_positions = {row["node_uuid"]: i for i, row in enumerate(strict)}
    seen = set()
    promoted = set()
    alias = []
    for alternative in expand_query_alternatives(query):
        for row in fts_rows(con, alternative, limit):
            node = row["node_uuid"]
            if node in seen:
                continue
            seen.add(node)
            position = strict_positions.get(node)
            if position == 0:
                continue
            if position is not None:
                promoted.add(node)
            alias.append(row)
    if promoted:
        strict = [row for row in strict if row["node_uuid"] not in promoted]
    rows = []
    if alias and strict:
        rows = strict[:1] + alias + strict[1:]
    else:
        rows = strict + alias

    deduped = []
    uris = set()
    for row in rows:
        if row["uri"] in uris:
            continue
        uris.add(row["uri"])
        deduped.append(row["uri"])
        if len(deduped) >= limit:
            break

    lanes = []
    if strict:
        lanes.append("strict")
    if alias:
        lanes.append("alias")
    return deduped, "+".join(lanes) or "none", strict


async def embed_queries(queries):
    cache = sqlite3.connect(EMBED_CACHE)
    import hashlib

    model = str((config.get("embedding") or {}).get("model") or "")
    keys = [hashlib.sha256((model + "\0query\0" + q).encode("utf-8")).hexdigest() for q in queries]
    found = {}
    for key in set(keys):
        row = cache.execute("SELECT vector_json FROM embeddings WHERE cache_key=?", (key,)).fetchone()
        if row:
            found[key] = json.loads(row[0])
    missing = [i for i, key in enumerate(keys) if key not in found]
    for start in range(0, len(missing), 12):
        indices = missing[start:start + 12]
        vectors = await embed_texts([queries[i] for i in indices], input_type="query")
        for i, vector in zip(indices, vectors):
            found[keys[i]] = vector
            cache.execute(
                "INSERT OR REPLACE INTO embeddings(cache_key,input_type,text_hash,vector_json,dimensions) "
                "VALUES(?,?,?,?,?)",
                (keys[i], "query", hashlib.sha256(queries[i].encode("utf-8")).hexdigest(),
                 json.dumps(vector, separators=(",", ":")), len(vector)),
            )
        cache.commit()
    cache.close()
    return [found[key] for key in keys]


def vector_rank(index, vector, limit=10):
    # 与生产 semantic_search 一样按 memory_id 去重，避免同一节点的别名路径重复占位。
    rows = index.execute(
        "SELECT m.uri, m.memory_id, v.distance "
        "FROM memory_vectors v JOIN memory_meta m ON m.rowid = v.rowid "
        "WHERE v.embedding MATCH ? AND k=? ORDER BY v.distance",
        (sqlite_vec.serialize_float32(vector), max(limit * 3, 20)),
    ).fetchall()
    seen = set()
    ranked = []
    for uri, memory_id, distance in rows:
        if memory_id in seen:
            continue
        seen.add(memory_id)
        if distance > SEMANTIC_MAX_DISTANCE:
            continue
        ranked.append(uri)
        if len(ranked) >= limit:
            break
    return ranked


def rrf(rankings, limit=10):
    scores = {}
    for ranking in rankings:
        for rank, uri in enumerate(ranking, 1):
            scores[uri] = scores.get(uri, 0.0) + 1.0 / (RRF_K + rank)
    return [uri for uri, _ in sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:limit]]


def metrics(cases, rankings):
    result = {}
    for k in (1, 3, 5, 10):
        result[f"recall_at_{k}"] = round(
            sum(c["expected_uri"] in rankings[c["id"]][:k] for c in cases) / len(cases), 4
        )
    result["mrr"] = round(
        sum(
            (1.0 / (rankings[c["id"]].index(c["expected_uri"]) + 1))
            if c["expected_uri"] in rankings[c["id"]] else 0.0
            for c in cases
        ) / len(cases),
        4,
    )
    return result


async def main(gate: bool = False, min_recall: float = 0.90, min_mrr: float = 0.80):
    cases = []
    for name in BENCHMARKS:
        payload = json.loads((ROOT / "docs" / "project" / name).read_text(encoding="utf-8"))
        for case in payload["cases"]:
            cases.append({**case, "benchmark": name})

    queries = [case["query"] for case in cases]
    query_vectors = await embed_queries([expand_query_for_semantic(q) for q in queries])

    fts_con = sqlite3.connect(
        f"file:{SOURCE_DB.as_posix()}?mode=ro&immutable=1", uri=True
    )
    vector_con = sqlite3.connect(
        f"file:{VECTOR_INDEX.as_posix()}?mode=ro&immutable=1", uri=True
    )
    vector_con.enable_load_extension(True)
    sqlite_vec.load(vector_con)

    lexical = {}
    vector = {}
    lanes = {}
    fts_strict_top = {}
    lexical_rows = {}
    for case, vector_value in zip(cases, query_vectors):
        lexical[case["id"]], lanes[case["id"]], strict_rows = lexical_default(fts_con, case["query"])
        vector[case["id"]] = vector_rank(vector_con, vector_value)
        fts_strict_top[case["id"]] = len(strict_rows)
        lexical_rows[case["id"]] = [
            {"uri": uri} for uri in lexical[case["id"]]
        ]

    fts_con.close()
    vector_con.close()

    hybrid = {case["id"]: rrf([lexical[case["id"]], vector[case["id"]]]) for case in cases}
    vector_only = {case["id"]: vector[case["id"]] for case in cases}
    v4_default = {}
    v4_lane = {}
    triggered = 0
    for case in cases:
        case_id = case["id"]
        lexical_uris = lexical[case_id]
        if should_try_semantic(lexical_rows[case_id], 10):
            triggered += 1
            semantic_uris = vector[case_id]
            if not semantic_uris:
                v4_default[case_id] = lexical_uris[:10]
                v4_lane[case_id] = "lexical(semantic-gated)"
                continue
            fused = _rrf_order([lexical_uris, semantic_uris], 10)
            v4_default[case_id] = fused
            v4_lane[case_id] = (
                "lexical+semantic"
                if any(uri not in set(lexical_uris) for uri in fused)
                else "lexical(semantic-no-new)"
            )
        else:
            v4_default[case_id] = lexical_uris[:10]
            v4_lane[case_id] = "lexical"

    report = {
        "benchmarks": BENCHMARKS,
        "case_count": len(cases),
        "rrf_k": RRF_K,
        "semantic_max_distance": SEMANTIC_MAX_DISTANCE,
        "lexical_default": {"metrics": metrics(cases, lexical)},
        "vector_only": {"metrics": metrics(cases, vector_only)},
        "hybrid_rrf": {"metrics": metrics(cases, hybrid)},
        "v4_default": {
            "metrics": metrics(cases, v4_default),
            "semantic_triggered_cases": triggered,
            "semantic_trigger_rate": round(triggered / len(cases), 4),
        },
        "cases": [
            {
                "id": case["id"],
                "benchmark": case["benchmark"],
                "query": case["query"],
                "expected_uri": case["expected_uri"],
                "lexical_lane": lanes[case["id"]],
                "lexical_strict_count": fts_strict_top[case["id"]],
                "lexical_rank": (lexical[case["id"]].index(case["expected_uri"]) + 1)
                if case["expected_uri"] in lexical[case["id"]] else None,
                "vector_rank": (vector[case["id"]].index(case["expected_uri"]) + 1)
                if case["expected_uri"] in vector[case["id"]] else None,
                "hybrid_rank": (hybrid[case["id"]].index(case["expected_uri"]) + 1)
                if case["expected_uri"] in hybrid[case["id"]] else None,
                "v4_rank": (v4_default[case["id"]].index(case["expected_uri"]) + 1)
                if case["expected_uri"] in v4_default[case["id"]] else None,
                "v4_lane": v4_lane[case["id"]],
            }
            for case in cases
        ],
    }

    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("LEXICAL", json.dumps(report["lexical_default"]["metrics"], ensure_ascii=False))
    print("VECTOR ", json.dumps(report["vector_only"]["metrics"], ensure_ascii=False))
    print("HYBRID ", json.dumps(report["hybrid_rrf"]["metrics"], ensure_ascii=False))
    print("V4_DEF ", json.dumps(report["v4_default"]["metrics"], ensure_ascii=False),
          "trigger_rate", report["v4_default"]["semantic_trigger_rate"])
    print("OUT", OUT_JSON.name)
    for row in report["cases"]:
        print(
            f"{row['id']:>3} lex={str(row['lexical_rank']):>4} "
            f"vec={str(row['vector_rank']):>4} hyb={str(row['hybrid_rank']):>4} "
            f"v4={str(row['v4_rank']):>4} "
            f"lane={row['lexical_lane']:<12} {row['query']}"
        )
    if gate:
        v4_metrics = report["v4_default"]["metrics"]
        failures = []
        if v4_metrics["recall_at_10"] < min_recall:
            failures.append(f"recall_at_10 {v4_metrics['recall_at_10']} < {min_recall}")
        if v4_metrics["mrr"] < min_mrr:
            failures.append(f"mrr {v4_metrics['mrr']} < {min_mrr}")
        if failures:
            print("GATE FAIL: " + "; ".join(failures))
            sys.exit(1)
        print(
            f"GATE PASS: recall_at_10={v4_metrics['recall_at_10']} "
            f"mrr={v4_metrics['mrr']} (thresholds {min_recall}/{min_mrr})"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--gate", action="store_true", help="低于阈值时以非零码退出")
    parser.add_argument("--min-recall", type=float, default=0.90)
    parser.add_argument("--min-mrr", type=float, default=0.80)
    args = parser.parse_args()
    asyncio.run(main(args.gate, args.min_recall, args.min_mrr))
