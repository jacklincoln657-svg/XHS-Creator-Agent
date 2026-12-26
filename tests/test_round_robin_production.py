"""阶段三：Round-robin 生产接线验收单测。

覆盖验收 6 项：
1. 是否真的使用每个查询自己的 list_ord
2. 多查询重复是否正确去重
3. Q2、Q3、Q4 是否真正参与正文采集
4. 各查询实际分配了多少正文采集名额
5. 完整 source_positions 是否能从 Recall 保留到观测结果
6. _crawl_opencli 和 _crawl_playwright 是否保持原行为

外加：不扩大 deep_quota、不增加分页、Hybrid 专用隔离。
"""

from __future__ import annotations

import inspect
from typing import Any, Dict, List, Optional

import pytest

from app.models.schemas import SearchCrawlRequest
from app.services.local_site_crawler_service import XHSCrawler
from app.services.research.models import CandidateCard
from app.services.research.prerank import (
    build_round_robin_allocation,
    select_candidates_platform_order,
    select_candidates_round_robin,
)


# ─────────────────────────────────────────────────────────────────────
# 测试工具
# ─────────────────────────────────────────────────────────────────────


def _card(
    url: str,
    *,
    query: str,
    list_ord: int,
    title: str = "t",
    is_video: bool = False,
    extra_queries: Optional[List[str]] = None,
) -> CandidateCard:
    """构造带 source_positions 的候选。

    extra_queries：该候选同时被这些查询命中（模拟跨查询重复）。
    """
    sps = [{"query": query, "list_ord": list_ord}]
    if extra_queries:
        sps.extend({"query": q, "list_ord": list_ord} for q in extra_queries)
    kws = [query] + list(extra_queries or [])
    return CandidateCard(
        url=url,
        keyword=query,
        title=title,
        is_video=is_video,
        list_ord=list_ord,
        keywords=kws,
        source_positions=sps,
    )


def _crawler() -> XHSCrawler:
    req = SearchCrawlRequest(
        keywords=["Q1", "Q2", "Q3", "Q4"],
        target_count=20,
        budget_tier="standard",
        skip_intent_gate=True,
    )
    return XHSCrawler(req)


def _seed_pool(crawler: XHSCrawler, cards: List[CandidateCard]) -> None:
    """把候选灌进 CandidatePool（模拟 Recall 后的池状态）。"""
    for c in cards:
        crawler.pool.extend([c], limit=100)
    crawler.used_keywords = ["Q1", "Q2", "Q3", "Q4"]


# ─────────────────────────────────────────────────────────────────────
# 验收 1：使用每个查询自己的 list_ord
# ─────────────────────────────────────────────────────────────────────


def test_rr_uses_each_query_own_list_ord():
    """验收 1：每查询按自身 list_ord 建队列，不依赖池内插入序。"""
    # 池内插入序：Q1 的第 3 篇先出现
    cards = [
        _card("https://x/1", query="Q1", list_ord=3),
        _card("https://x/2", query="Q1", list_ord=1),
        _card("https://x/3", query="Q1", list_ord=2),
    ]
    out = select_candidates_round_robin(cards, limit=3)
    assert [c.url for c in out] == ["https://x/2", "https://x/3", "https://x/1"]
    assert [c.list_ord for c in out] == [1, 2, 3]


def test_rr_production_wiring_uses_own_list_ord():
    """验收 1（生产路径）：_prerank_with_coverage(mode=round_robin) 按自身序。"""
    crawler = _crawler()
    cards = [
        _card("https://x/a", query="Q1", list_ord=3),
        _card("https://x/b", query="Q1", list_ord=1),
        _card("https://x/c", query="Q1", list_ord=2),
    ]
    _seed_pool(crawler, cards)
    ranked = crawler._prerank_with_coverage(3, mode="round_robin")
    assert [c.url for c in ranked] == ["https://x/b", "https://x/c", "https://x/a"]


# ─────────────────────────────────────────────────────────────────────
# 验收 2：多查询重复正确去重
# ─────────────────────────────────────────────────────────────────────


def test_rr_multi_query_hit_only_once():
    """验收 2：同一 URL 被多查询命中只输出一次。"""
    cards = [
        _card("https://x/dup", query="Q1", list_ord=1, extra_queries=["Q2"]),
        _card("https://x/u1", query="Q1", list_ord=2),
        _card("https://x/u2", query="Q2", list_ord=1),
    ]
    out = select_candidates_round_robin(cards, limit=10)
    urls = [c.url for c in out]
    assert len(urls) == len(set(urls))
    assert "https://x/dup" in urls


def test_rr_duplicate_consumes_one_slot_and_fills():
    """验收 2：重复候选被前轮取走后，后续候选补位（不浪费名额）。"""
    cards = [
        _card("https://x/dup", query="Q1", list_ord=1, extra_queries=["Q2"]),
        _card("https://x/q2a", query="Q2", list_ord=2),
        _card("https://x/q3a", query="Q3", list_ord=1),
    ]
    out = select_candidates_round_robin(
        cards, limit=3, queries=["Q1", "Q2", "Q3"]
    )
    urls = [c.url for c in out]
    assert len(urls) == 3
    assert len(set(urls)) == 3
    assert "https://x/q2a" in urls
    assert "https://x/q3a" in urls


def test_rr_production_dedupe_across_queries():
    """验收 2（生产路径）：多查询重复在生产接线下去重。"""
    crawler = _crawler()
    cards = [
        _card("https://x/dup", query="Q1", list_ord=1, extra_queries=["Q3"]),
        _card("https://x/q2a", query="Q2", list_ord=1),
        _card("https://x/q3a", query="Q3", list_ord=2),
    ]
    _seed_pool(crawler, cards)
    ranked = crawler._prerank_with_coverage(10, mode="round_robin")
    urls = [c.url for c in ranked]
    assert len(urls) == len(set(urls))
    assert len(urls) == 3


# ─────────────────────────────────────────────────────────────────────
# 验收 3：Q2、Q3、Q4 真正参与正文采集
# ─────────────────────────────────────────────────────────────────────


def test_rr_later_queries_get_quota():
    """验收 3：后执行的查询不再零名额。

    对照组用「Q1 先占满池」的构造（platform_order 下 Q2/Q3/Q4 为 0），
    证明 Round-robin 修复了该问题。
    """
    # 构造：Q1 召回 12 篇并先入池 → platform_order 名额 8 全被 Q1 吃掉
    cards: List[CandidateCard] = []
    for oi in range(1, 13):
        cards.append(_card(f"https://x/Q1-{oi}", query="Q1", list_ord=oi))
    for q in ("Q2", "Q3", "Q4"):
        for oi in range(1, 4):
            cards.append(_card(f"https://x/{q}-{oi}", query=q, list_ord=oi))

    platform = select_candidates_platform_order(cards, limit=8)
    platform_qs = {c.keyword for c in platform}
    assert platform_qs == {"Q1"}          # 先执行的查询吃光名额
    assert "Q2" not in platform_qs
    assert "Q3" not in platform_qs
    assert "Q4" not in platform_qs

    rr = select_candidates_round_robin(
        cards, limit=8, queries=["Q1", "Q2", "Q3", "Q4"]
    )
    rr_qs = {c.keyword for c in rr}
    assert "Q1" in rr_qs
    assert "Q2" in rr_qs
    assert "Q3" in rr_qs
    assert "Q4" in rr_qs
    # 名额未被浪费：恰好 8 篇
    assert len(rr) == 8


def test_rr_production_later_queries_participate():
    """验收 3（生产路径）：Q2/Q3/Q4 真正获得名额。"""
    crawler = _crawler()
    cards: List[CandidateCard] = []
    for q in ["Q1", "Q2", "Q3", "Q4"]:
        for oi in range(1, 4):
            cards.append(_card(f"https://x/{q}-{oi}", query=q, list_ord=oi))
    _seed_pool(crawler, cards)

    ranked = crawler._prerank_with_coverage(8, mode="round_robin")
    hit = {c.keyword for c in ranked}
    assert {"Q1", "Q2", "Q3", "Q4"} <= hit

    alloc = crawler._round_robin_alloc_obs
    assert alloc["zero_quota_queries"] == []
    per = {p["query"]: p for p in alloc["per_query"]}
    for q in ("Q1", "Q2", "Q3", "Q4"):
        assert per[q]["selected_count"] > 0


# ─────────────────────────────────────────────────────────────────────
# 验收 4：各查询实际分配的名额
# ─────────────────────────────────────────────────────────────────────


def test_rr_allocation_counts():
    """验收 4：观测记录每查询的召回数与实际名额。"""
    crawler = _crawler()
    cards = [
        _card("https://x/1", query="Q1", list_ord=1),
        _card("https://x/2", query="Q1", list_ord=2),
        _card("https://x/3", query="Q2", list_ord=1),
        _card("https://x/4", query="Q3", list_ord=1),
        _card("https://x/5", query="Q4", list_ord=1),
    ]
    _seed_pool(crawler, cards)
    ranked = crawler._prerank_with_coverage(3, mode="round_robin")
    alloc = crawler._round_robin_alloc_obs

    per = {p["query"]: p for p in alloc["per_query"]}
    assert per["Q1"]["recall_count"] == 2
    assert per["Q2"]["recall_count"] == 1
    assert per["Q3"]["recall_count"] == 1
    assert per["Q4"]["recall_count"] == 1
    # 名额 3 → 轮次分配：Q1, Q2, Q3 各 1；Q4 无名额
    assert sum(p["selected_count"] for p in alloc["per_query"]) == 3
    assert alloc["total_selected"] == len(ranked) == 3


def test_rr_allocation_zero_quota_flagged():
    """验收 4：零名额查询被标出（公平性告警）。

    构造：Q1 召回 5 篇；Q4 也被召回 1 篇；名额 1 → 只够第 1 轮的 Q1，
    Q4 被召回却没拿到名额 → 应被标记。
    （Q2/Q3 从未被召回 → recall_count=0，不属于零名额告警范围）
    """
    crawler = _crawler()
    cards = [
        _card("https://x/1", query="Q1", list_ord=1),
        _card("https://x/2", query="Q1", list_ord=2),
        _card("https://x/3", query="Q1", list_ord=3),
        _card("https://x/4", query="Q1", list_ord=4),
        _card("https://x/5", query="Q1", list_ord=5),
        _card("https://x/6", query="Q4", list_ord=1),
    ]
    _seed_pool(crawler, cards)
    crawler._prerank_with_coverage(1, mode="round_robin")
    alloc = crawler._round_robin_alloc_obs
    # Q1 拿 1 个名额；Q4 被召回但零名额 → 标记
    assert "Q4" in alloc["zero_quota_queries"]
    # 从未被召回的查询不标记
    assert "Q2" not in alloc["zero_quota_queries"]
    assert "Q3" not in alloc["zero_quota_queries"]
    per = {p["query"]: p for p in alloc["per_query"]}
    assert per["Q4"]["recall_count"] == 1
    assert per["Q4"]["selected_count"] == 0
    assert per["Q2"]["recall_count"] == 0
    assert per["Q1"]["selected_count"] == 1


def test_rr_allocation_shared_urls():
    """多查询共同命中的候选被记为 shared（去重证据）。"""
    cards = [
        _card("https://x/dup", query="Q1", list_ord=1, extra_queries=["Q2"]),
        _card("https://x/u", query="Q1", list_ord=2),
    ]
    alloc = build_round_robin_allocation(
        cards,
        select_candidates_round_robin(cards, limit=5),
        executed_queries=["Q1", "Q2"],
        limit=5,
    )
    assert alloc["shared_recall_count"] == 1
    assert "https://x/dup" in alloc["shared_recall_urls"]


# ─────────────────────────────────────────────────────────────────────
# 验收 5：source_positions 保留到观测结果
# ─────────────────────────────────────────────────────────────────────


def test_rr_source_positions_preserved_in_selection():
    """验收 5：候选自身 source_positions 完整保留。"""
    cards = [
        _card("https://x/dup", query="Q1", list_ord=1, extra_queries=["Q2"]),
    ]
    out = select_candidates_round_robin(cards, limit=5)
    sps = out[0].source_positions
    assert len(sps) == 2
    assert {p["query"] for p in sps} == {"Q1", "Q2"}


def test_rr_source_positions_in_production_observation():
    """验收 5（生产路径）：source_positions 出现在观测结果中。"""
    crawler = _crawler()
    cards = [
        _card("https://x/dup", query="Q1", list_ord=1, extra_queries=["Q3"]),
        _card("https://x/2", query="Q2", list_ord=1),
    ]
    _seed_pool(crawler, cards)
    crawler._prerank_with_coverage(5, mode="round_robin")

    selected = crawler._prerank_selected_obs
    assert selected
    for s in selected:
        assert "source_positions" in s
    dup = next(s for s in selected if s["url"] == "https://x/dup")
    assert {p["query"] for p in dup["source_positions"]} == {"Q1", "Q3"}

    decisions = crawler._prerank_decisions_obs
    assert decisions
    for d in decisions:
        assert "source_positions" in d


def test_rr_source_positions_in_allocation_observation():
    """验收 5：名额分配观测含 source_positions。"""
    crawler = _crawler()
    cards = [
        _card("https://x/dup", query="Q1", list_ord=1, extra_queries=["Q2"]),
        _card("https://x/2", query="Q2", list_ord=2),
    ]
    _seed_pool(crawler, cards)
    crawler._prerank_with_coverage(5, mode="round_robin")
    alloc = crawler._round_robin_alloc_obs
    q2 = next(p for p in alloc["per_query"] if p["query"] == "Q2")
    dup_entry = next(e for e in q2["selected_urls"] if e == "https://x/dup")
    assert dup_entry == "https://x/dup"
    # per_query 里记录了 list_ord
    assert 1 in q2["selected_list_ords"]


# ─────────────────────────────────────────────────────────────────────
# 验收 6：其它两个入口的 PreRank 模式
#
# 阶段五 A5-2 变更：这两个入口已由 platform_order 改为 round_robin，
# 与 _crawl_hybrid 对齐（修复多关键词下「第一个搜索词独占深读名额」）。
# 下方 hybrid 的独立断言保持不变。
# ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "entry_name", ["_crawl_opencli", "_crawl_playwright"]
)
def test_legacy_entries_now_use_round_robin(entry_name):
    """验收 6（阶段五 A5-2 更新）：两个旧入口改用 round_robin。

    **意图变更（阶段三 → 阶段五 A5）**：
    - 阶段三时的意图是"其它两个入口行为不变"（当时仍走 platform_order）；
    - A5-2 的意图是"**三入口 PreRank 名额分配语义统一**"。
      platform_order 按召回池全局插入序截取，多关键词下等价于
      「第一个搜索词吃光全部名额」（实测龙珠 4 词 deep_read = 20/0/0/0）。

    护栏意图保留：两个入口仍必须把 PreRank 后的 ranked 顺序显式传给 v7，
    且不得回退到 platform_order 截断。
    """
    src = inspect.getsource(getattr(XHSCrawler, entry_name))
    assert '_prerank_with_coverage(deep_quota, mode="round_robin")' in src
    assert 'mode="round_robin"' in src
    # 不得回退到 platform_order
    assert "_prerank_with_coverage(deep_quota)" not in src
    # ranked 顺序仍显式传给 v7
    assert "ranked_order=[c.url for c in ranked]" in src


def test_hybrid_entry_uses_round_robin():
    """Hybrid 入口接 round_robin。"""
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    assert 'mode="round_robin"' in src


def test_platform_order_function_unchanged():
    """select_candidates_platform_order 行为未变（其它调用者兼容）。"""
    cards = [
        _card("https://x/1", query="Q1", list_ord=1),
        _card("https://x/2", query="Q2", list_ord=1),
        _card("https://x/3", query="Q1", list_ord=2),
    ]
    out = select_candidates_platform_order(cards, limit=10)
    assert [c.url for c in out] == [
        "https://x/1", "https://x/2", "https://x/3"
    ]


def test_platform_order_mode_still_available():
    """mode='platform_order' 显式调用与默认行为一致。"""
    crawler = _crawler()
    cards = [
        _card("https://x/1", query="Q1", list_ord=1),
        _card("https://x/2", query="Q2", list_ord=1),
    ]
    _seed_pool(crawler, cards)
    ranked = crawler._prerank_with_coverage(5)
    assert crawler._prerank_phase_stats["mode"] == "platform_order"
    assert crawler._round_robin_alloc_obs == {}
    assert len(ranked) == 2


# ─────────────────────────────────────────────────────────────────────
# 预算边界
# ─────────────────────────────────────────────────────────────────────


def test_deep_quota_decoupled_from_target_count():
    """阶段五 A5-1：深读名额只由深读预算决定，不再受 target_count 约束。

    **意图变更（阶段三 → 阶段五 A5 → 阶段六 A6-4）**：
    - 阶段三时的意图是"**不擅自**扩大 deep_quota"（当时仍为
      ``min(max_deep_reads, target_count * 2)``）；
    - A5-1 的意图是"把**深读预算上限**与**最终入选上限**彻底分开"：
      深读量由 ``budget.max_deep_reads`` 单独决定（standard 档 = 40），
      最终入选上限仍是 ``min(20, target_count)``（见
      ``hybrid_material_selector._resolve_max_n``）。
    - **A6-4 修订**：A6-4 取消了 PreRank 的 40 篇截断职责 ——
      候选名额改由**候选池实际规模**决定（``_candidate_quota_for_v7()``）。
      ``budget.max_deep_reads`` 数值保留不动（``budget.py`` 不改），
      但**不再参与本链路截断**（历史值记入 ``legacy_max_deep_reads``）。

    **护栏意图保留**：深读量**不得**由 target_count 反推，也不得出现新的倍数因子。
    """
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    # 阶段六 A6-4：名额取候选池规模（不再按 40 截断）
    assert "deep_quota = self._candidate_quota_for_v7()" in src
    # 不得再把 target_count 作为深读量的约束
    assert "max(self.request.target_count, 1) * 2" not in src
    # 没有出现新的倍数或更大的配额
    assert "target_count, 1) * 3" not in src
    assert "target_count, 1) * 4" not in src
    # 旧口径不得再参与截断
    assert "deep_quota = self._deep_quota()" not in src


def test_no_extra_pagination_added():
    """不增加 rank 25 之后的分页。"""
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    assert "page_no" not in src
    assert "rank=50" not in src
    assert "rank=25" not in src


def test_no_new_recall_calls_added():
    """不新增召回次数（查询数与预算未变）。"""
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    # 每个关键词仍只 recall 一次
    assert src.count("self._recall_cards(page, keyword)") == 1
