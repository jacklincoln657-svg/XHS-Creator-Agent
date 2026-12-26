# -*- coding: utf-8 -*-
from app.services.research.models import CandidateCard
from app.services.research.pool import CandidatePool
from app.services.research.prerank import select_candidates_platform_order


def test_platform_order_keeps_insertion_order_and_skips_video():
    cards = [
        CandidateCard(
            url="u1",
            keyword="q1",
            title="a",
            list_likes=1,
            list_ord=1,
            source_positions=[{"query": "q1", "list_ord": 1}],
        ),
        CandidateCard(
            url="u2",
            keyword="q1",
            title="vid",
            is_video=True,
            list_likes=999,
            list_ord=2,
        ),
        CandidateCard(
            url="u3",
            keyword="q1",
            title="b",
            list_likes=2,
            list_ord=3,
        ),
    ]
    selected = select_candidates_platform_order(cards, limit=10, max_pool=100)
    assert [c.url for c in selected] == ["u1", "u3"]


def test_platform_order_respects_limit_and_max_pool():
    cards = [
        CandidateCard(url=f"u{i}", keyword="q", list_ord=i) for i in range(1, 20)
    ]
    selected = select_candidates_platform_order(cards, limit=5, max_pool=100)
    assert len(selected) == 5
    assert [c.url for c in selected] == [f"u{i}" for i in range(1, 6)]


def test_pool_merges_source_positions_across_queries():
    pool = CandidatePool()
    a = CandidateCard(
        url="https://x/1",
        keyword="q1",
        list_ord=2,
        source_positions=[{"query": "q1", "list_ord": 2}],
    )
    b = CandidateCard(
        url="https://x/1",
        keyword="q2",
        list_ord=5,
        source_positions=[{"query": "q2", "list_ord": 5}],
    )
    assert pool.add(a) is True
    assert pool.add(b) is False
    card = pool.all_cards()[0]
    assert "q1" in (card.keywords or [])
    assert "q2" in (card.keywords or [])
    qs = {p["query"] for p in card.source_positions}
    assert qs == {"q1", "q2"}
