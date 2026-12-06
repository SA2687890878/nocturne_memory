"""Read-only calibration of the semantic fallback distance gate.

Uses the configured (current) embedding model and the formal vector index in
read-only mode. Writes only to .tmp. Never touches the memory database.

Run from the repository root:
  .venv\\Scripts\\python.exe scripts\\experiments\\calibrate_semantic_gate.py
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

import sqlite_vec  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

import config  # noqa: E402
from db.search_terms import expand_query_for_semantic  # noqa: E402
from embedding import embed_texts  # noqa: E402

NEG_PATH = ROOT / "docs" / "project" / "nvidia-embedding-negative-query-diagnostic.json"
BENCHMARKS = [
    "v3.2-independent-evaluation.json",
    "v3.2-fresh-paraphrase-diagnostic.json",
    "v3.2-second-independent-synthetic-diagnostic.json",
]
OUT_PATH = ROOT / ".tmp" / "semantic_gate_calibration.json"
TOP_K = 10


def database_paths() -> tuple[Path, Path]:
    url = make_url(str(config.get("database_url")))
    database = Path(url.database)
    return database, database.with_name("work-memory-vectors.db")


def load_cases() -> tuple[list[dict], list[dict]]:
    negatives = json.loads(NEG_PATH.read_text(encoding="utf-8"))["cases"]
    positives = []
    for name in BENCHMARKS:
        payload = json.loads((ROOT / "docs" / "project" / name).read_text(encoding="utf-8"))
        positives.extend(payload["cases"])
    return negatives, positives


def nearest(con: sqlite3.Connection, vector: list[float], limit: int = TOP_K):
    rows = con.execute(
        "SELECT m.uri, m.memory_id, v.distance "
        "FROM memory_vectors v JOIN memory_meta m ON m.rowid = v.rowid "
        "WHERE v.embedding MATCH ? AND k=? ORDER BY v.distance",
        (sqlite_vec.serialize_float32(vector), max(limit * 3, 30)),
    ).fetchall()
    seen = set()
    ranked = []
    for uri, memory_id, distance in rows:
        if memory_id in seen:
            continue
        seen.add(memory_id)
        ranked.append({"uri": uri, "distance": float(distance)})
        if len(ranked) >= limit:
            break
    return ranked


def sweep(pos: list[float], neg: list[float]) -> list[dict]:
    thresholds = sorted({round(1.10 + i * 0.005, 3) for i in range(61)})
    rows = []
    for threshold in thresholds:
        rows.append({
            "max_l2": threshold,
            "positive_accept": round(sum(d <= threshold for d in pos) / len(pos), 4),
            "negative_false_accept": round(sum(d <= threshold for d in neg) / len(neg), 4),
        })
    return rows


async def main() -> None:
    database, index_path = database_paths()
    print("database", database.is_file(), "index", index_path.is_file())
    negatives, positives = load_cases()
    print("cases", len(positives), "negatives", len(negatives))

    con = sqlite3.connect(
        "file:" + index_path.as_posix() + "?mode=ro&immutable=1", uri=True
    )
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    print("meta_count", con.execute("SELECT COUNT(*) FROM memory_meta").fetchone()[0])
    print("namespaces", con.execute(
        "SELECT namespace, COUNT(*) FROM memory_meta GROUP BY namespace").fetchall())
    print("models", con.execute(
        "SELECT model_name, COUNT(*) FROM index_state GROUP BY model_name").fetchall()
        if con.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='index_state'").fetchone()[0]
        else "no index_state")

    queries = [c["query"] for c in positives] + [c["query"] for c in negatives]
    expanded = [expand_query_for_semantic(q) for q in queries]
    vectors: list[list[float]] = []
    for start in range(0, len(expanded), 10):
        vectors.extend(await embed_texts(expanded[start:start + 10], input_type="query"))
    print("embedded", len(vectors))

    pos_rows, neg_rows = [], []
    for case, vector in zip(positives, vectors[:len(positives)]):
        ranked = nearest(con, vector)
        rank = next((i + 1 for i, item in enumerate(ranked)
                     if item["uri"] == case["expected_uri"]), None)
        target = next((item["distance"] for item in ranked
                       if item["uri"] == case["expected_uri"]), None)
        pos_rows.append({
            "id": case.get("id"), "query": case["query"],
            "expected_uri": case["expected_uri"], "rank": rank,
            "target_distance": target,
            "nearest_distance": ranked[0]["distance"] if ranked else None,
            "nearest_uri": ranked[0]["uri"] if ranked else None,
        })
    for case, vector in zip(negatives, vectors[len(positives):]):
        ranked = nearest(con, vector)
        neg_rows.append({
            "id": case.get("id"), "query": case["query"],
            "nearest_distance": ranked[0]["distance"] if ranked else None,
            "nearest_uri": ranked[0]["uri"] if ranked else None,
            "top3": ranked[:3],
        })

    con.close()
    pos_dist = [r["target_distance"] for r in pos_rows if r["target_distance"] is not None]
    neg_dist = [r["nearest_distance"] for r in neg_rows if r["nearest_distance"] is not None]
    report = {
        "model": (config.get("embedding") or {}).get("model"),
        "positive_count": len(pos_rows),
        "positive_target_found": len(pos_dist),
        "negative_count": len(neg_rows),
        "positive_target_min": min(pos_dist) if pos_dist else None,
        "positive_target_max": max(pos_dist) if pos_dist else None,
        "negative_nearest_min": min(neg_dist) if neg_dist else None,
        "negative_nearest_max": max(neg_dist) if neg_dist else None,
        "sweep": sweep(pos_dist, neg_dist),
        "positives": pos_rows,
        "negatives": neg_rows,
    }
    OUT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("POS", report["positive_target_min"], report["positive_target_max"], len(pos_dist))
    print("NEG", report["negative_nearest_min"], report["negative_nearest_max"], len(neg_dist))
    for row in report["sweep"]:
        if row["max_l2"] in {1.20, 1.22, 1.23, 1.24, 1.25, 1.26, 1.27, 1.28, 1.30}:
            print("T", row)


if __name__ == "__main__":
    asyncio.run(main())
