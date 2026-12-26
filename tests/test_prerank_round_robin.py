"""Round-robin 候选分配：多查询公平占位、去重、耗尽、cap 与边界。"""

from __future__ import annotations

from app.services.research.models import CandidateCard
from app.services.research.prerank import select_candidates_round_robin


def _card(
    url: str,
    *,
    keyword: str = "q1",
    positions=None,
    list_ord=None,
    is_video: bool = False,
    keywords=None,
) -> CandidateCard:
    return CandidateCard(
        url=url,
        keyword=keyword,
        title=url,
        is_video=is_video,
        list_ord=list_ord,
        keywords=list(keywords or []),
        source_positions=list(positions or []),
    )


def _pos(q: str, n: int) -> dict:
    return {"query": q, "list_ord": n}


def test_empty_input():
    assert select_candidates_round_robin([], limit=10) == []


def test_single_query_keeps_platform_order():
    cards = [
        _card(f"u{i}", keyword="q1", positions=[_pos("q1", i)], list_ord=i)
        for i in range(1, 4)
    ]
    out = select_candidates_round_robin(cards, limit=10)
    assert [c.url for c in out] == ["u1", "u2", "u3"]


def test_single_candidate():
    cards = [_card("u1", keyword="q1", positions=[_pos("q1", 1)])]
    out = select_candidates_round_robin(cards, limit=10)
    assert [c.url for c in out] == ["u1"]


def test_multi_query_round_robin():
    cards = []
    for q in ("q1", "q2", "q3"):
        for i in range(1, 4):
            cards.append(_card(f"{q}_{i}", keyword=q, positions=[_pos(q, i)]))
    out = select_candidates_round_robin(cards, limit=6)
    assert [c.url for c in out] == [
        "q1_1",
        "q2_1",
        "q3_1",
        "q1_2",
        "q2_2",
        "q3_2",
    ]


def test_query_order_uses_own_list_ord_not_pool_order():
    """队列内按该 query 自己的 list_ord 排序，与池内插入顺序无关。"""
    cards = [
        _card("a", keyword="q1", positions=[_pos("q1", 3)]),
        _card("b", keyword="q1", positions=[_pos("q1", 1)]),
        _card("c", keyword="q1", positions=[_pos("q1", 2)]),
    ]
    out = select_candidates_round_robin(cards, limit=10)
    assert [c.url for c in out] == ["b", "c", "a"]


def test_multi_query_hit_only_once():
    """同一笔记被多个查询召回 → 只输出一次。"""
    shared = _card("shared", keyword="q1", positions=[_pos("q1", 1), _pos("q2", 1)])
    only_q2 = _card("only2", keyword="q2", positions=[_pos("q2", 2)])
    out = select_candidates_round_robin([shared, only_q2], limit=10)
    urls = [c.url for c in out]
    assert urls.count("shared") == 1
    assert "only2" in urls


def test_duplicate_does_not_consume_slot():
    """多词命中的候选在后续轮次被跳过，后续候选补位。"""
    shared = _card("shared", keyword="q1", positions=[_pos("q1", 1), _pos("q2", 1)])
    q2_second = _card("q2b", keyword="q2", positions=[_pos("q2", 2)])
    q2_third = _card("q2c", keyword="q2", positions=[_pos("q2", 3)])
    out = select_candidates_round_robin([shared, q2_second, q2_third], limit=10)
    urls = [c.url for c in out]
    assert urls == ["shared", "q2b", "q2c"]


def test_exhausted_query_others_continue():
    cards = [
        _card("a1", keyword="q1", positions=[_pos("q1", 1)]),
        _card("b1", keyword="q2", positions=[_pos("q2", 1)]),
        _card("b2", keyword="q2", positions=[_pos("q2", 2)]),
        _card("b3", keyword="q2", positions=[_pos("q2", 3)]),
    ]
    out = select_candidates_round_robin(cards, limit=10)
    urls = [c.url for c in out]
    assert urls == ["a1", "b1", "b2", "b3"]


def test_invalid_candidates_skipped_and_backfilled():
    """视频 / 无 URL 被跳过，后续候选补位。"""
    cards = [
        _card("v1", keyword="q1", positions=[_pos("q1", 1)], is_video=True),
        _card("", keyword="q1", positions=[_pos("q1", 2)]),
        _card("ok1", keyword="q1", positions=[_pos("q1", 3)]),
        _card("ok2", keyword="q1", positions=[_pos("q1", 4)]),
    ]
    out = select_candidates_round_robin(cards, limit=10)
    assert [c.url for c in out] == ["ok1", "ok2"]


def test_video_exclusion_can_be_disabled():
    cards = [_card("v1", keyword="q1", positions=[_pos("q1", 1)], is_video=True)]
    assert select_candidates_round_robin(cards, limit=10, exclude_video=False) != []
    assert select_candidates_round_robin(cards, limit=10, exclude_video=True) == []


def test_cap_truncation():
    cards = []
    for q in ("q1", "q2"):
        for i in range(1, 6):
            cards.append(_card(f"{q}_{i}", keyword=q, positions=[_pos(q, i)]))
    out = select_candidates_round_robin(cards, limit=3)
    assert len(out) == 3
    assert [c.url for c in out] == ["q1_1", "q2_1", "q1_2"]


def test_max_pool_caps_below_limit():
    cards = [
        _card(f"u{i}", keyword="q1", positions=[_pos("q1", i)]) for i in range(1, 11)
    ]
    out = select_candidates_round_robin(cards, limit=10, max_pool=4)
    assert len(out) == 4


def test_non_positive_limit():
    cards = [_card("u1", keyword="q1", positions=[_pos("q1", 1)])]
    assert select_candidates_round_robin(cards, limit=0) == []
    assert select_candidates_round_robin(cards, limit=-1) == []


def test_source_positions_preserved():
    card = _card(
        "shared",
        keyword="q1",
        positions=[_pos("q1", 1), _pos("q2", 2)],
        keywords=["q1", "q2"],
    )
    out = select_candidates_round_robin([card], limit=10)
    assert len(out) == 1
    assert out[0].source_positions == [_pos("q1", 1), _pos("q2", 2)]
    assert out[0].keywords == ["q1", "q2"]


def test_explicit_query_order():
    """显式 queries 决定轮次顺序。"""
    cards = [
        _card("a", keyword="q1", positions=[_pos("q1", 1)]),
        _card("b", keyword="q2", positions=[_pos("q2", 1)]),
    ]
    out = select_candidates_round_robin(cards, limit=10, queries=["q2", "q1"])
    assert [c.url for c in out] == ["b", "a"]


def test_missing_list_ord_falls_back_to_pool_order():
    cards = [
        _card("x", keyword="q1", positions=[{"query": "q1"}]),
        _card("y", keyword="q1", positions=[{"query": "q1"}]),
    ]
    out = select_candidates_round_robin(cards, limit=10)
    assert [c.url for c in out] == ["x", "y"]


def test_card_without_source_positions_fallback():
    card = _card("z", keyword="q1")
    out = select_candidates_round_robin([card], limit=10)
    assert [c.url for c in out] == ["z"]
