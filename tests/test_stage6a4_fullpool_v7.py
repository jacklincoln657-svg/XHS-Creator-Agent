# -*- coding: utf-8 -*-
"""阶段六 A6-4 定向测试：取消 PreRank 40 篇截断 + v7 覆盖全池 + 8 计数漏斗。

对应计划 `a6_关键词配额内轻量预筛选_3644eea0.plan.md` §8.1。

**边界**：本文件只测 A6-4 新增/改动面；不跑全量（见计划 §8.0 硬规则）。
"""
from __future__ import annotations

import inspect
import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import SearchCrawlRequest
from app.services.local_site_crawler_service import XHSCrawler
from app.services.research.models import CandidateCard


def _cards(keyword: str, n: int, offset: int = 0) -> list:
    return [
        CandidateCard(
            url=f"https://www.xiaohongshu.com/explore/{offset + i:024x}",
            keyword=keyword,
            title=f"t{i}",
            list_ord=i + 1,
            source_positions=[{"query": keyword, "list_ord": i + 1}],
        )
        for i in range(n)
    ]


def _crawler(keywords=None) -> XHSCrawler:
    return XHSCrawler(SearchCrawlRequest(keywords=list(keywords or ["A", "B"])))


def _pooled(n_a: int = 50, n_b: int = 45) -> XHSCrawler:
    c = _crawler()
    for cd in _cards("A", n_a, 0):
        c.pool.add(cd)
    for cd in _cards("B", n_b, 1000):
        c.pool.add(cd)
    return c


# ─────────────────────────────────────────────────────────────────────
# 组 1：取消 40 篇截断
# ─────────────────────────────────────────────────────────────────────


def test_candidate_quota_is_pool_size_not_40():
    """A6-4：名额取候选池实际规模，**不再按 40 截断**。"""
    c = _pooled(50, 45)
    assert len(c.pool) == 95
    assert c._candidate_quota_for_v7() == 95
    # legacy 口径仍保留（数值不变），但不再参与截断
    assert c._deep_quota() == 40


def test_prerank_returns_full_pool():
    """A6-4：候选池 95 篇 → ranked 95 篇（旧链路会是 40）。"""
    c = _pooled(50, 45)
    ranked = c._prerank_with_coverage(c._candidate_quota_for_v7(), mode="round_robin")
    assert len(ranked) == 95


def test_prerank_respects_explicit_limit():
    """A6-4：调用方显式给 limit 时**仍然生效**（契约不破）。"""
    c = _pooled(50, 45)
    assert len(c._prerank_with_coverage(3, mode="round_robin")) == 3
    assert len(c._prerank_with_coverage(1, mode="round_robin")) == 1


def test_small_pool_not_padded():
    """A6-4：候选池小于名额时不会凭空补足。"""
    c = _pooled(5, 5)
    ranked = c._prerank_with_coverage(c._candidate_quota_for_v7(), mode="round_robin")
    assert len(ranked) == 10


def test_empty_pool_returns_empty():
    """A6-4：空池 → 空结果，不报错。"""
    c = _crawler()
    assert c._candidate_quota_for_v7() == 0
    assert c._prerank_with_coverage(c._candidate_quota_for_v7(), mode="round_robin") == []


# ─────────────────────────────────────────────────────────────────────
# 组 2：round-robin 交错序保持（A5 公平性不丢）
# ─────────────────────────────────────────────────────────────────────


def test_round_robin_interleaving_preserved():
    """A6-4：**保留** A5 的跨检索词轮转交错序（不退回关键词整组序）。"""
    c = _pooled(50, 45)
    ranked = c._prerank_with_coverage(c._candidate_quota_for_v7(), mode="round_robin")
    seq = [cd.keyword for cd in ranked[:8]]
    assert seq == ["A", "B", "A", "B", "A", "B", "A", "B"]


def test_all_keywords_get_presence_in_full_pool():
    """A6-4：全池下每个检索词都有足够名额（不被第一个词独占）。"""
    c = _pooled(50, 45)
    ranked = c._prerank_with_coverage(c._candidate_quota_for_v7(), mode="round_robin")
    counts = Counter(cd.keyword for cd in ranked)
    assert counts["A"] == 50
    assert counts["B"] == 45


def test_round_robin_allocation_obs_still_populated():
    """A6-4：round-robin 名额分配观测仍产出（含每词入选数）。"""
    c = _pooled(50, 45)
    c.used_keywords = ["A", "B"]
    c._prerank_with_coverage(c._candidate_quota_for_v7(), mode="round_robin")
    alloc = c._round_robin_alloc_obs or {}
    assert alloc.get("per_query")
    assert sum(p["selected_count"] for p in alloc["per_query"]) == 95


# ─────────────────────────────────────────────────────────────────────
# 组 3：8 个独立计数的漏斗
# ─────────────────────────────────────────────────────────────────────


def test_funnel_has_eight_independent_counts():
    """A6-4：漏斗含 8 个独立计数。"""
    c = _crawler()
    fn = c._candidate_funnel_fullpool_obs(
        effective_candidate_count=95,
        body_fetch_attempted=80,
        body_fetch_succeeded=70,
        body_reused=15,
        body_fetch_failed=10,
        v7_attempted=85,
        v7_succeeded=80,
        v7_eval_failed=5,
    )
    for k in (
        "effective_candidate_count",
        "body_fetch_attempted",
        "body_fetch_succeeded",
        "body_reused",
        "body_fetch_failed",
        "v7_attempted",
        "v7_succeeded",
        "v7_eval_failed",
    ):
        assert k in fn
    assert fn["effective_candidate_count"] == 95
    assert fn["body_total_succeeded"] == 85
    assert fn["legacy_max_deep_reads"] == 40


def test_funnel_semantics_isolate_three_failure_kinds():
    """A6-4：三条失败口径**互不混淆**。"""
    c = _crawler()
    fn = c._candidate_funnel_fullpool_obs(
        effective_candidate_count=10,
        body_fetch_attempted=8,
        body_fetch_succeeded=6,
        body_reused=1,
        body_fetch_failed=2,
        v7_attempted=7,
        v7_succeeded=5,
        v7_eval_failed=2,
        v7_low=1,
    )
    s = fn["semantics"]
    assert "body_fetch_failed != v7_eval_failed" in s
    assert "v7_eval_failed != v7_low" in s
    # v7_low 独立统计，不与失败计数混同
    assert fn["v7_low"] == 1
    assert fn["v7_eval_failed"] == 2
    assert fn["body_fetch_failed"] == 2


def test_funnel_no_not_selected_by_prerank():
    """A6-4：`not_selected_by_prerank` 已废弃（无 PreRank 截断）。"""
    c = _crawler()
    fn = c._candidate_funnel_fullpool_obs(
        effective_candidate_count=10,
        body_fetch_attempted=8,
        body_fetch_succeeded=6,
        body_reused=1,
        body_fetch_failed=2,
        v7_attempted=7,
        v7_succeeded=5,
        v7_eval_failed=2,
    )
    assert "not_selected_by_prerank" not in fn
    assert "已废弃" in fn["semantics"]
    assert "not_selected_by_prerank" in fn["semantics"]  # 明确标注其废弃状态


def test_fill_v7_funnel_counts_from_material_gate():
    """A6-4：v7 完成后补写 v7 相关计数（口径正确）。"""
    c = _crawler()
    c._candidate_funnel = c._candidate_funnel_fullpool_obs(
        effective_candidate_count=10,
        body_fetch_attempted=8,
        body_fetch_succeeded=6,
        body_reused=1,
        body_fetch_failed=2,
        v7_attempted=0,
        v7_succeeded=0,
        v7_eval_failed=0,
    )
    c._material_gate_obs = {
        "evaluated_count": 7,
        "high_count": 2,
        "medium_count": 3,
        "low_count": 1,
        "incomplete_count": 1,
        "failed_count": 0,
    }
    c._fill_v7_funnel_counts()
    fn = c._candidate_funnel
    assert fn["v7_attempted"] == 7
    assert fn["v7_high"] == 2
    assert fn["v7_medium"] == 3
    assert fn["v7_low"] == 1
    assert fn["v7_incomplete"] == 1
    assert fn["v7_eval_failed"] == 0
    # v7_succeeded = high + medium + low（取得有效判定）
    assert fn["v7_succeeded"] == 6


def test_unevaluated_note_uses_new_funnel():
    """A6-4：`_unevaluated_note` 适配新漏斗格式。"""
    c = _crawler()
    c._candidate_funnel = c._candidate_funnel_fullpool_obs(
        effective_candidate_count=10,
        body_fetch_attempted=8,
        body_fetch_succeeded=6,
        body_reused=1,
        body_fetch_failed=2,
        v7_attempted=7,
        v7_succeeded=5,
        v7_eval_failed=1,
    )
    note = c._unevaluated_note()
    assert "正文获取失败" in note
    assert "相关性判断失败" in note
    assert "不代表内容不相关" in note


def test_unevaluated_note_empty_when_no_loss():
    """A6-4：无异常损失时不产出提示。"""
    c = _crawler()
    c._candidate_funnel = c._candidate_funnel_fullpool_obs(
        effective_candidate_count=10,
        body_fetch_attempted=8,
        body_fetch_succeeded=8,
        body_reused=2,
        body_fetch_failed=0,
        v7_attempted=10,
        v7_succeeded=10,
        v7_eval_failed=0,
    )
    assert c._unevaluated_note() == ""


# ─────────────────────────────────────────────────────────────────────
# 组 4：三入口一致性
# ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "entry_name", ["_crawl_hybrid", "_crawl_opencli", "_crawl_playwright"]
)
def test_all_entries_use_pool_quota(entry_name):
    """A6-4：三入口一律用候选池规模名额（不再按 40 截断）。"""
    src = inspect.getsource(getattr(XHSCrawler, entry_name))
    assert "self._candidate_quota_for_v7()" in src
    assert "deep_quota = self._deep_quota()" not in src
    assert 'mode="round_robin"' in src


@pytest.mark.parametrize(
    "entry_name", ["_crawl_hybrid", "_crawl_opencli", "_crawl_playwright"]
)
def test_all_entries_call_fill_v7_funnel_counts(entry_name):
    """A6-4：三入口在 v7 之后补写漏斗计数。"""
    src = inspect.getsource(getattr(XHSCrawler, entry_name))
    assert "_fill_v7_funnel_counts()" in src


def test_legacy_max_deep_reads_recorded_in_response():
    """A6-4：历史深读预算值写入 budget_used（仅记录，不参与截断）。"""
    src = inspect.getsource(XHSCrawler._build_response)
    assert "legacy_max_deep_reads" in src


# ─────────────────────────────────────────────────────────────────────
# 组 5：边界不得越界
# ─────────────────────────────────────────────────────────────────────


def test_budget_values_unchanged():
    """A6-4：`budget.py` 中任何配置数值都不得改。"""
    from app.services.research.budget import budget_from_tier

    assert budget_from_tier("fast").max_deep_reads == 5
    assert budget_from_tier("standard").max_deep_reads == 40
    assert budget_from_tier("deep").max_deep_reads == 48
    assert budget_from_tier("standard").max_recall_per_query == 24
    from app.services.research.budget import MAX_SEARCH_QUERIES

    assert budget_from_tier("fast").max_search_queries == MAX_SEARCH_QUERIES
    assert budget_from_tier("standard").max_search_queries == MAX_SEARCH_QUERIES
    assert budget_from_tier("deep").max_search_queries == MAX_SEARCH_QUERIES


def test_v7_file_untouched():
    """A6-4：`hybrid_material_selector.py` 不需要改（排序键/上限全在其内）。"""
    from app.services.research import hybrid_material_selector as hms

    src = inspect.getsource(hms.select_by_v7)
    assert "_candidate_quota_for_v7" not in src
    assert "max_pool" not in src
    # 入选上限仍 20
    assert hms._resolve_max_n(999) == 20


def test_max_n_upper_bound_unchanged():
    """A6-4：最终入选上限仍是 min(20, target_count)。"""
    from app.services.research.hybrid_material_selector import _resolve_max_n

    assert _resolve_max_n(100) == 20
    assert _resolve_max_n(5) == 5


def test_gate_and_prompt_untouched():
    """A6-4：不改 material_gate 判定逻辑 / Schema / prompt。"""
    from app.services.research import material_gate

    src = inspect.getsource(material_gate.evaluate_note_llm)
    assert "_candidate_quota_for_v7" not in src
    assert "max_pool" not in src


def test_no_new_pagination_or_extra_search():
    """A6-4：未新增分页 / 额外搜索次数。"""
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    assert src.count("self._recall_cards(page, keyword)") == 1
    assert "page_no" not in src
    assert "rank=50" not in src
    assert "rank=25" not in src


def test_admit_cards_to_pool_respects_limit():
    """A6-4 修正：**入池按配额截断**（不整批入池）。

    回归依据：A6-6 真实验收实测每词实际数 24/32/22/35 vs 目标 23/23/22/22
    —— 配额只在补召回的**停止条件**生效，不在**入池上限**生效。
    """
    from app.services.research.pool import CandidatePool

    c = _crawler()
    c.pool = CandidatePool()
    cards = _cards("A", 30)
    added, dup, invalid = c._admit_cards_to_pool(cards, keyword="A", limit=23)
    assert added == 23
    assert len(c.pool) == 23


def test_admit_cards_no_limit_admits_all():
    """A6-4 修正：`limit=None` 保持旧语义（全部入池）。"""
    from app.services.research.pool import CandidatePool

    c = _crawler()
    c.pool = CandidatePool()
    added, _, _ = c._admit_cards_to_pool(_cards("A", 30), keyword="A")
    assert added == 30


def test_all_entries_pass_quota_limit_to_admit():
    """A6-4 修正：三入口入池都传配额上限（`limit=`）。"""
    src = inspect.getsource(XHSCrawler)
    # 每个入池调用点都必须带 limit=
    calls = [
        ln.strip()
        for ln in src.splitlines()
        if "_admit_cards_to_pool(" in ln and "def " not in ln
    ]
    assert calls, "未找到入池调用点"
    # 调用点后面紧跟的一行应含 limit=
    lines = src.splitlines()
    for i, ln in enumerate(lines):
        if "_admit_cards_to_pool(" in ln and "def " not in ln:
            window = "\n".join(lines[i : i + 4])
            assert "limit=" in window, f"入池调用未传配额上限:\n{window}"


def test_pool_quota_plan_matches_target():
    """A6-2：配额计划总和 = 候选池目标，各词差 ≤ 1。"""
    c = _crawler()
    plan = c._pool_quota_plan(4)
    assert sum(plan) == c.A6_POOL_TARGET
    assert max(plan) - min(plan) <= 1


def test_opencli_entry_also_uses_pool_quota():
    """A6-4：OpenCLI 入口同样不再按 40 截断（入口本身仍不改造路线）。"""
    src = inspect.getsource(XHSCrawler._crawl_opencli)
    assert "self._candidate_quota_for_v7()" in src
    # 路线未换
    assert "_deep_fetch_opencli" in src
    assert "Body-prefetch" not in src
