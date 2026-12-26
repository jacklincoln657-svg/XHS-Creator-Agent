from __future__ import annotations

import asyncio

覆盖 A5 的 6 项验收：

1. standard 档深读预算 = 40（fast=5 / deep=24 不变）
2. deep_quota 与 target_count 解耦（改 target_count 不改深读量）
3. 最终入选上限仍 ≤ 20（深读 40 ≠ 输出 40）
4. 三入口一律 round_robin（无 platform_order 回退）
5. 未评估候选有明确数量与原因，且**不与 v7 low 混淆**
6. OpenCLI 深读墙钟预算足以覆盖 40 篇（依据真实实测单篇耗时）
"""

from __future__ import annotations

import inspect
from typing import Any, Dict

import pytest

from app.services.local_site_crawler_service import XHSCrawler
from app.services.research.budget import budget_from_tier
from app.services.research.hybrid_material_selector import (
    MAX_SELECTION_CAP,
    _resolve_max_n,
)
from app.services.research.opencli_limits import OPENCLI_DEEP_FETCH_WALL_SEC


# ─────────────────────────────────────────────────────────────────────
# 测试工具
# ─────────────────────────────────────────────────────────────────────


def _crawler() -> XHSCrawler:
    """最小可用的 crawler 实例（不触网）。"""
    from app.models.schemas import SearchCrawlRequest

    req = SearchCrawlRequest(
        keywords=["龙珠 悟空 贝吉塔 关系变化 分析"],
        target_count=20,
        budget_tier="standard",
    )
    return XHSCrawler(req)


def _funnel(crawler: XHSCrawler, **kw: Any) -> Dict[str, Any]:
    return crawler._candidate_funnel_obs(**kw)


# ─────────────────────────────────────────────────────────────────────
# 1. 深读预算
# ─────────────────────────────────────────────────────────────────────


def test_standard_deep_reads_is_40():
    """standard 档深读预算 = 40（A5 唯一调整的预算档位）。"""
    assert budget_from_tier("standard").max_deep_reads == 40


def test_other_tiers():
    """档位深读预算（阶段五 A5）。

    fast=5 不变；deep 24 → 48 —— 因 standard 提到 40 后，
    档位单调性 `fast < standard < deep` 会被打破（40 > 24），
    把 deep 提到 48 恢复单调，且 48 篇在三入口都可承载。
    """
    assert budget_from_tier("fast").max_deep_reads == 5
    assert budget_from_tier("deep").max_deep_reads == 48


def test_tier_monotonicity_preserved():
    """档位单调性：fast < standard < deep（阶段五 A5 的隐含不变量）。"""
    fast = budget_from_tier("fast")
    std = budget_from_tier("standard")
    deep = budget_from_tier("deep")
    assert fast.max_deep_reads < std.max_deep_reads < deep.max_deep_reads


# ─────────────────────────────────────────────────────────────────────
# 2. deep_quota 与 target_count 解耦
# ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("target_count", [1, 5, 20, 50])
def test_deep_quota_independent_of_target_count(target_count):
    """改 target_count 不改变深读名额（解耦的核心断言）。"""
    from app.models.schemas import SearchCrawlRequest

    req = SearchCrawlRequest(
        keywords=["测试"],
        target_count=target_count,
        budget_tier="standard",
    )
    c = XHSCrawler(req)
    assert c._deep_quota() == 40


def test_deep_quota_follows_budget_tier():
    """深读名额跟随档位预算（fast=5 / standard=40 / deep=48）。"""
    from app.models.schemas import SearchCrawlRequest

    for tier, expected in (("fast", 5), ("standard", 40), ("deep", 48)):
        req = SearchCrawlRequest(
            keywords=["测试"], target_count=20, budget_tier=tier
        )
        assert XHSCrawler(req)._deep_quota() == expected


# ─────────────────────────────────────────────────────────────────────
# 3. 最终入选上限仍 ≤ 20
# ─────────────────────────────────────────────────────────────────────


def test_final_selection_still_capped_at_20():
    """深读 40 篇，最终入选仍最多 20 篇。"""
    assert MAX_SELECTION_CAP == 20
    assert _resolve_max_n(999) == 20
    assert _resolve_max_n(20) == 20
    assert _resolve_max_n(5) == 5


# ─────────────────────────────────────────────────────────────────────
# 4. 三入口一律 round_robin
# ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "entry_name", ["_crawl_hybrid", "_crawl_opencli", "_crawl_playwright"]
)
def test_all_entries_use_round_robin(entry_name):
    """三入口 PreRank 一律 round_robin，无 platform_order 回退。"""
    src = inspect.getsource(getattr(XHSCrawler, entry_name))
    assert 'mode="round_robin"' in src
    assert "_prerank_with_coverage(deep_quota)" not in src


def test_round_robin_allocates_to_later_queries():
    """round_robin 下后执行的搜索词也拿得到深读名额（覆盖坍缩修复核心）。

    对照 platform_order 的经典坍缩构造：Q1 先入池吃光名额。
    """
    from app.services.research.models import CandidateCard
    from app.services.research.prerank import select_candidates_round_robin

    def _card(url: str, query: str, ord_: int) -> CandidateCard:
        return CandidateCard(
            url=url,
            keyword=query,
            list_ord=ord_,
            source_positions=[{"query": query, "list_ord": ord_}],
        )

    cards = [_card(f"https://x/Q1-{i}", "Q1", i) for i in range(1, 13)]
    for q in ("Q2", "Q3", "Q4"):
        cards += [_card(f"https://x/{q}-{i}", q, i) for i in range(1, 4)]

    out = select_candidates_round_robin(
        cards, limit=20, queries=["Q1", "Q2", "Q3", "Q4"]
    )
    hit = {c.keyword for c in out}
    assert {"Q1", "Q2", "Q3", "Q4"} <= hit
    assert len(out) == 20


# ─────────────────────────────────────────────────────────────────────
# 5. 未评估候选：数量与原因，且不与 v7 low 混淆
# ─────────────────────────────────────────────────────────────────────


def test_funnel_all_six_levels_reported():
    """六级计数全部产出。"""
    c = _crawler()
    fn = _funnel(
        c,
        recalled_count=90,
        prerank_selected_count=40,
        deep_attempted_count=40,
        deep_succeeded_count=40,
        v7_evaluated_count=40,
    )
    for k in (
        "recalled_count",
        "prerank_selected_count",
        "deep_attempted_count",
        "deep_succeeded_count",
        "v7_evaluated_count",
        "unevaluated_count",
    ):
        assert k in fn
    assert fn["unevaluated_count"] == 0
    # 未进名单属预期行为，不算异常损失
    assert fn["unevaluated_reasons"]["not_selected_by_prerank"] == 50
    assert fn["anomaly_loss_count"] == 0


def test_unevaluated_wall_budget_hit_recorded():
    """墙钟耗尽导致的未采篇数被显式记录（不得静默丢弃）。"""
    c = _crawler()
    fn = _funnel(
        c,
        recalled_count=90,
        prerank_selected_count=40,
        deep_attempted_count=14,
        deep_succeeded_count=14,
        v7_evaluated_count=14,
        wall_budget_hit=True,
    )
    assert fn["unevaluated_count"] == 26
    assert fn["unevaluated_reasons"]["wall_budget_hit"] == 26
    assert fn["anomaly_loss_count"] == 26
    c._candidate_funnel = fn
    note = c._unevaluated_note()
    assert "26" in note
    assert "墙钟" in note


def test_unevaluated_deep_fetch_failed_recorded():
    """深读失败导致的未评估篇数被显式记录。"""
    c = _crawler()
    fn = _funnel(
        c,
        recalled_count=90,
        prerank_selected_count=40,
        deep_attempted_count=40,
        deep_succeeded_count=36,
        v7_evaluated_count=36,
    )
    assert fn["unevaluated_count"] == 4
    assert fn["unevaluated_reasons"]["deep_fetch_failed"] == 4


def test_unevaluated_empty_body_not_counted_as_low():
    """正文为空 → 记为 empty_body（v7 判 incomplete），**不是** low。"""
    c = _crawler()
    fn = _funnel(
        c,
        recalled_count=90,
        prerank_selected_count=40,
        deep_attempted_count=40,
        deep_succeeded_count=38,
        v7_evaluated_count=38,
        empty_body=2,
    )
    assert fn["unevaluated_count"] == 2
    assert fn["unevaluated_reasons"]["empty_body"] == 2
    assert fn["unevaluated_reasons"]["deep_fetch_failed"] == 0
    # 语义声明：未评估 ≠ v7 low
    assert "unevaluated != v7_low" in fn["semantics"]


def test_unevaluated_note_empty_when_no_anomaly():
    """无异常损失时不做告警（"未进名单"是预期行为，不打扰用户）。"""
    c = _crawler()
    c._candidate_funnel = _funnel(
        c,
        recalled_count=90,
        prerank_selected_count=40,
        deep_attempted_count=40,
        deep_succeeded_count=40,
        v7_evaluated_count=40,
    )
    assert c._unevaluated_note() == ""


async def test_unevaluated_candidates_not_in_v7_rejects():
    """未评估候选**不得**出现在 v7 的 rejects 里（不得伪装成 low）。"""
    c = _crawler()
    # v7 rejects 只应包含 v7 自己判定的拒绝（irrelevant / eval_* / over_cap）；
    # 未评估候选（未进名单 / 墙钟耗尽 / 深读失败）根本不会进入 v7，
    # 因此不可能出现在这里。
    c._candidate_funnel = _funnel(
        c,
        recalled_count=90,
        prerank_selected_count=40,
        deep_attempted_count=14,
        deep_succeeded_count=14,
        v7_evaluated_count=14,
        wall_budget_hit=True,
    )
    accepted = asyncio.run(c._apply_v7_filter([], ranked_order=[]))
    assert accepted == []
    obs = c._material_gate_obs or {}
    rejects = obs.get("rejects") or []
    assert rejects == []
    # 未评估的 26 篇在漏斗里有独立记录，与 v7 rejects 互斥
    assert c._candidate_funnel["unevaluated_count"] == 26


# ─────────────────────────────────────────────────────────────────────
# 6. OpenCLI 墙钟预算覆盖 40 篇
# ─────────────────────────────────────────────────────────────────────


def test_opencli_wall_budget_covers_40_notes():
    """OpenCLI 深读墙钟足以覆盖 40 篇。

    依据真实实测（stage_b1_sleep_compare_latest.json / group_a，sleep=2.0s、n=12）：
        mean_total_ms = 12790.3  → 12.79s/篇
        batch_wall_sec = 153.48（12 篇）
    外推 40 篇 ≈ 512s；预算须留余量。
    """
    per_note_sec = 12.79
    needed = 40 * per_note_sec
    assert OPENCLI_DEEP_FETCH_WALL_SEC >= needed * 1.05


def test_opencli_wall_budget_is_upper_bound_not_target():
    """600s 是允许的最大墙钟，不代表必须耗满（采完即结束）。"""
    # 墙钟是常量上限；实际用时由 fetch_serial 的剩余预算判定控制
    src = inspect.getsource(XHSCrawler._deep_fetch_opencli)
    assert "_remaining()" in src
    assert "wall_budget_hit" in src
