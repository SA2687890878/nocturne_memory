"""默认搜索的语义兜底与融合。

设计目标（对应“稳定召回 + 省 token”）：
- 词法（FTS5 + 策展别名）仍是首选，命中充足时不调用 Embedding，避免额外成本；
- 只有词法结果为空或明显偏少时，才补一轮语义候选；
- 语义不可用（未配置密钥、索引缺失、API 失败）时静默回退到词法结果，不阻塞搜索；
- 两路用 RRF 融合，语义候选带 match_type="semantic"，调用方可以区分来源。
"""
from __future__ import annotations

import asyncio
from typing import Any

from db.search_terms import expand_query_for_semantic
from semantic_search import search_semantic_memories

# RRF 常数沿用社区常用值 60（mem0/Graphiti/Elastic 实践一致）。
RRF_K = 60

# 2026-12-06 用 nvidia/nemotron-3.5-embed-1b 在正式索引上标定：40 条正向目标
# 距离 0.980–1.300，20 条负向最近距离 1.277–1.358。取 1.27 可保留 39/40 正向、
# 拒绝 20/20 负向。换模型或距离度量后必须重新标定。
SEMANTIC_MAX_DISTANCE = 1.27


# 这些错误来自配置或索引状态，重试没有意义；其余错误按瞬时故障重试一次。
_PERMANENT_ERROR_HINTS = (
    "not configured",
    "not initialized",
    "requires a sqlite",
    "dimension",
    "integrity",
)


def _is_permanent_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(hint in message for hint in _PERMANENT_ERROR_HINTS)


def _is_reliable_semantic(candidate: dict[str, Any]) -> bool:
    distance = candidate.get("distance")
    return isinstance(distance, (int, float)) and distance <= SEMANTIC_MAX_DISTANCE


def _rrf_order(rankings: list[list[str]], limit: int) -> list[str]:
    scores: dict[str, float] = {}
    first_seen: dict[str, tuple[int, int]] = {}
    for lane, ranking in enumerate(rankings):
        for rank, uri in enumerate(ranking, 1):
            scores[uri] = scores.get(uri, 0.0) + 1.0 / (RRF_K + rank)
            first_seen.setdefault(uri, (lane, rank))
    return [
        uri
        for uri, _ in sorted(
            scores.items(),
            key=lambda item: (-item[1], first_seen[item[0]][0], first_seen[item[0]][1], item[0]),
        )[:limit]
    ]


def should_try_semantic(lexical_results: list[dict[str, Any]], limit: int) -> bool:
    """只在词法证据明显不足时触发语义，避免每次搜索都产生 Embedding 调用。"""
    if not lexical_results:
        return True
    return len(lexical_results) < min(max(limit, 1), 3)


def _semantic_item(candidate: dict[str, Any]) -> dict[str, Any]:
    summary = candidate.get("summary")
    path = str(candidate.get("path") or "")
    return {
        "domain": candidate.get("domain"),
        "path": path,
        "uri": candidate["uri"],
        "priority": candidate.get("priority"),
        "disclosure": candidate.get("disclosure"),
        "name": path.rsplit("/", 1)[-1] if path else candidate["uri"],
        "memory_id": candidate.get("memory_id"),
        "summary": summary or None,
        "summary_status": candidate.get("summary_status")
        or ("VALID" if summary else "MISSING"),
        "expandable": True,
        "snippet": "",
        "aliases": [],
        "match_type": "semantic",
        "distance": candidate.get("distance"),
    }


async def search_with_semantic_fallback(
    search_indexer: Any,
    query: str,
    *,
    limit: int,
    domain: str | None,
    namespace: str,
    include_obsolete: bool,
    include_partial: bool,
    include_snippets: bool,
    semantic_enabled: bool,
) -> tuple[list[dict[str, Any]], str]:
    """执行默认搜索；词法偏弱时补语义候选并融合。

    返回 (结果列表, 召回通道说明)。第二个值是 "lexical"、
    "lexical+semantic"、"lexical(semantic-no-new)"、
    "lexical(semantic-unavailable)" 或 "lexical(semantic-gated)"，便于诊断。
    """
    lexical = await search_indexer.search(
        query,
        limit,
        domain,
        namespace=namespace,
        include_obsolete=include_obsolete,
        include_partial=include_partial,
        include_snippets=include_snippets,
    )
    if not semantic_enabled or not should_try_semantic(lexical, limit):
        return lexical, "lexical"

    semantic = None
    for attempt in range(2):
        try:
            semantic = await search_semantic_memories(
                expand_query_for_semantic(query),
                limit=limit,
                namespace=namespace,
                domain=domain,
            )
            break
        except Exception as exc:
            if attempt == 0 and not _is_permanent_error(exc):
                await asyncio.sleep(0.5)
                continue
            # 语义通道是可选增强，任何配置/网络/索引问题都回退词法结果。
            return lexical, "lexical(semantic-unavailable)"
    if not semantic:
        return lexical, "lexical"

    semantic = [candidate for candidate in semantic if _is_reliable_semantic(candidate)]
    if not semantic:
        return lexical, "lexical(semantic-gated)"

    lexical_by_uri = {item["uri"]: item for item in lexical if item.get("uri")}
    semantic_by_uri = {item["uri"]: item for item in semantic if item.get("uri")}
    fused_uris = _rrf_order(
        [list(lexical_by_uri.keys()), list(semantic_by_uri.keys())], limit
    )

    fused: list[dict[str, Any]] = []
    for uri in fused_uris:
        if uri in lexical_by_uri:
            fused.append(lexical_by_uri[uri])
        elif uri in semantic_by_uri:
            fused.append(_semantic_item(semantic_by_uri[uri]))
    # 语义通道只有真正新增 URI 时才算贡献，否则不要虚报 "lexical+semantic"。
    semantic_added = any(uri not in lexical_by_uri for uri in fused_uris[:limit])
    return fused[:limit], "lexical+semantic" if semantic_added else "lexical(semantic-no-new)"
