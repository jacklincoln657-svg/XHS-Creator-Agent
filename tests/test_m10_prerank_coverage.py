"""M10a / M10b：搜索覆盖选取 + PreRank 两阶段名额分配。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import ResearchBrief
from app.services.research.budget import budget_from_tier
from app.services.research.models import CandidateCard
from app.services.research.pool import CandidatePool
from app.services.research.prerank import prerank_candidates
from app.services.retrieval_policy import (
    merge_search_keywords,
    select_brief_keywords_by_coverage,
)


def test_standard_max_deep_reads_is_40():
    """阶段五 A5：standard 深读预算 20 → 40；deep 24 → 48（恢复档位单调）。"""
    assert budget_from_tier("standard").max_deep_reads == 40
    assert budget_from_tier("fast").max_deep_reads == 5
    assert budget_from_tier("deep").max_deep_reads == 48


def test_pool_merges_keywords_on_url_dedup():
    pool = CandidatePool(cache_ttl_sec=60)
    assert pool.add(CandidateCard(url="https://x/1", keyword="hanser 推荐", list_likes=10))
    assert pool.add(CandidateCard(url="https://x/1", keyword="hanser 入坑", list_likes=10)) is False
    cards = pool.all_cards()
    assert len(cards) == 1
    assert cards[0].keyword == "hanser 推荐"
    assert "hanser 推荐" in cards[0].keywords
    assert "hanser 入坑" in cards[0].keywords


def test_m10b_phase1_gives_each_active_query_one_slot():
    cards = []
    # q1 高赞垄断；q2/q3 各有低赞候选
    for i in range(8):
        cards.append(
            CandidateCard(
                url=f"https://x/q1/{i}",
                keyword="q1",
                keywords=["q1"],
                author=f"A{i}",
                list_likes=1000 - i,
                title=f"q1 note {i}",
            )
        )
    cards.append(
        CandidateCard(
            url="https://x/q2/0",
            keyword="q2",
            keywords=["q2"],
            author="B0",
            list_likes=5,
            title="q2 note",
        )
    )
    cards.append(
        CandidateCard(
            url="https://x/q3/0",
            keyword="q3",
            keywords=["q3"],
            author="C0",
            list_likes=3,
            title="q3 note",
        )
    )
    selected, meta = prerank_candidates(
        cards, top_k=10, executed_queries=["q1", "q2", "q3"], return_meta=True
    )
    cov = meta["keyword_coverage"]
    assert cov["q1"]["deduped"] >= 1
    assert cov["q2"]["deduped"] >= 1
    assert cov["q3"]["deduped"] >= 1
    assert cov["q2"]["deep_read"] >= 1
    assert cov["q3"]["deep_read"] >= 1
    assert meta["phase1"] >= 3
    assert meta["phase2"] >= 1  # 第二阶段真的执行了
    # deep_read 合计 == 深读篇数
    assert sum(v["deep_read"] for v in cov.values()) == len(selected)


def test_m10b_cap_prevents_single_query_monopoly():
    cards = []
    for i in range(30):
        cards.append(
            CandidateCard(
                url=f"https://x/a/{i}",
                keyword="qa",
                keywords=["qa"],
                author=f"A{i}",
                list_likes=500 - i,
                title=f"a {i}",
            )
        )
    for i in range(5):
        cards.append(
            CandidateCard(
                url=f"https://x/b/{i}",
                keyword="qb",
                keywords=["qb"],
                author=f"B{i}",
                list_likes=10 - i,
                title=f"b {i}",
            )
        )
    selected, meta = prerank_candidates(
        cards, top_k=20, executed_queries=["qa", "qb"], return_meta=True
    )
    cov = meta["keyword_coverage"]
    total = len(selected)
    assert total <= 20
    assert cov["qa"]["deep_read"] <= total * 0.5 + 0.01 or cov["qa"]["deep_read"] <= 10
    assert cov["qb"]["deep_read"] >= 1
    assert sum(v["deep_read"] for v in cov.values()) == total


def test_m10b_does_not_pad_when_candidates_scarce():
    cards = [
        CandidateCard(url="https://x/1", keyword="q1", keywords=["q1"], list_likes=10, author="A"),
        CandidateCard(url="https://x/2", keyword="q2", keywords=["q2"], list_likes=9, author="B"),
        CandidateCard(url="https://x/3", keyword="q1", keywords=["q1"], list_likes=8, author="C"),
    ]
    selected = prerank_candidates(cards, top_k=20)
    assert len(selected) == 3  # 不强行凑满 20


def test_m10a_order_shuffle_keeps_set():
    brief = ResearchBrief(
        status="ready",
        subject="hanser",
        task_goal="写一篇 hanser 歌曲入门推荐，并核实代表作与听歌顺序",
        aliases=["hanser", "Hanser"],
        creation_goal="写一篇 hanser 歌曲入门推荐",
        research_request="核实代表作与常见听歌顺序",
        search_keywords=[
            "hanser 代表作",
            "hanser 推荐",
            "hanser 入坑",
            "hanser 翻唱",
            "hanser 演唱会",
            "hanser 周边",
        ],
        confidence="high",
        assistant_reply="ok",
    )
    kept1, dropped1 = select_brief_keywords_by_coverage(brief, max_queries=4)
    shuffled = list(reversed(brief.search_keywords))
    brief2 = brief.model_copy(update={"search_keywords": shuffled})
    kept2, dropped2 = select_brief_keywords_by_coverage(brief2, max_queries=4)
    # 允许 ≤1 个差异
    assert len(set(kept1) ^ set(kept2)) <= 1
    assert len(kept1) <= 4
    assert len(kept1) + len(dropped1) == 6


def test_m10a_does_not_fold_different_intents_sharing_subject():
    """「hanser 推荐」与「hanser 入坑」不得因前 2 字相同被折叠。"""
    brief = ResearchBrief(
        status="ready",
        subject="hanser",
        task_goal="入门推荐与听歌顺序",
        aliases=["hanser"],
        creation_goal="入门推荐",
        research_request="听歌顺序",
        search_keywords=["hanser 推荐", "hanser 入坑", "hanser 代表作", "hanser 翻唱"],
        confidence="high",
        assistant_reply="ok",
    )
    kept, dropped = select_brief_keywords_by_coverage(brief, max_queries=4)
    # 四个不同修饰 → 不应被折叠成更少
    assert len(kept) == 4
    assert not dropped
    assert "hanser 推荐" in kept
    assert "hanser 入坑" in kept


def test_m10a_merge_respects_cap_and_reports_dropped():
    brief = ResearchBrief(
        status="ready",
        subject="鹿乃",
        task_goal="写推荐文并核实代表作",
        aliases=["鹿乃"],
        search_keywords=[
            "鹿乃 是谁",
            "鹿乃 身份",
            "鹿乃 代表作",
            "鹿乃 翻唱 推荐",
            "鹿乃 听歌 顺序",
            "鹿乃 周边",
        ],
        creation_goal="写推荐文",
        research_request="代表作与听歌顺序",
        confidence="high",
        assistant_reply="ok",
    )
    dropped: list = []
    merged = merge_search_keywords(brief, None, max_queries=4, dropped_out=dropped)
    assert len(merged) <= 4
    assert dropped
    assert set(merged).isdisjoint(set(dropped))
    assert len(merged) + len(dropped) == 6
