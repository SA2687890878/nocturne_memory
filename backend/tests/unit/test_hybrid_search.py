from unittest.mock import AsyncMock

import pytest

from hybrid_search import (
    RRF_K,
    SEMANTIC_MAX_DISTANCE,
    _is_reliable_semantic,
    _rrf_order,
    search_with_semantic_fallback,
    should_try_semantic,
)
from db.search_terms import expand_query_for_semantic


class StubIndexer:
    def __init__(self, results):
        self.results = results
        self.calls = 0

    async def search(self, *args, **kwargs):
        self.calls += 1
        return self.results


def lexical_item(uri, match_type="strict"):
    return {
        "uri": uri,
        "domain": "core",
        "path": uri.split("://", 1)[-1],
        "priority": 2,
        "disclosure": None,
        "memory_id": 1,
        "summary": "summary",
        "summary_status": "VALID",
        "expandable": True,
        "snippet": "",
        "aliases": [],
        "match_type": match_type,
    }


def semantic_item(uri, distance=0.1):
    return {
        "uri": uri,
        "domain": "core",
        "path": uri.split("://", 1)[-1],
        "priority": 2,
        "disclosure": "when relevant",
        "memory_id": 2,
        "summary": "semantic summary",
        "summary_status": "VALID",
        "distance": distance,
    }


def test_should_try_semantic_only_when_lexical_is_weak():
    assert should_try_semantic([], 10) is True
    assert should_try_semantic([lexical_item("core://one")], 10) is True
    assert should_try_semantic([lexical_item("core://one"), lexical_item("core://two")], 10) is True
    assert should_try_semantic(
        [lexical_item(f"core://{index}") for index in range(3)], 10
    ) is False


@pytest.mark.asyncio
async def test_semantic_is_skipped_when_lexical_is_sufficient(monkeypatch):
    semantic_mock = AsyncMock(return_value=[semantic_item("core://semantic")])
    monkeypatch.setattr("hybrid_search.search_semantic_memories", semantic_mock)
    indexer = StubIndexer([lexical_item(f"core://{index}") for index in range(3)])

    results, lane = await search_with_semantic_fallback(
        indexer,
        "query",
        limit=10,
        domain=None,
        namespace="",
        include_obsolete=False,
        include_partial=False,
        include_snippets=False,
        semantic_enabled=True,
    )

    assert lane == "lexical"
    assert len(results) == 3
    semantic_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_semantic_candidates_are_fused_with_provenance(monkeypatch):
    monkeypatch.setattr(
        "hybrid_search.search_semantic_memories",
        AsyncMock(return_value=[semantic_item("core://semantic"), semantic_item("core://shared")]),
    )
    indexer = StubIndexer([lexical_item("core://shared")])

    results, lane = await search_with_semantic_fallback(
        indexer,
        "query",
        limit=10,
        domain=None,
        namespace="",
        include_obsolete=False,
        include_partial=False,
        include_snippets=False,
        semantic_enabled=True,
    )

    assert lane == "lexical+semantic"
    by_uri = {item["uri"]: item for item in results}
    assert by_uri["core://shared"]["match_type"] == "strict"
    assert by_uri["core://semantic"]["match_type"] == "semantic"
    # RRF: 词法第 1 名与语义第 1 名同分时，词法通道优先。
    assert len(results) == 2
    assert results[0]["uri"] == "core://shared"


def test_semantic_gate_boundary():
    assert _is_reliable_semantic({"distance": SEMANTIC_MAX_DISTANCE}) is True
    assert _is_reliable_semantic({"distance": SEMANTIC_MAX_DISTANCE + 0.001}) is False
    assert _is_reliable_semantic({}) is False


@pytest.mark.asyncio
async def test_far_semantic_candidates_are_dropped(monkeypatch):
    monkeypatch.setattr(
        "hybrid_search.search_semantic_memories",
        AsyncMock(return_value=[
            semantic_item("core://near", 1.10),
            semantic_item("core://far", 1.40),
        ]),
    )
    indexer = StubIndexer([lexical_item("core://lexical")])

    results, lane = await search_with_semantic_fallback(
        indexer,
        "query",
        limit=10,
        domain=None,
        namespace="",
        include_obsolete=False,
        include_partial=False,
        include_snippets=False,
        semantic_enabled=True,
    )

    assert lane == "lexical+semantic"
    assert [item["uri"] for item in results] == ["core://lexical", "core://near"]


@pytest.mark.asyncio
async def test_all_far_semantic_candidates_fall_back_to_lexical(monkeypatch):
    monkeypatch.setattr(
        "hybrid_search.search_semantic_memories",
        AsyncMock(return_value=[semantic_item("core://far", 1.40)]),
    )
    indexer = StubIndexer([lexical_item("core://only")])

    results, lane = await search_with_semantic_fallback(
        indexer,
        "query",
        limit=10,
        domain=None,
        namespace="",
        include_obsolete=False,
        include_partial=False,
        include_snippets=False,
        semantic_enabled=True,
    )

    assert lane == "lexical(semantic-gated)"
    assert [item["uri"] for item in results] == ["core://only"]


def test_rrf_tie_keeps_lexical_lane_first():
    assert _rrf_order([["core://z"], ["core://a"]], 2) == ["core://z", "core://a"]


@pytest.mark.asyncio
async def test_semantic_lane_is_not_claimed_when_it_adds_nothing(monkeypatch):
    monkeypatch.setattr(
        "hybrid_search.search_semantic_memories",
        AsyncMock(return_value=[semantic_item("core://same")]),
    )
    indexer = StubIndexer([lexical_item("core://same")])

    results, lane = await search_with_semantic_fallback(
        indexer,
        "query",
        limit=10,
        domain=None,
        namespace="",
        include_obsolete=False,
        include_partial=False,
        include_snippets=False,
        semantic_enabled=True,
    )

    assert lane == "lexical(semantic-no-new)"
    assert [item["uri"] for item in results] == ["core://same"]


@pytest.mark.asyncio
async def test_semantic_failure_falls_back_to_lexical(monkeypatch):
    monkeypatch.setattr(
        "hybrid_search.search_semantic_memories",
        AsyncMock(side_effect=RuntimeError("embedding API key is missing")),
    )
    indexer = StubIndexer([lexical_item("core://only")])

    results, lane = await search_with_semantic_fallback(
        indexer,
        "query",
        limit=10,
        domain=None,
        namespace="",
        include_obsolete=False,
        include_partial=False,
        include_snippets=False,
        semantic_enabled=True,
    )

    assert lane == "lexical(semantic-unavailable)"
    assert [item["uri"] for item in results] == ["core://only"]


@pytest.mark.asyncio
async def test_semantic_disabled_never_calls_embedding(monkeypatch):
    semantic_mock = AsyncMock(return_value=[semantic_item("core://semantic")])
    monkeypatch.setattr("hybrid_search.search_semantic_memories", semantic_mock)
    indexer = StubIndexer([])

    results, lane = await search_with_semantic_fallback(
        indexer,
        "query",
        limit=10,
        domain=None,
        namespace="",
        include_obsolete=False,
        include_partial=False,
        include_snippets=False,
        semantic_enabled=False,
    )

    assert lane == "lexical"
    assert results == []
    semantic_mock.assert_not_awaited()


def test_rrf_constant_matches_community_default():
    assert RRF_K == 60


def test_semantic_expansion_only_decorates_known_colloquial_phrases():
    original = "上一轮已经点头的范围，新会话能直接沿用继续做吗？"
    expanded = expand_query_for_semantic(original)

    assert expanded.startswith(original)
    assert "任务合同" in expanded


def test_semantic_expansion_keeps_unrelated_query_unchanged():
    query = "Nocturne 的本地数据库路径是什么"
    assert expand_query_for_semantic(query) == query


@pytest.mark.asyncio
async def test_semantic_lane_uses_expanded_query_while_lexical_keeps_original(
    monkeypatch,
):
    seen = {}
    semantic_mock = AsyncMock(return_value=[semantic_item("core://semantic")])
    monkeypatch.setattr("hybrid_search.search_semantic_memories", semantic_mock)

    class RecordingIndexer(StubIndexer):
        async def search(self, query, *args, **kwargs):
            seen["lexical_query"] = query
            return await super().search(query, *args, **kwargs)

    await search_with_semantic_fallback(
        RecordingIndexer([]),
        "上一轮已经点头的范围，新会话能直接沿用继续做吗？",
        limit=10,
        domain=None,
        namespace="",
        include_obsolete=False,
        include_partial=False,
        include_snippets=False,
        semantic_enabled=True,
    )

    assert seen["lexical_query"] == "上一轮已经点头的范围，新会话能直接沿用继续做吗？"
    assert "任务合同" in semantic_mock.await_args.args[0]
