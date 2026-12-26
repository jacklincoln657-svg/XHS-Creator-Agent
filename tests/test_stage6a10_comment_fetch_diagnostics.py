# -*- coding: utf-8 -*-
"""阶段六 A6-10 定向回归：评论采集失败可诊断 + 风控快速失败。

覆盖三项修复：
1. **Fix 1** —— `CommentFetchStats.to_dict()` 必须带出 `per_note` 逐篇明细
   （此前漏掉，导致 result.json 只剩 failed=6，看不到失败原因）。
2. **Fix 2** —— 平台风控 / 签名失效 / 限流被识别为**会话级失败**，
   命中即停止剩余采集（不再逐篇等满 40s 超时）。
3. **Fix 2b** —— 会话级失败后，**未尝试的剩余篇数**必须被显式记账
   （`skipped_by_guard`），避免观测被误读为「只采了 1 篇」。

**不跑全量，只跑本文件。**
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.schemas import NoteItem
from app.services.research.hybrid_comment_fetcher import (
    CommentFetchStats,
    HybridCommentFetcher,
)


# ── 假适配器 ──────────────────────────────────────────────────────────


class FakeCommentsResult:
    def __init__(
        self,
        success: bool = True,
        comments: Optional[List[Dict[str, Any]]] = None,
        error: Optional[str] = None,
    ) -> None:
        self.success = success
        self.comments = comments or []
        self.error = error
        self.backend = "fake"
        self.note_ref = ""
        self.elapsed_ms = 0.0


class FakeAdapter:
    def __init__(self, results: Dict[str, Any]) -> None:
        self.results = results
        self.calls: List[str] = []

    async def fetch_comments(self, note_ref: str, *, limit: int = 20):
        self.calls.append(note_ref)
        r = self.results.get(note_ref)
        if r is None:
            return FakeCommentsResult(success=True, comments=[])
        if isinstance(r, Exception):
            raise r
        return r

    async def aclose(self) -> None:
        pass


def _patch_adapter(monkeypatch, adapter: FakeAdapter) -> None:
    def _make(self):
        return adapter

    monkeypatch.setattr(
        "app.services.research.hybrid_comment_fetcher.HybridCommentFetcher._make_adapter",
        _make,
    )


def _note(url: str, comments: int = 0) -> NoteItem:
    return NoteItem(
        title="标题",
        content="正文",
        author="作者",
        comments=comments,
        likes=10,
        favorites=5,
        tags=[],
        url=url,
        content_type="图文",
        keyword_used="kw",
    )


def _url(nid: str) -> str:
    return f"https://www.xiaohongshu.com/explore/{nid}"


# 真实运行 c28b439e… 中观察到的错误文案
RISK_CONTROL_MSG = (
    "Xiaohongshu security block: the note detail page was blocked by risk control."
)
SIGNED_URL_MSG = "xiaohongshu comments now requires a full signed URL"
RATE_LIMIT_MSG = "too many requests"
CAPTCHA_MSG = "captcha required"


# ── Fix 1：per_note 明细必须落盘 ────────────────────────────────────


class TestPerNoteDetailPersisted:
    """`to_dict()` 必须带出 per_note，否则失败原因无法离线诊断。"""

    def test_to_dict_contains_per_note(self):
        s = CommentFetchStats(candidates=3, attempted=2, failed=1)
        s.per_note.append({"index": 0, "error": "boom", "ok": False})
        d = s.to_dict()
        assert "per_note" in d, "to_dict() 必须带出 per_note"
        assert d["per_note"], "per_note 不应为空"
        assert d["per_note"][0]["error"] == "boom"

    def test_per_note_is_copied_not_aliased(self):
        """返回的应是副本，避免外部改动影响内部状态。"""
        s = CommentFetchStats()
        d = s.to_dict()
        d["per_note"].append({"index": 99})
        assert len(s.per_note) == 0, "per_note 不应与内部状态共享引用"

    def test_skipped_by_guard_in_dict(self):
        s = CommentFetchStats(skipped_by_guard=4)
        assert s.to_dict()["skipped_by_guard"] == 4


# ── Fix 2：风控 / 限流 / 签名失效 → 会话级失败，快速停止 ────────────


class TestRiskControlDetection:
    """风控类错误必须被 `_is_session_failure` 识别。"""

    @pytest.mark.parametrize(
        "msg",
        [
            RISK_CONTROL_MSG,
            SIGNED_URL_MSG,
            RATE_LIMIT_MSG,
            CAPTCHA_MSG,
            "blocked by risk control",
            "风控拦截",
            "访问频繁，请稍后再试",
        ],
    )
    def test_detected_as_session_failure(self, msg):
        assert HybridCommentFetcher._is_session_failure(msg) is True

    @pytest.mark.parametrize(
        "msg",
        [
            "",
            None,
            "network reset by peer",
            "HTTP 500 internal error",
        ],
    )
    def test_ordinary_errors_not_session_failure(self, msg):
        assert HybridCommentFetcher._is_session_failure(msg) is False

    def test_classify_opencli_error_message_session_for_risk_control(self):
        from app.services.research.adapters.opencli_adapter import (
            classify_opencli_error_message,
        )

        assert classify_opencli_error_message(RISK_CONTROL_MSG) == "session"
        assert classify_opencli_error_message(SIGNED_URL_MSG) == "session"


class TestRiskControlStopsRemaining:
    """风控命中后必须停止剩余采集，不逐篇等满超时。"""

    def _notes(self, n: int = 5) -> List[NoteItem]:
        return [_note(_url(f"nid_guard_{i:04d}")) for i in range(n)]

    def test_stops_after_first_risk_control(self, monkeypatch):
        notes = self._notes(5)
        adapter = FakeAdapter({
            _url("nid_guard_0000"): FakeCommentsResult(
                success=False, error=RISK_CONTROL_MSG
            ),
        })
        _patch_adapter(monkeypatch, adapter)

        f = HybridCommentFetcher(max_reads=5)
        st = asyncio.run(f.fetch_for_selected(notes, max_reads=5))

        assert st.session_guard is True, "风控必须触发 session_guard"
        assert len(adapter.calls) == 1, f"风控后应立即停止，实际调用 {len(adapter.calls)} 次"
        assert st.failed == 1
        # 剩余 4 篇未尝试 → 必须显式记账
        assert st.skipped_by_guard == 4, "剩余未采集篇数必须记账"
        assert st.attempted == 1

    def test_remaining_marked_skipped_in_per_note(self, monkeypatch):
        notes = self._notes(3)
        adapter = FakeAdapter({
            _url("nid_guard_0000"): FakeCommentsResult(
                success=False, error=SIGNED_URL_MSG
            ),
        })
        _patch_adapter(monkeypatch, adapter)

        f = HybridCommentFetcher(max_reads=3)
        st = asyncio.run(f.fetch_for_selected(notes, max_reads=3))

        skipped = [r for r in st.per_note if r.get("skipped")]
        assert len(skipped) == 2, "剩余篇数必须在 per_note 中标记 skipped"
        assert all(r["error"] == "session_guard" for r in skipped)

    def test_ordinary_failure_does_not_stop_remaining(self, monkeypatch):
        """普通失败（网络抖动）不应中断后续采集。"""
        notes = self._notes(3)
        adapter = FakeAdapter({
            _url("nid_guard_0000"): FakeCommentsResult(
                success=False, error="network reset by peer"
            ),
            _url("nid_guard_0001"): FakeCommentsResult(
                success=True, comments=[{"content": "好帖"}]
            ),
            _url("nid_guard_0002"): FakeCommentsResult(
                success=True, comments=[{"content": "不错"}]
            ),
        })
        _patch_adapter(monkeypatch, adapter)

        f = HybridCommentFetcher(max_reads=3)
        st = asyncio.run(f.fetch_for_selected(notes, max_reads=3))

        assert st.session_guard is False
        assert len(adapter.calls) == 3, "普通失败不应中断后续采集"
        assert st.ok == 2
        assert st.failed == 1
        assert st.skipped_by_guard == 0

    def test_exception_risk_control_also_stops(self, monkeypatch):
        """适配器抛异常且文案含风控时，同样应停止。"""
        notes = self._notes(4)
        adapter = FakeAdapter({
            _url("nid_guard_0000"): RuntimeError(RISK_CONTROL_MSG),
        })
        _patch_adapter(monkeypatch, adapter)

        f = HybridCommentFetcher(max_reads=4)
        st = asyncio.run(f.fetch_for_selected(notes, max_reads=4))

        assert st.session_guard is True
        assert len(adapter.calls) == 1
        assert st.skipped_by_guard == 3


# ── 回归护栏：失败绝不删除已入选笔记 ──────────────────────────────────


class TestFailureNeverRemovesSelected:
    """硬边界回归：评论采集失败绝不改变入选集合。"""

    def test_selected_notes_unchanged_on_guard(self, monkeypatch):
        notes = [_note(_url(f"nid_keep_{i:04d}")) for i in range(3)]
        adapter = FakeAdapter({
            _url("nid_keep_0000"): FakeCommentsResult(
                success=False, error=RISK_CONTROL_MSG
            ),
        })
        _patch_adapter(monkeypatch, adapter)

        f = HybridCommentFetcher(max_reads=3)
        before = list(notes)
        st = asyncio.run(f.fetch_for_selected(notes, max_reads=3))

        assert notes == before, "入选集合不得被修改"
        assert len(notes) == 3, "入选篇数不得减少"
        assert st.candidates == 3
