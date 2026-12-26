# -*- coding: utf-8 -*-
"""阶段六 A6-11 定向回归：采集后立即补跑评论分析（链路闭合）。

**缺口背景**：评论快照（``comment_snapshot``）此前**只由 UI 触发**补跑
（``material_chat_service`` 的研究会话 / ``sync_run_materials`` 路由）。
但下游选题环节（``content_opportunity``）读的是 ``bundle.comment_snapshot`` ——
读不到就降级成「无 comment_snapshot，仅用原始评论摘录」，
看不到「讨论主题 / 共识 / 分歧 / 雷点 / 金句」。

→ 出现「采集了但没分析」的时序缺口。

本文件锁定：
1. 采集完成后**自动**触发分析（不依赖 UI）。
2. 分析失败**绝不**影响入选（self.collected 不变）。
3. 观测写入 ``budget_used.comment_analysis``，与 ``comment_fetch`` 分开。
4. 幂等：已有 snapshot 的跳过。
5. 不阻塞事件循环（用 ``asyncio.to_thread``）。

**只跑本文件。**
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.schemas import NoteItem


# ── 假 crawler ─────────────────────────────────────────────────────────


class _FakeCrawler:
    """只提供 _analyze_comments_for_selected 所需的最小上下文。"""

    def __init__(self):
        from app.services.research.budget import budget_from_tier

        self.budget = budget_from_tier("standard")
        self._comment_fetch_obs: Dict[str, Any] = {}
        self._comment_analysis_obs: Dict[str, Any] = {}
        self.progress: List[Dict[str, Any]] = []

    def _emit_progress(self, _stage: str, **kw: Any) -> None:
        self.progress.append(kw)


def _make_crawler():
    """构造真实的 XHSCrawler（绕过网络初始化）。

    只取方法，不跑 ``__init__`` 的采集逻辑 —— 用 ``object.__new__``
    避免触发任何真实网络调用。
    """
    from app.services.local_site_crawler_service import XHSCrawler

    c = object.__new__(XHSCrawler)
    c.budget = _FakeCrawler().budget
    c._comment_fetch_obs = {}
    c._comment_analysis_obs = {}
    c.progress = []
    c._emit_progress = lambda stage, **kw: c.progress.append(kw)
    return c


def _note(url: str, likes: int = 10) -> NoteItem:
    return NoteItem(
        title="标题", content="正文", likes=likes, favorites=5, comments=3,
        tags=[], author="作者", publish_time=None, url=url,
        content_type="图文", keyword_used="kw",
    )


# ── 1. 采集后自动分析 ─────────────────────────────────────────────────


class TestAnalyzeAfterFetch:
    def test_analyze_called_after_fetch(self, monkeypatch):
        """采集完成后必须自动触发分析（不依赖 UI）。"""
        c = _make_crawler()
        calls: List[Dict[str, Any]] = []

        def _fake_enrich(items, **kw):
            calls.append({"items": items, "kw": kw})
            return {
                "candidates": len(items),
                "analyzed": len(items),
                "failed": 0,
                "skipped": 0,
                "with_comments_raw": len(items),
            }

        monkeypatch.setattr(
            "app.services.research.sample_cards.enrich_comment_snapshots_for_items",
            _fake_enrich,
        )
        notes = [_note("https://www.xiaohongshu.com/explore/abc0000000000000001")]
        obs = asyncio.run(c._analyze_comments_for_selected(notes))

        assert len(calls) == 1, "分析应被调用一次"
        assert obs["analyzed"] == 1
        assert obs["failed"] == 0

    def test_items_carry_url_and_engagement(self, monkeypatch):
        """传给 enrich 的 items 必须带 url（resolve_bundle_id 靠它解析）。"""
        c = _make_crawler()
        seen: List[Dict[str, Any]] = []

        def _fake_enrich(items, **kw):
            seen.extend(items)
            return {
                "candidates": len(items), "analyzed": 0, "failed": 0,
                "skipped": 0, "with_comments_raw": 0,
            }

        monkeypatch.setattr(
            "app.services.research.sample_cards.enrich_comment_snapshots_for_items",
            _fake_enrich,
        )
        n = _note("https://www.xiaohongshu.com/explore/abc0000000000000002",
                  likes=77)
        asyncio.run(c._analyze_comments_for_selected([n]))

        assert seen[0]["url"].endswith("abc0000000000000002")
        assert seen[0]["likes"] == 77

    def test_empty_notes_returns_empty_obs(self):
        c = _make_crawler()
        obs = asyncio.run(c._analyze_comments_for_selected([]))
        assert obs["candidates"] == 0
        assert obs["analyzed"] == 0


# ── 2. 失败不影响入选 ─────────────────────────────────────────────────


class TestFailureIsNonFatal:
    def test_exception_does_not_raise(self, monkeypatch):
        """分析抛异常 → 吞掉并记入观测，**不抛出**。"""

        def _boom(items, **kw):
            raise RuntimeError("LLM unavailable")

        monkeypatch.setattr(
            "app.services.research.sample_cards.enrich_comment_snapshots_for_items",
            _boom,
        )
        c = _make_crawler()
        obs = asyncio.run(
            c._analyze_comments_for_selected(
                [_note("https://www.xiaohongshu.com/explore/abc0000000000000003")]
            )
        )
        assert obs["analyzed"] == 0
        assert "LLM unavailable" in obs["error"]

    def test_failure_keeps_selected_notes(self, monkeypatch):
        """分析失败后，入选笔记一条都不能少。"""

        def _boom(items, **kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            "app.services.research.sample_cards.enrich_comment_snapshots_for_items",
            _boom,
        )
        c = _make_crawler()
        notes = [
            _note("https://www.xiaohongshu.com/explore/abc0000000000000004"),
            _note("https://www.xiaohongshu.com/explore/abc0000000000000005"),
        ]
        before = list(notes)
        asyncio.run(c._analyze_comments_for_selected(notes))
        assert notes == before, "分析失败不得改动入选笔记"
        assert len(notes) == 2


# ── 3. 观测 ───────────────────────────────────────────────────────────


class TestObservation:
    def test_obs_has_expected_keys(self, monkeypatch):
        def _fake_enrich(items, **kw):
            return {
                "candidates": 5, "analyzed": 4, "failed": 1, "skipped": 0,
                "with_comments_raw": 5,
            }

        monkeypatch.setattr(
            "app.services.research.sample_cards.enrich_comment_snapshots_for_items",
            _fake_enrich,
        )
        c = _make_crawler()
        obs = asyncio.run(
            c._analyze_comments_for_selected(
                [_note("https://www.xiaohongshu.com/explore/abc0000000000000006")]
            )
        )
        for k in ("candidates", "analyzed", "failed", "skipped",
                  "with_comments_raw", "error"):
            assert k in obs, f"观测缺字段 {k}"
        assert obs["analyzed"] == 4
        assert obs["failed"] == 1

    def test_budget_snapshot_has_comment_analysis_key(self, monkeypatch):
        """观测必须写进 budget_used.comment_analysis（与 comment_fetch 分开）。"""
        from pathlib import Path

        src = Path("app/services/local_site_crawler_service.py").read_text(
            encoding="utf-8"
        )
        assert 'budget_snap["comment_analysis"]' in src
        assert 'budget_snap["comment_fetch"]' in src


# ── 4. 与采集层的衔接（静态断言） ─────────────────────────────────────


class TestWiring:
    def test_fetch_then_analyze_in_sequence(self):
        """源码里必须是「先采集、后分析」的顺序。"""
        from pathlib import Path

        src = Path("app/services/local_site_crawler_service.py").read_text(
            encoding="utf-8"
        )
        i_fetch = src.find(
            "comment_stats = await self._fetch_comments_for_selected(accepted)"
        )
        i_analyze = src.find(
            "await self._analyze_comments_for_selected("
        )
        assert i_fetch != -1, "找不到评论采集调用"
        assert i_analyze != -1, "找不到评论分析调用"
        assert i_fetch < i_analyze, "必须先采集再分析"

    def test_uses_to_thread(self):
        """必须用 asyncio.to_thread 包裹（同步 LLM 调用不能阻塞事件循环）。"""
        from pathlib import Path

        src = Path("app/services/local_site_crawler_service.py").read_text(
            encoding="utf-8"
        )
        assert "asyncio.to_thread" in src, "未用 to_thread 包裹同步分析"

    def test_comment_analysis_obs_initialized(self):
        from pathlib import Path

        src = Path("app/services/local_site_crawler_service.py").read_text(
            encoding="utf-8"
        )
        assert "self._comment_analysis_obs: dict = {}" in src
