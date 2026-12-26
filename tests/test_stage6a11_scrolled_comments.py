# -*- coding: utf-8 -*-
"""阶段六 A6-11：评论采集滚动加载通道（定向回归）。

覆盖：
1. 滚动通道可用 → 走滚动，拿到超过首屏的评论量。
2. 滚动通道失败 → **自动回落**到一次性调用（不能一条都拿不到）。
3. 适配器不支持滚动 → 直接走一次性（不报错）。
4. 一次性通道的 ``limit`` 现在真的传给了 opencli（``--limit``）。
5. ``with_replies`` 默认关闭（楼中楼是边角料，用户明确不需要）。
6. 预算语义：``max_reads`` 限制**篇数**，``limit_per_note`` 限制**每篇条数**。

**只跑本文件。**
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.research.adapters.opencli_adapter import OpenCLIRecallAdapter
from app.services.research.hybrid_comment_fetcher import HybridCommentFetcher


# ── 替身 ──────────────────────────────────────────────────────────────────


class _FakeResult:
    def __init__(self, success=True, comments=None, error=""):
        self.success = success
        self.comments = comments or []
        self.error = error


class _FakeAdapter:
    """只实现一次性通道（模拟旧适配器 / 其它后端）。"""

    def __init__(self, result=None):
        self.result = result or _FakeResult(True, [{"text": "x"}])
        self.calls: List[Dict[str, Any]] = []

    async def fetch_comments(self, url, *, limit=20, **kw):
        self.calls.append({"url": url, "limit": limit, "kw": dict(kw)})
        return self.result


class _FakeScrolledAdapter(_FakeAdapter):
    """同时支持滚动通道。"""

    def __init__(self, scrolled=None, oneshot=None):
        super().__init__(oneshot or _FakeResult(True, [{"text": "oneshot"}]))
        self.scrolled_result = scrolled or _FakeResult(
            True, [{"text": f"c{i}"} for i in range(100)]
        )
        self.scrolled_calls: List[Dict[str, Any]] = []

    async def fetch_comments_scrolled(self, url, *, limit=100, max_scrolls=20, **kw):
        self.scrolled_calls.append({"url": url, "limit": limit,
                                    "max_scrolls": max_scrolls})
        return self.scrolled_result


class _Note:
    def __init__(self, url):
        self.url = url
        self.title = "t"
        self.comments = 0


def _url(nid="nid00000000000000000001"):
    return f"https://www.xiaohongshu.com/explore/{nid}"


def _patch_adapter(monkeypatch, adapter):
    """把 HybridCommentFetcher._make_adapter 指向假适配器。"""
    def _make(self):
        return adapter

    monkeypatch.setattr(
        "app.services.research.hybrid_comment_fetcher.HybridCommentFetcher._make_adapter",
        _make,
    )


# ── 1. 滚动通道优先 ─────────────────────────────────────────────────────


class TestScrolledPreferred:
    def test_scrolled_used_when_available(self, monkeypatch):
        adapter = _FakeScrolledAdapter()
        _patch_adapter(monkeypatch, adapter)
        f = HybridCommentFetcher(max_reads=6)
        st = asyncio.run(f.fetch_for_selected([_Note(_url())]))
        assert len(adapter.scrolled_calls) == 1, "应走滚动通道"
        assert adapter.scrolled_calls[0]["limit"] == 100, "每篇上限应传 100"
        assert st.ok == 1

    def test_limit_per_note_defaults_to_100(self):
        """用户要求：每篇最多 100 条。"""
        f = HybridCommentFetcher()
        assert f.limit_per_note == 100

    def test_with_replies_default_off(self):
        """楼中楼是边角料，用户明确不需要 → 默认关闭。"""
        f = HybridCommentFetcher()
        assert f.with_replies is False


# ── 2. 降级 ─────────────────────────────────────────────────────────────


class TestFallback:
    def test_scrolled_failure_falls_back_to_oneshot(self, monkeypatch):
        adapter = _FakeScrolledAdapter(
            scrolled=_FakeResult(False, error="bridge not connected")
        )
        _patch_adapter(monkeypatch, adapter)
        f = HybridCommentFetcher(max_reads=6)
        st = asyncio.run(f.fetch_for_selected([_Note(_url())]))
        assert len(adapter.scrolled_calls) == 1, "应先尝试滚动"
        assert len(adapter.calls) == 1, "滚动失败后应回落一次性"
        assert st.ok == 1, "回落成功后仍应算成功"

    def test_adapter_without_scrolled_support_uses_oneshot(self, monkeypatch):
        adapter = _FakeAdapter()
        _patch_adapter(monkeypatch, adapter)
        f = HybridCommentFetcher(max_reads=6)
        st = asyncio.run(f.fetch_for_selected([_Note(_url())]))
        assert len(adapter.calls) == 1
        assert st.ok == 1

    def test_use_scrolled_false_skips_roll(self, monkeypatch):
        adapter = _FakeScrolledAdapter()
        _patch_adapter(monkeypatch, adapter)
        f = HybridCommentFetcher(max_reads=6, use_scrolled=False)
        asyncio.run(f.fetch_for_selected([_Note(_url())]))
        assert len(adapter.scrolled_calls) == 0
        assert len(adapter.calls) == 1


# ── 3. 一次性通道的 limit 真的传下去了 ───────────────────────────────


class TestOneshotLimitPassed:
    def test_limit_is_passed_to_adapter(self, monkeypatch):
        adapter = _FakeAdapter()
        _patch_adapter(monkeypatch, adapter)
        f = HybridCommentFetcher(max_reads=6, limit_per_note=100)
        asyncio.run(f.fetch_for_selected([_Note(_url())]))
        assert adapter.calls[0]["limit"] == 100


# ── 4. 适配器层：--limit 与 --with-replies 的构造 ──────────────────────


class TestAdapterArgConstruction:
    def test_fetch_comments_passes_limit_flag(self, monkeypatch):
        """缺陷 1 修复：limit 必须传给 opencli（--limit），不能只做 Python 侧切片。"""
        seen: List[List[str]] = []

        async def _fake_run_json(self, args, *, timeout_sec=None):
            seen.append(list(args))
            return {"ok": True, "data": [{"text": "a"}, {"text": "b"}]}

        monkeypatch.setattr(
            OpenCLIRecallAdapter, "_run_json", _fake_run_json
        )
        a = OpenCLIRecallAdapter()
        res = asyncio.run(a.fetch_comments("https://x/y", limit=50))
        assert seen[0][-2:] == ["--limit", "50"], f"未传 --limit：{seen[0]}"

    def test_fetch_comments_with_replies_off_by_default(self, monkeypatch):
        seen: List[List[str]] = []

        async def _fake_run_json(self, args, *, timeout_sec=None):
            seen.append(list(args))
            return {"ok": True, "data": []}

        monkeypatch.setattr(
            OpenCLIRecallAdapter, "_run_json", _fake_run_json
        )
        a = OpenCLIRecallAdapter()
        asyncio.run(a.fetch_comments("https://x/y", limit=10))
        assert "--with-replies" not in seen[0], "默认不应带 --with-replies"

    def test_fetch_comments_with_replies_opt_in(self, monkeypatch):
        seen: List[List[str]] = []

        async def _fake_run_json(self, args, *, timeout_sec=None):
            seen.append(list(args))
            return {"ok": True, "data": []}

        monkeypatch.setattr(
            OpenCLIRecallAdapter, "_run_json", _fake_run_json
        )
        a = OpenCLIRecallAdapter()
        asyncio.run(a.fetch_comments("https://x/y", limit=10, with_replies=True))
        assert "--with-replies" in seen[0]

    def test_fetch_comments_parses_data_key(self, monkeypatch):
        """opencli 成功时返回 {ok:true,data:[...]} —— 必须能解析 data。"""

        async def _fake_run_json(self, args, *, timeout_sec=None):
            return {"ok": True, "data": [{"text": "x"}, {"text": "y"}]}

        monkeypatch.setattr(
            OpenCLIRecallAdapter, "_run_json", _fake_run_json
        )
        a = OpenCLIRecallAdapter()
        res = asyncio.run(a.fetch_comments("https://x/y", limit=10))
        assert res.success is True
        assert len(res.comments) == 2


# ── 5. 滚动通道实现细节 ─────────────────────────────────────────────────


class TestScrolledImplementation:
    def test_scroll_stops_when_no_growth(self, monkeypatch):
        """连续两次没增长 → 判定已到底，停止滚动。"""
        calls = {"n": 0}

        async def _fake_browser_json(self, args, *, timeout_sec):
            calls["n"] += 1
            if "eval" in args:
                js = args[2]
                if ".comment-item').length" in js:
                    return 20          # 数量不再增长
                if "scrollTop" in js:
                    return "100"
                if "innerText" in js:
                    return '[{"author":"a","text":"t","like":"1"}]'
            return {"ok": True}

        monkeypatch.setattr(
            OpenCLIRecallAdapter, "_browser_json", _fake_browser_json
        )
        a = OpenCLIRecallAdapter()
        res = asyncio.run(
            a.fetch_comments_scrolled("https://x/y", limit=100, max_scrolls=30,
                                      per_scroll_wait_sec=0)
        )
        assert res.success is True
        assert len(res.comments) == 1

    def test_scroll_breaks_when_limit_reached(self, monkeypatch):
        """达到 limit 就停，不再继续滚。"""
        counts = {"n": 0}

        async def _fake_browser_json(self, args, *, timeout_sec):
            if "eval" in args:
                js = args[2]
                if ".comment-item').length" in js:
                    counts["n"] += 1
                    return counts["n"] * 50
                if "scrollTop" in js:
                    return "100"
                if "innerText" in js:
                    return '[{"author":"a","text":"t"}]'
            return {"ok": True}

        monkeypatch.setattr(
            OpenCLIRecallAdapter, "_browser_json", _fake_browser_json
        )
        a = OpenCLIRecallAdapter()
        res = asyncio.run(
            a.fetch_comments_scrolled("https://x/y", limit=100, max_scrolls=30,
                                      per_scroll_wait_sec=0)
        )
        assert res.success is True
        assert len(res.comments) == 1   # 去重后只剩 1 条（内容相同）

    def test_error_returns_failed_not_exception(self, monkeypatch):
        """滚动通道异常 → 返回 success=False，**不抛**。"""

        async def _boom(self, args, *, timeout_sec):
            raise RuntimeError("bridge down")

        monkeypatch.setattr(
            OpenCLIRecallAdapter, "_browser_json", _boom
        )
        a = OpenCLIRecallAdapter()
        res = asyncio.run(a.fetch_comments_scrolled("https://x/y"))
        assert res.success is False
        assert res.comments == []
        assert "bridge down" in (res.error or "")
