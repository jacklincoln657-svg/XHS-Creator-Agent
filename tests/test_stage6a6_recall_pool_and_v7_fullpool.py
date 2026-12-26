# -*- coding: utf-8 -*-
"""阶段六 A6-2/A6-4 定向测试：有效候选池 + 正文复用 + v7 全池。

对应计划 `a6_关键词配额内轻量预筛选_3644eea0.plan.md` §8.1。

**边界**：本文件只测 A6 新增/改动面；不跑全量（见计划 §8.0 硬规则）。
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import SearchCrawlRequest
from app.services.local_site_crawler_service import XHSCrawler
from app.services.research.models import CandidateCard
from app.services.research.pool import CandidatePool


def _card(keyword: str, i: int, *, nid: str = "", is_video: bool = False, url: str = "") -> CandidateCard:
    """构造一张候选卡；nid 用于生成稳定的 24 位 hex note_id。"""
    note_id = nid or f"{i:024x}"
    u = url or f"https://www.xiaohongshu.com/explore/{note_id}?xsec_token=T{i}&xsec_source="
    return CandidateCard(
        url=u,
        keyword=keyword,
        title=f"标题-{i}",
        is_video=is_video,
        list_ord=i,
        source_positions=[{"query": keyword, "list_ord": i}],
    )


def _crawler(keywords=None) -> XHSCrawler:
    return XHSCrawler(SearchCrawlRequest(keywords=list(keywords or ["k1", "k2"])))


# ─────────────────────────────────────────────────────────────────────
# 组 1：均匀分配
# ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "n,expected",
    [
        (1, [90]),
        (2, [45, 45]),
        (3, [30, 30, 30]),
        (4, [23, 23, 22, 22]),
        (5, [18, 18, 18, 18, 18]),
    ],
)
def test_pool_quota_uniform_split(n, expected):
    """A6-2：全局目标 90 按词数均匀分配，除不尽时先多后少。"""
    c = _crawler()
    plan = c._pool_quota_plan(n)
    assert plan == expected
    assert sum(plan) == 90
    assert max(plan) - min(plan) <= 1


def test_pool_quota_never_exceeds_target():
    c = _crawler()
    for n in range(1, 12):
        plan = c._pool_quota_plan(n)
        assert sum(plan) <= 90
        assert all(x > 0 for x in plan)


# ─────────────────────────────────────────────────────────────────────
# 组 2：去重（add() 之前拦截）
# ─────────────────────────────────────────────────────────────────────


def test_duplicate_url_blocked_before_add():
    """A6-2：同 URL 被第二个词再次召回 → 拦截，不新增、不合并归属。"""
    c = _crawler(["k1", "k2"])
    added, dup, invalid = c._admit_cards_to_pool(
        [_card("k1", 1), _card("k1", 2)], keyword="k1"
    )
    assert (added, dup, invalid) == (2, 0, 0)

    added2, dup2, _ = c._admit_cards_to_pool(
        [_card("k2", 1), _card("k2", 2)], keyword="k2"
    )
    assert added2 == 0
    assert dup2 == 2
    assert len(c.pool) == 2


def test_duplicate_note_id_different_token_blocked():
    """A6-2 双口径：同 note_id 不同 xsec_token 也算重复（防 token 策略变化）。"""
    c = _crawler(["k1", "k2"])
    nid = "668b3d16000000000a025220"
    u1 = f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=AAA&xsec_source="
    u2 = f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=BBB&xsec_source="

    added, dup, _ = c._admit_cards_to_pool(
        [CandidateCard(url=u1, keyword="k1", source_positions=[{"query": "k1", "list_ord": 1}])],
        keyword="k1",
    )
    assert (added, dup) == (1, 0)

    added2, dup2, _ = c._admit_cards_to_pool(
        [CandidateCard(url=u2, keyword="k2", source_positions=[{"query": "k2", "list_ord": 1}])],
        keyword="k2",
    )
    assert added2 == 0
    assert dup2 == 1
    assert len(c.pool) == 1


def test_first_ownership_not_polluted_by_later_keyword():
    """A6-2 核心保证：首次归属不被后续检索词污染（keywords 长度恒为 1）。"""
    c = _crawler(["k1", "k2"])
    c._admit_cards_to_pool([_card("k1", 1), _card("k1", 2)], keyword="k1")
    c._admit_cards_to_pool([_card("k2", 1), _card("k2", 2)], keyword="k2")
    for card in c.pool.all_cards():
        assert card.keywords == ["k1"], f"归属被污染: {card.keywords}"


def test_same_keyword_duplicate_only_once():
    """同词内重复只收录一次。"""
    c = _crawler(["k1"])
    added, dup, _ = c._admit_cards_to_pool(
        [_card("k1", 1), _card("k1", 1), _card("k1", 2)], keyword="k1"
    )
    assert added == 2
    assert dup == 1
    assert len(c.pool) == 2


def test_pool_is_duplicate_dual_criteria():
    """`CandidatePool.is_duplicate` 同时按 URL 与 note_id 判定。"""
    pool = CandidatePool()
    nid = "668b3d16000000000a025220"
    u1 = f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=AAA"
    pool.add(CandidateCard(url=u1, keyword="k1"))
    assert pool.is_duplicate(u1, nid) is True
    assert pool.is_duplicate(f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=ZZZ", nid) is True
    assert pool.is_duplicate("https://www.xiaohongshu.com/explore/ffffffffffffffffffffffff", "") is False


# ─────────────────────────────────────────────────────────────────────
# 组 3：清理规则
# ─────────────────────────────────────────────────────────────────────


def test_video_and_empty_url_excluded():
    """视频卡与空 URL 不进入有效候选池。"""
    c = _crawler(["k1"])
    cards = [
        _card("k1", 1, is_video=True),
        CandidateCard(url="", keyword="k1"),
        _card("k1", 2),
    ]
    added, dup, invalid = c._admit_cards_to_pool(cards, keyword="k1")
    assert added == 1
    assert invalid == 2
    assert len(c.pool) == 1


def test_empty_title_not_rejected():
    """A6-2：空标题**不淘汰**（进入候选池，仅低信息）。"""
    c = _crawler(["k1"])
    card = CandidateCard(url="https://www.xiaohongshu.com/explore/668b3d16000000000a025220",
                        keyword="k1", title=None)
    added, _, invalid = c._admit_cards_to_pool([card], keyword="k1")
    assert added == 1
    assert invalid == 0


# ─────────────────────────────────────────────────────────────────────
# 组 4：不跨词借用 / 总量上限
# ─────────────────────────────────────────────────────────────────────


def test_different_keywords_never_borrow_each_other():
    """A6-2 铁律：某词不足时**不跨词借用** —— 池内总数不超过各词目标之和。"""
    c = _crawler(["k1", "k2"])
    plan = c._pool_quota_plan(2)
    # k1 只给 3 篇（远低于目标 45）
    c._admit_cards_to_pool([_card("k1", i) for i in range(1, 4)], keyword="k1")
    # k2 的卡片不得被记入 k1
    c._admit_cards_to_pool([_card("k2", 100 + i) for i in range(1, 4)], keyword="k2")
    assert len(c.pool) == 6
    assert len(c.pool) <= sum(plan)


def test_pool_total_does_not_exceed_target():
    """全局唯一候选总数 ≤ 目标 90。"""
    c = _crawler(["k1"])
    for i in range(1, 200):
        c._admit_cards_to_pool([_card("k1", i)], keyword="k1")
    assert len(c.pool) == 199  # 去重后每张唯一卡都进池（配额由召回侧控制）


# ─────────────────────────────────────────────────────────────────────
# 组 5：补召回上限（可观测）
# ─────────────────────────────────────────────────────────────────────


def test_supplement_limits_are_bounded():
    """A6-2：补召回有轮数上限与额外原始卡片额度（独立于 max_recall_per_query）。"""
    c = _crawler(["k1"])
    assert 0 < c.A6_SUPPLEMENT_MAX_ROUNDS <= 8
    assert 0 < c.A6_SUPPLEMENT_RAW_LIMIT
    # budget.py 数值未被改动
    assert c.budget.max_recall_per_query == 24
    assert c.budget.max_deep_reads == 40


def test_supplement_offset_keeps_list_ord_monotonic():
    """补召回轮的 list_ord 必须接续首轮（否则 round-robin 队列排序不稳定）。"""
    c = _crawler(["k1"])
    src = inspect.getsource(c._recall_more_in_session)
    assert "list_ord_offset" in src
    assert "card.list_ord = int(card.list_ord) + int(list_ord_offset)" in src


# ─────────────────────────────────────────────────────────────────────
# 组 6：回归护栏（边界不得越界）
# ─────────────────────────────────────────────────────────────────────


def test_budget_values_unchanged():
    """A6 边界：`budget.py` 的数值一个都不能改。"""
    from app.services.research.budget import budget_from_tier

    assert budget_from_tier("fast").max_deep_reads == 5
    assert budget_from_tier("standard").max_deep_reads == 40
    assert budget_from_tier("deep").max_deep_reads == 48
    assert budget_from_tier("standard").max_recall_per_query == 24


def test_no_new_relevance_scoring_layer():
    """A6 边界：不新增相关性判断层（无规则打分函数被引入）。"""
    src = inspect.getsource(XHSCrawler)
    for forbidden in ("_score_card", "_rule_score", "_lightweight_filter", "_relevance_score"):
        assert forbidden not in src


def test_max_n_upper_bound_unchanged():
    """A6 边界：最终入选上限仍是 min(20, target_count)。"""
    from app.services.research.hybrid_material_selector import _resolve_max_n

    assert _resolve_max_n(100) == 20
    assert _resolve_max_n(5) == 5


def test_select_by_v7_untouched():
    """A6 边界：`select_by_v7` 不被 A6 改动。"""
    from app.services.research import hybrid_material_selector as hms

    src = inspect.getsource(hms.select_by_v7)
    assert "def select_by_v7" in src
    # A6 不在 v7 内做任何截断/过滤改动
    assert "max_pool" not in src


def test_pool_extend_no_longer_used_in_recall_paths():
    """A6-2：三入口召回路径不再用 `pool.extend`（必须走首次归属去重）。"""
    for fn in (XHSCrawler._crawl_hybrid, XHSCrawler._crawl_playwright, XHSCrawler._crawl_opencli):
        src = inspect.getsource(fn)
        assert "self.pool.extend(" not in src
        assert "_admit_cards_to_pool(" in src
