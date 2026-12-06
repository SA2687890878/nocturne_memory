"""End-to-end 40-case evaluation through the production search path.

流程：
1. 用 SQLite backup API 把正式工作库复制到 .tmp/e2e（一致性快照，不碰原库）；
2. 把 DATABASE_URL 指向副本；
3. 用官方 sync_configured_vector_index 在副本旁建正规向量索引；
4. 通过生产函数 search_with_semantic_fallback 跑 40 条冻结盲测。

只读原库；所有写入都在 .tmp/e2e。
"""
from __future__ import annotations

import asyncio
import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE_DB = Path(r"E:\myPrivateSpace\记忆系统数据库\work\work-memory.db")
E2E_DIR = ROOT / ".tmp" / "e2e"
COPY_DB = E2E_DIR / "work-memory.db"
OUT_JSON = ROOT / ".tmp" / "recall_v4_e2e_eval.json"
NEG_PATH = ROOT / "docs" / "project" / "nvidia-embedding-negative-query-diagnostic.json"

BENCHMARKS = [
    "v3.2-independent-evaluation.json",
    "v3.2-fresh-paraphrase-diagnostic.json",
    "v3.2-second-independent-synthetic-diagnostic.json",
]


def copy_database() -> None:
    E2E_DIR.mkdir(parents=True, exist_ok=True)
    wal = SOURCE_DB.with_name(SOURCE_DB.name + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise SystemExit("source database has a non-empty WAL; checkpoint it and rerun")
    if COPY_DB.exists():
        COPY_DB.unlink()
    # shortcut: immutable read avoids journal files beside the live database;
    # revisit if the production database starts keeping a non-empty WAL.
    source = sqlite3.connect(
        f"file:{SOURCE_DB.as_posix()}?mode=ro&immutable=1", uri=True
    )
    target = sqlite3.connect(COPY_DB)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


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


async def main(gate: bool = False, min_recall: float = 0.90, min_mrr: float = 0.80) -> None:
    copy_database()
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{COPY_DB.as_posix()}"
    sys.path.insert(0, str(ROOT / "backend"))

    import config
    from db import close_db, get_db_manager, get_search_indexer, set_runtime_database_url
    from db.namespace import get_namespace
    from hybrid_search import search_with_semantic_fallback
    from semantic_sync import sync_configured_vector_index

    copy_url = f"sqlite+aiosqlite:///{COPY_DB.as_posix()}"
    # 进程级数据库覆盖：db/semantic_search 走 get_effective_database_url()。
    set_runtime_database_url(copy_url)
    # semantic_sync 直接调用 config.get("database_url")，这里一并重定向到副本。
    _original_get = config.get
    config.get = lambda key: copy_url if key == "database_url" else _original_get(key)
    manager = get_db_manager()
    await manager.init_db()
    sync_report = await sync_configured_vector_index()
    print("SYNC", json.dumps({k: sync_report.get(k) for k in
                              ("source", "target", "model", "dimensions",
                               "inserted", "updated", "unchanged", "deleted")},
                             ensure_ascii=False))

    cases = []
    for name in BENCHMARKS:
        payload = json.loads((ROOT / "docs" / "project" / name).read_text(encoding="utf-8"))
        for case in payload["cases"]:
            cases.append({**case, "benchmark": name})

    indexer = get_search_indexer()

    async def run_query(query):
        return await search_with_semantic_fallback(
            indexer,
            query,
            limit=10,
            domain=None,
            namespace=get_namespace(),
            include_obsolete=False,
            include_partial=False,
            include_snippets=False,
            semantic_enabled=bool(config.get("search_semantic_fallback")),
        )

    rankings = {}
    lanes = {}
    for case in cases:
        results, lane = await run_query(case["query"])
        rankings[case["id"]] = [item["uri"] for item in results]
        lanes[case["id"]] = lane

    negatives = json.loads(NEG_PATH.read_text(encoding="utf-8"))["cases"]
    negative_cases = []
    for case in negatives:
        results, lane = await run_query(case["query"])
        negative_cases.append({
            "id": case["id"],
            "query": case["query"],
            "lane": lane,
            "top10": [item["uri"] for item in results],
        })
    await close_db()

    semantic_false_accepts = [
        row for row in negative_cases
        if row["lane"] in ("lexical+semantic", "lexical(semantic-no-new)")
    ]
    report = {
        "benchmarks": BENCHMARKS,
        "case_count": len(cases),
        "sync": {k: sync_report.get(k) for k in
                 ("source", "target", "model", "dimensions",
                  "inserted", "updated", "unchanged", "deleted")},
        "metrics": metrics(cases, rankings),
        "semantic_lane_cases": sum(1 for lane in lanes.values() if lane == "lexical+semantic"),
        "negatives": {
            "count": len(negative_cases),
            "semantic_false_accept_count": len(semantic_false_accepts),
            "cases": negative_cases,
        },
        "cases": [
            {
                "id": case["id"],
                "benchmark": case["benchmark"],
                "query": case["query"],
                "expected_uri": case["expected_uri"],
                "lane": lanes[case["id"]],
                "rank": (rankings[case["id"]].index(case["expected_uri"]) + 1)
                if case["expected_uri"] in rankings[case["id"]] else None,
                "top10": rankings[case["id"]],
            }
            for case in cases
        ],
    }
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("E2E", json.dumps(report["metrics"], ensure_ascii=False),
          "semantic_lane_cases", report["semantic_lane_cases"])
    print("NEGATIVES", len(negative_cases), "semantic_false_accept",
          len(semantic_false_accepts))
    for row in report["cases"]:
        print(f"{row['id']:>3} rank={str(row['rank']):>4} lane={row['lane']:<28} {row['query']}")
    if gate:
        failures = []
        if report["metrics"]["recall_at_10"] < min_recall:
            failures.append(
                f"recall_at_10 {report['metrics']['recall_at_10']} < {min_recall}"
            )
        if report["metrics"]["mrr"] < min_mrr:
            failures.append(f"mrr {report['metrics']['mrr']} < {min_mrr}")
        if semantic_false_accepts:
            failures.append(
                f"{len(semantic_false_accepts)} OOD negative queries admitted semantic candidates"
            )
        if failures:
            print("GATE FAIL: " + "; ".join(failures))
            sys.exit(1)
        print(
            f"GATE PASS: recall_at_10={report['metrics']['recall_at_10']} "
            f"mrr={report['metrics']['mrr']} "
            f"negatives={len(negative_cases)} (thresholds {min_recall}/{min_mrr})"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--gate", action="store_true", help="低于阈值时以非零码退出")
    parser.add_argument("--min-recall", type=float, default=0.90)
    parser.add_argument("--min-mrr", type=float, default=0.80)
    args = parser.parse_args()
    asyncio.run(main(args.gate, args.min_recall, args.min_mrr))
