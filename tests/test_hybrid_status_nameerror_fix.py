"""阶段四 C 缺陷修复：`_crawl_hybrid` 状态码计算段的 NameError 回归测试。

背景（阶段四 C 真实运行暴露）：
    `local_site_crawler_service.py` 的 Hybrid 状态码计算分支引用了
    `missing` / `pw_fallback_n` —— 二者是 Hybrid 早期「OpenCLI → Playwright
    正文回退」机制的遗留变量，阶段三移除回退后**已无任何赋值点**。

    触发条件：`len(accepted) > 0` 且（`accepted < 3` 或 `accepted/deep_fetched < 0.25`）
    → `evidence_level == "preliminary"` → 进入该分支 → `NameError: missing`
    → 整个 Hybrid 请求抛异常，`items` 完全不返回。

修复：清理失效遗留引用（语义不变 —— `pw_fallback_n == 0` 恒真、`missing` 恒假，
二者本就不产生分支）。

本测试文件**只覆盖状态码计算路径**，不触碰：
- 评论正文采集器 / fetch_comments / merge_comments / comments_raw 读写
- 评论采集预算与调用时机
- 互动计数获取逻辑（含 metrics.comments）
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, List

import pytest

from app.services.local_site_crawler_service import XHSCrawler


# ── 夹具 ──────────────────────────────────────────────────────────────


def _brief():
    from app.models.schemas import ResearchBrief

    return ResearchBrief.model_validate(
        {
            "status": "ready",
            "assistant_reply": "好的。",
            "subject": "测试主题",
            "task_goal": "研究测试主题",
            "creation_goal": "写测试",
            "content_angle": "测试角度",
            "aliases": ["测试"],
            "search_keywords": ["测试主题"],
        }
    )


def _notes(n: int, *, comments: int = 1):
    from app.models.schemas import NoteItem

    return [
        NoteItem(
            title=f"笔记{i}",
            content="正文",
            url=f"https://www.xiaohongshu.com/explore/{i:024d}",
            comments=comments,
            likes=1,
            favorites=1,
        )
        for i in range(n)
    ]


def _crawler():
    from app.models.schemas import SearchCrawlRequest

    request = SearchCrawlRequest.model_validate(
        {
            "keywords": ["测试主题"],
            "research_brief": _brief().model_dump(),
            "skip_intent_gate": True,
            "recall_backend": "hybrid",
            "target_count": 20,
        }
    )
    return XHSCrawler(request, run_id="test-status")


# ── 1. 端到端：入选 1~N 篇时 `_crawl_hybrid` 正常返回，不抛 NameError ──


def _patch_hybrid_deps(monkeypatch, *, raw_notes, accepted, all_failed: bool = False):
    """把 `_crawl_hybrid` 的外部依赖全部替换为可控 mock。

    被替换的只有：浏览器 / 正文采集 / v7 筛选 / 评论采集。
    **状态码计算段本身是真实生产代码**（这是本测试的核心价值）。
    """
    import app.services.local_site_crawler_service as mod

    # ── 浏览器 ────────────────────────────────────────────────────────
    class _FakePage:
        url = "https://www.xiaohongshu.com/search_result?keyword=test"

        async def goto(self, *a, **k):
            return None

        async def wait_for_timeout(self, *a, **k):
            return None

    class _FakeContext:
        pages = [_FakePage()]

        async def new_page(self):
            return _FakePage()

    class _FakeSession:
        context = _FakeContext()
        mode = "persistent"

        async def close(self):
            return None

    class _FakeCtx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    async def _fake_open_xhs_context(p, *, headless):
        return _FakeSession()

    monkeypatch.setattr(mod, "async_playwright", lambda: _FakeCtx(), raising=False)
    monkeypatch.setattr(
        mod, "open_xhs_context", _fake_open_xhs_context, raising=False
    )
    monkeypatch.setattr(mod, "profile_ready", lambda: True, raising=False)
    monkeypatch.setattr(
        mod,
        "playwright_paths",
        lambda: type("_P", (), {"profile_dir": "fake_profile", "state_file": "fake_state"})(),
        raising=False,
    )
    monkeypatch.setattr(mod, "login_hint", lambda: "", raising=False)
    async def _fake_export_login_snapshots(*a, **k):
        return None

    monkeypatch.setattr(
        mod, "export_login_snapshots", _fake_export_login_snapshots, raising=False
    )

    # ── 召回 / 预排序 ─────────────────────────────────────────────────
    from app.services.research.models import CandidateCard

    async def _fake_recall_cards(self, page, keyword):
        """返回可控的候选卡（覆盖 recall 阶段，避免真实 DOM 解析）。"""
        cards = [
            CandidateCard(
                url=f"https://www.xiaohongshu.com/explore/{i:024d}",
                keyword=keyword,
                title=f"笔记{i}",
                list_likes=1,
                list_ord=i + 1,
                source_positions=[{"query": keyword, "list_ord": i + 1}],
            )
            for i in range(len(raw_notes))
        ]
        timing = {
            "goto_ms": 1,
            "wait_ms": 1,
            "parse_ms": 1,
            "elapsed_ms": 3,
        }
        return cards, timing

    monkeypatch.setattr(
        XHSCrawler,
        "_recall_cards",
        _fake_recall_cards,
    )
    monkeypatch.setattr(
        XHSCrawler,
        "_prerank_with_coverage",
        lambda self, *a, **k: list(raw_notes),
    )

    # ── 正文采集 ──────────────────────────────────────────────────────
    from app.services.research.hybrid_body_fetcher import BodyFetchResult

    class _FakeBodyFetcher:
        def __init__(self, **kw):
            self.stats = type(
                "S",
                (),
                {
                    "candidates": len(raw_notes),
                    "succeeded": len(raw_notes),
                    "failed": 0,
                    "timed_out": 0,
                    "unprocessed": 0,
                    "empty_body": 0,
                    "elapsed_sec": 0.0,
                    "to_dict": lambda self: {},
                },
            )()

        async def fetch_serial(self, page, cards, on_result=None):
            out = []
            for i, c in enumerate(cards):
                r = BodyFetchResult(
                    note_id=f"n{i}",
                    url=c.url,
                    title=f"笔记{i}",
                    raw_content="正文",
                    ok=True,
                )
                r.metrics_complete = True
                r.likes = 1
                r.collects = 1
                r.comments = 1
                out.append(r)
            return out

    monkeypatch.setattr(
        "app.services.research.hybrid_body_fetcher.HybridBodyFetcher",
        _FakeBodyFetcher,
    )

    # ── v7 筛选 ──────────────────────────────────────────────────────
    import app.services.research.hybrid_material_selector as hms

    from app.services.research.hybrid_material_selector import (
        SelectorObservation,
        SelectorResult,
    )

    def _fake_select_by_v7(notes, **kw):
        obs = SelectorObservation(
            evaluated_count=len(notes),
            failed_count=len(notes) if all_failed else 0,
            all_failed=all_failed,
        )
        return SelectorResult(notes=list(accepted), observation=obs)

    monkeypatch.setattr(hms, "select_by_v7", _fake_select_by_v7)

    # ── 评论采集（只 stub，不改真实采集器）───────────────────────────
    from app.services.research.hybrid_comment_fetcher import CommentFetchStats

    class _FakeCommentFetcher:
        def __init__(self, **kw):
            pass

        async def fetch_for_selected(self, notes, *, max_reads):
            return CommentFetchStats(candidates=len(notes))

    monkeypatch.setattr(
        "app.services.research.hybrid_comment_fetcher.HybridCommentFetcher",
        _FakeCommentFetcher,
    )


@pytest.mark.parametrize(
    "accepted_count,deep_fetched,expected_level,expected_code",
    [
        # 阶段四 C 真实运行命中的场景：1/20 = 5% → preliminary
        (1, 20, "preliminary", "incomplete_data"),
        (2, 20, "preliminary", "incomplete_data"),
        # accepted < 3 → preliminary（即使比率够高）
        (1, 3, "preliminary", "incomplete_data"),
        (2, 4, "preliminary", "incomplete_data"),
        # 比率 < 25% → preliminary
        (4, 20, "preliminary", "incomplete_data"),
        # 比率 == 25% 且 accepted >= 3 → sufficient
        (5, 20, "sufficient", "ok"),
        (8, 20, "sufficient", "ok"),
    ],
)
def test_crawl_hybrid_preliminary_no_nameerror(
    accepted_count, deep_fetched, expected_level, expected_code, monkeypatch
):
    """入选 1~4 篇（preliminary）→ 不抛 NameError，正常返回 items。

    这是缺陷的核心回归：修复前 `accepted=1` 会在状态码计算段抛
    `NameError: missing`，整个请求 500、`items` 全丢。
    """
    crawler = _crawler()
    raw_notes = _notes(deep_fetched)
    accepted = raw_notes[:accepted_count]

    _patch_hybrid_deps(
        monkeypatch, raw_notes=raw_notes, accepted=accepted
    )

    resp = asyncio.run(crawler._crawl_hybrid())

    # 关键：没有抛异常，且 items 正常返回
    assert resp.items is not None
    assert len(resp.items) == accepted_count
    assert resp.deep_fetched == deep_fetched
    assert resp.evidence_level == expected_level
    assert resp.research_status == expected_code


def test_crawl_hybrid_zero_accepted_still_insufficient_candidates(monkeypatch):
    """0 篇入选 → insufficient_candidates（原有分支行为不变）。"""
    crawler = _crawler()
    raw_notes = _notes(20)
    accepted: List[Any] = []

    _patch_hybrid_deps(monkeypatch, raw_notes=raw_notes, accepted=accepted)

    resp = asyncio.run(crawler._crawl_hybrid())

    assert len(resp.items) == 0
    assert resp.research_status == "insufficient_candidates"
    assert resp.evidence_level == "none"
    assert "深读后无有效样本" in (resp.research_message or "")


def test_crawl_hybrid_all_failed_still_incomplete_data(monkeypatch):
    """全部 LLM 技术失败 → incomplete_data（阶段四 B 语义不变）。"""
    crawler = _crawler()
    raw_notes = _notes(20)
    accepted: List[Any] = []

    _patch_hybrid_deps(
        monkeypatch, raw_notes=raw_notes, accepted=accepted, all_failed=True
    )

    resp = asyncio.run(crawler._crawl_hybrid())

    assert len(resp.items) == 0
    assert resp.research_status == "incomplete_data"
    assert "不代表笔记不相关" in (resp.research_message or "")


# ── 2. 遗留引用已彻底清除 ────────────────────────────────────────────


def test_no_dead_variable_references_remain():
    """源码中已无 `missing` / `pw_fallback_n` 的可执行引用。"""
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    code = "\n".join(
        ln for ln in src.splitlines() if not ln.strip().startswith("#")
    )
    assert "pw_fallback_n" not in code
    assert "if missing" not in code
    assert "and missing" not in code


def test_status_segment_still_references_opencli_partial():
    """`oc_partial` / `oc_stats` 仍保留（它们是**有赋值**的活跃变量，未被误删）。"""
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    code = "\n".join(
        ln for ln in src.splitlines() if not ln.strip().startswith("#")
    )
    assert "oc_partial" in code
    assert "oc_stats" in code


# ── 3. 原有分支语义未变（源码级锁定）─────────────────────────────────


def test_insufficient_candidates_branch_unchanged():
    """0 篇入选 → insufficient_candidates（语义不变）。"""
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    assert 'elif len(accepted) == 0:' in src
    assert 'status.code = "insufficient_candidates"' in src
    assert "深读后无有效样本" in src


def test_sufficient_branch_unchanged():
    """充足样本 → ok（语义不变）。"""
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    assert 'status.code = "ok"' in src
    assert "有效样本" in src


def test_mg_all_failed_branch_unchanged():
    """全部 LLM 失败 → incomplete_data（阶段四 B 语义不变）。"""
    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    assert "mg_all_failed" in src
    assert "不代表笔记不相关" in src


def test_evidence_level_still_computed_from_accepted_and_deep():
    """evidence_level 仍由 evidence_level(accepted, deep_fetched) 决定。"""
    from app.services.research.deeprank import evidence_level

    assert evidence_level(0, 20) == "none"
    assert evidence_level(1, 20) == "preliminary"    # 1 < 3
    assert evidence_level(2, 20) == "preliminary"    # 2 < 3
    assert evidence_level(3, 20) == "preliminary"    # 3/20 = 15% < 25%
    assert evidence_level(4, 20) == "preliminary"    # 4/20 = 20% < 25%
    assert evidence_level(5, 20) == "sufficient"     # 5/20 = 25%，不小于 25%
    assert evidence_level(8, 20) == "sufficient"     # 8/20 = 40%
    assert evidence_level(20, 20) == "sufficient"
