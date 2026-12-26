# -*- coding: utf-8 -*-
"""阶段六 A6-3 定向测试：正文前移 + Bundle 复用 + 防重复采集。

对应计划 `a6_关键词配额内轻量预筛选_3644eea0.plan.md` §8.1（A6-3 部分）。

**边界**：本文件只测 A6-3 新增/改动面；不跑全量（见计划 §8.0 硬规则）。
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


NID_A = "668b3d16000000000a025220"
NID_B = "67df6fe7000000001c0037da"
NID_C = "67e8b331000000001c0003f8"


def _card(nid: str, keyword: str = "k1", i: int = 1) -> CandidateCard:
    return CandidateCard(
        url=f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=T{i}&xsec_source=",
        keyword=keyword,
        title=f"标题-{i}",
        list_ord=i,
        source_positions=[{"query": keyword, "list_ord": i}],
    )


def _crawler() -> XHSCrawler:
    return XHSCrawler(SearchCrawlRequest(keywords=["k1"]))


# ─────────────────────────────────────────────────────────────────────
# 夹具：Bundle 存储隔离（不污染真实 data/raw/notes）
# ─────────────────────────────────────────────────────────────────────


@pytest.fixture()
def bundle_store(tmp_path, monkeypatch):
    """把 Bundle 落盘目录指向 tmp_path，避免污染真实数据。"""
    import app.services.note_bundle_store as nbs

    monkeypatch.setattr(nbs, "NOTES_DIR", tmp_path / "notes")
    return nbs


# ─────────────────────────────────────────────────────────────────────
# 组 1：Bundle 已有真实正文 → 不调用采集器，body_reused 增加
# ─────────────────────────────────────────────────────────────────────


def test_existing_real_body_is_reused_not_refetched(bundle_store, monkeypatch):
    """A6-3.1：Bundle 已有真实正文 → 归入 reuse，**不**发起正文采集。"""
    from app.models.schemas import NoteBundle, NoteMetaMetrics

    nbs = bundle_store
    nbs.save_bundle(
        NoteBundle(
            note_id=NID_A,
            title="已有标题",
            url=f"https://www.xiaohongshu.com/explore/{NID_A}",
            raw_content="这是已有的真实正文内容，足够长以便与标题不同。",
            meta_metrics=NoteMetaMetrics(likes=5, collects=3, comments=2),
            metrics_known=True,
        )
    )
    c = _crawler()
    need, reuse = c._split_pool_by_bundle_body([_card(NID_A)])
    assert len(need) == 0
    assert len(reuse) == 1


def test_bundle_without_body_requires_fetch(bundle_store):
    """A6-3.2：Bundle 没有正文 → 归入 need（调用采集器）。"""
    c = _crawler()
    need, reuse = c._split_pool_by_bundle_body([_card(NID_B)])
    assert len(need) == 1
    assert len(reuse) == 0


def test_blank_body_not_treated_as_existing(bundle_store):
    """A6-3.3：只有空白字符 → 不算已有正文，必须采集。"""
    from app.models.schemas import NoteBundle

    nbs = bundle_store
    nbs.save_bundle(
        NoteBundle(
            note_id=NID_C,
            title="标题",
            url=f"https://www.xiaohongshu.com/explore/{NID_C}",
            raw_content="   \n\t  ",
        )
    )
    c = _crawler()
    need, reuse = c._split_pool_by_bundle_body([_card(NID_C)])
    assert len(need) == 1
    assert len(reuse) == 0


def test_title_only_body_not_treated_as_existing(bundle_store):
    """A6-3.3：只有标题兜底（正文 == 标题）→ 不算已有正文，必须采集。"""
    from app.models.schemas import NoteBundle

    nbs = bundle_store
    nbs.save_bundle(
        NoteBundle(
            note_id=NID_A,
            title="仅标题内容",
            url=f"https://www.xiaohongshu.com/explore/{NID_A}",
            raw_content="仅标题内容",
        )
    )
    c = _crawler()
    need, reuse = c._split_pool_by_bundle_body([_card(NID_A)])
    assert len(need) == 1
    assert len(reuse) == 0


def test_metrics_only_bundle_not_treated_as_existing(bundle_store):
    """A6-3.3：只有互动数据/评论、没有正文 → 不算已有正文，必须采集。"""
    from app.models.schemas import NoteBundle, NoteMetaMetrics

    nbs = bundle_store
    nbs.save_bundle(
        NoteBundle(
            note_id=NID_B,
            title="只有互动",
            url=f"https://www.xiaohongshu.com/explore/{NID_B}",
            raw_content="",
            comments_raw=["评论一", "评论二"],
            meta_metrics=NoteMetaMetrics(likes=10, collects=5, comments=2),
            metrics_known=True,
        )
    )
    c = _crawler()
    need, reuse = c._split_pool_by_bundle_body([_card(NID_B)])
    assert len(need) == 1
    assert len(reuse) == 0


# ─────────────────────────────────────────────────────────────────────
# 组 2：has_real_body 语义
# ─────────────────────────────────────────────────────────────────────


def test_has_real_body_semantics(bundle_store):
    """A6-3：has_real_body 的判定口径。"""
    from app.models.schemas import NoteBundle

    nbs = bundle_store
    assert nbs.has_real_body(None) is False
    assert nbs.has_real_body(NoteBundle(note_id="x", raw_content="")) is False
    assert nbs.has_real_body(NoteBundle(note_id="x", raw_content="  \n ")) is False
    # 正文 == 标题 → 标题兜底
    assert nbs.has_real_body(NoteBundle(note_id="x", title="同文", raw_content="同文")) is False
    assert nbs.has_real_body(NoteBundle(note_id="x", title="标题", raw_content="真实正文内容")) is True


def test_load_bundle_real_body_returns_none_when_absent(bundle_store):
    """A6-3：Bundle 不存在 → None（不抛异常）。"""
    nbs = bundle_store
    assert nbs.load_bundle_real_body(f"https://www.xiaohongshu.com/explore/{NID_A}") is None


# ─────────────────────────────────────────────────────────────────────
# 组 3：upsert_body_only 保留互动数据与评论
# ─────────────────────────────────────────────────────────────────────


def test_upsert_body_only_preserves_metrics_and_comments(bundle_store):
    """A6-3.4：更新正文后，原有互动数据与评论**不变**。"""
    from app.models.schemas import NoteBundle, NoteMetaMetrics

    nbs = bundle_store
    nbs.save_bundle(
        NoteBundle(
            note_id=NID_A,
            title="原标题",
            url=f"https://www.xiaohongshu.com/explore/{NID_A}",
            raw_content="旧正文",
            comments_raw=["原评论一", "原评论二"],
            meta_metrics=NoteMetaMetrics(likes=7, collects=4, comments=3),
            metrics_known=True,
        )
    )
    nbs.upsert_body_only(
        url=f"https://www.xiaohongshu.com/explore/{NID_A}",
        title="原标题",
        raw_content="新的真实正文内容",
        author="作者",
        keyword_used="k1",
        note_id=NID_A,
        metrics=None,  # 本次未取得计数 → 原样保留
    )
    b = nbs.load_bundle(NID_A)
    assert b is not None
    assert b.raw_content == "新的真实正文内容"
    # 互动数据不变
    assert b.meta_metrics.likes == 7
    assert b.meta_metrics.collects == 4
    assert b.meta_metrics.comments == 3
    assert b.metrics_known is True
    # 评论不变
    assert b.comments_raw == ["原评论一", "原评论二"]


def test_upsert_body_only_with_full_metrics_updates_three(bundle_store):
    """A6-3.4：取得完整三项计数时更新互动数据，评论仍不变。"""
    from app.models.schemas import NoteBundle, NoteMetaMetrics

    nbs = bundle_store
    nbs.save_bundle(
        NoteBundle(
            note_id=NID_B,
            title="T",
            url=f"https://www.xiaohongshu.com/explore/{NID_B}",
            raw_content="旧",
            comments_raw=["原评论"],
            meta_metrics=NoteMetaMetrics(likes=1, collects=1, comments=1),
            metrics_known=True,
        )
    )
    nbs.upsert_body_only(
        url=f"https://www.xiaohongshu.com/explore/{NID_B}",
        title="T",
        raw_content="新正文",
        note_id=NID_B,
        metrics=NoteMetaMetrics(likes=99, collects=88, comments=77),
    )
    b = nbs.load_bundle(NID_B)
    assert b.meta_metrics.likes == 99
    assert b.meta_metrics.collects == 88
    assert b.meta_metrics.comments == 77
    assert b.comments_raw == ["原评论"]


# ─────────────────────────────────────────────────────────────────────
# 组 4：统计口径
# ─────────────────────────────────────────────────────────────────────


def test_body_prefetch_obs_semantics():
    """A6-3.3：统计口径 —— attempted/succeeded 均不含 reused。"""
    c = _crawler()
    obs = c._body_prefetch_obs(
        effective_candidate_count=90,
        reused=12,
        attempted=78,
        succeeded=70,
        failed=8,
    )
    assert obs["effective_candidate_count"] == 90
    assert obs["body_fetch_attempted"] == 78
    assert obs["body_fetch_succeeded"] == 70
    assert obs["body_reused"] == 12
    assert obs["body_fetch_failed"] == 8
    # 成功正文总数 = succeeded + reused
    assert obs["body_total_succeeded"] == 82
    assert "body_fetch_failed != v7_low" in obs["semantics"]


# ─────────────────────────────────────────────────────────────────────
# 组 5：下游不重复采集
# ─────────────────────────────────────────────────────────────────────


def test_deepfetch_stage_skips_already_fetched_bodies():
    """A6-3.7：DeepFetch 阶段按 Bundle 已有正文分流，不重复请求。"""
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    # 有「复用 / 需采集」分流
    assert "_ranked_reuse" in src
    assert "_ranked_need" in src
    # 采集器只对 need 采集
    assert "body_fetcher.fetch_serial(\n                            page, _ranked_need" in src or (
        "page, _ranked_need" in src
    )


def test_playwright_entry_also_prefers_bundle_body():
    """A6-3.7：Playwright 入口同样先分流再采集。"""
    src = inspect.getsource(XHSCrawler._crawl_playwright)
    assert "_ranked_reuse" in src
    assert "_ranked_need" in src
    assert "load_bundle_real_body" in src


def test_body_prefetch_happens_before_prerank():
    """A6-3：正文前移必须在 PreRank **之前**（不能被旧 40 篇截断限制）。"""
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    assert "[Body-prefetch]" in src
    pre = src.index("Body-prefetch")
    post = src.index("deep_quota = self._candidate_quota_for_v7()")
    assert pre < post, "正文前移必须早于 PreRank"


def test_prefetch_covers_whole_pool_not_prerank_subset():
    """A6-3.1：前移处理的是**整个有效候选池**，不是 PreRank 名单。"""
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    assert "pool_cards_all = list(self.pool.all_cards())" in src
    assert "_split_pool_by_bundle_body(pool_cards_all)" in src


# ─────────────────────────────────────────────────────────────────────
# 组 6：边界不得越界
# ─────────────────────────────────────────────────────────────────────


def test_opencli_entry_untouched_by_prefetch():
    """A6-3：OpenCLI 独立入口本阶段**不改造**。"""
    src = inspect.getsource(XHSCrawler._crawl_opencli)
    assert "Body-prefetch" not in src
    assert "_fetch_bodies_for_pool" not in src


def test_default_body_wall_sec_unchanged():
    """A6-3：DEFAULT_BODY_WALL_SEC 现有值保持不变。"""
    from app.services.research.hybrid_body_fetcher import DEFAULT_BODY_WALL_SEC

    assert DEFAULT_BODY_WALL_SEC == 300.0


def test_budget_numbers_unchanged():
    """A6-3：不修改 budget.py 中任何配置数值。"""
    from app.services.research.budget import budget_from_tier

    assert budget_from_tier("fast").max_deep_reads == 5
    assert budget_from_tier("standard").max_deep_reads == 40
    assert budget_from_tier("deep").max_deep_reads == 48
    assert budget_from_tier("standard").max_recall_per_query == 24


def test_v7_and_gate_untouched():
    """A6-3：不改 material_gate / select_by_v7 的判定逻辑、Schema、排序。"""
    from app.services.research import hybrid_material_selector as hms
    from app.services.research import material_gate

    # A6-3 只在 crawler 层做正文时机调整，不进 v7 内部
    assert "_body_prefetch" not in inspect.getsource(hms.select_by_v7)
    assert "_body_prefetch" not in inspect.getsource(material_gate.evaluate_note_llm)


def test_max_n_upper_bound_unchanged():
    """A6-3：不修改最终入选上限 20。"""
    from app.services.research.hybrid_material_selector import _resolve_max_n

    assert _resolve_max_n(100) == 20
    assert _resolve_max_n(5) == 5


def test_comment_fetch_mechanism_unchanged():
    """A6-3：Hybrid 的 OpenCLI 评论补充机制完全保持现状。"""
    from app.services.research import hybrid_comment_fetcher

    src = inspect.getsource(hybrid_comment_fetcher)
    assert "_body_prefetch" not in src
    # 评论采集仍是独立模块，A6-3 未改动其入口
    assert "fetch_comments_for_selected" in inspect.getsource(XHSCrawler._crawl_hybrid)


def test_no_new_recall_calls_added():
    """A6-3：补召回在同会话内，不新增搜索次数（既有护栏）。"""
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    assert src.count("self._recall_cards(page, keyword)") == 1
    assert "page_no" not in src
    assert "rank=50" not in src
    assert "rank=25" not in src
