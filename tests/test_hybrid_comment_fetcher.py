"""阶段三第 6 项：筛选后评论采集（HybridCommentFetcher）单测。

覆盖用户明确要求的两条硬边界：
1. 评论采集失败**绝不**把已入选笔记从 items 中删除；
2. 不能只把评论写入 Bundle 而不更新本次返回的 NoteItem。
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
    """记录每次 fetch_comments 调用，按 URL 返回预置结果。"""

    def __init__(self, results: Dict[str, Any]) -> None:
        self.results = results
        self.calls: List[str] = []
        self.closed = False

    async def fetch_comments(self, note_ref: str, *, limit: int = 20):
        self.calls.append(note_ref)
        r = self.results.get(note_ref)
        if r is None:
            return FakeCommentsResult(success=True, comments=[])
        if isinstance(r, Exception):
            raise r
        return r

    async def aclose(self) -> None:
        self.closed = True


def _patch_adapter(monkeypatch, adapter: FakeAdapter) -> None:
    """把 HybridCommentFetcher._make_adapter 指向假适配器。"""
    fetcher_holder = {}

    def _make(self):
        fetcher_holder["adapter"] = adapter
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


NID_A = "6af7f69e000000002403395c"
NID_B = "6afc0ddb000000001803a48e"


def _url(nid: str) -> str:
    return f"https://www.xiaohongshu.com/explore/{nid}"


# ── 测试 ──────────────────────────────────────────────────────────────


def test_comment_success_updates_bundle_and_noteitem(monkeypatch):
    """成功：评论合并进 Bundle，且 NoteItem.comments 计数同步更新。"""
    from app.services import note_bundle_store

    created: Dict[str, Any] = {}

    def _fake_merge(nid, comments, *, max_comments=50):
        created["nid"] = nid
        created["comments"] = comments
        # 真实 merge_comments 会把 dict 归一化为文本列表
        texts = [str(c.get("text", "")) for c in comments]
        b = note_bundle_store.NoteBundle(
            note_id=nid,
            title="t",
            url=_url(nid),
            meta_metrics=note_bundle_store.NoteMetaMetrics(
                likes=1, collects=1, comments=len(texts)
            ),
            raw_content="c",
            comments_raw=texts,
        )
        return b

    monkeypatch.setattr(
        "app.services.research.hybrid_comment_fetcher.merge_comments", _fake_merge
    )

    adapter = FakeAdapter(
        {
            _url(NID_A): FakeCommentsResult(
                success=True,
                comments=[
                    {"text": "评论一", "likes": 3},
                    {"text": "评论二", "likes": 1},
                ],
            )
        }
    )
    _patch_adapter(monkeypatch, adapter)

    n = _note(_url(NID_A), comments=0)
    fetcher = HybridCommentFetcher(max_reads=6)
    stats = asyncio.run(fetcher.fetch_for_selected([n]))

    assert stats.ok == 1
    assert stats.failed == 0
    assert stats.merged == 1
    assert stats.new_comments == 2

    # Bundle 侧
    assert created["nid"] == NID_A
    assert len(created["comments"]) == 2

    # NoteItem 侧（关键：Writer 需看到新评论计数）
    assert n.comments == 2


def test_comment_failure_does_not_drop_notes(monkeypatch):
    """关键边界 1：评论采集失败，已入选笔记**不**被移除。"""
    adapter = FakeAdapter(
        {
            _url(NID_A): FakeCommentsResult(
                success=False, error="opencli failed: timeout"
            )
        }
    )
    _patch_adapter(monkeypatch, adapter)

    notes = [_note(_url(NID_A)), _note(_url(NID_B))]
    before = list(notes)
    fetcher = HybridCommentFetcher(max_reads=6)
    stats = asyncio.run(fetcher.fetch_for_selected(notes))

    assert stats.failed == 1
    assert stats.ok == 0
    # 列表长度与成员完全不变
    assert len(notes) == len(before) == 2
    assert notes[0] is before[0]
    assert notes[1] is before[1]
    # 计数不被错误地改小
    assert notes[0].comments == 0


def test_comment_exception_does_not_drop_notes(monkeypatch):
    """适配器抛异常也不丢笔记。"""
    adapter = FakeAdapter({_url(NID_A): RuntimeError("boom")})
    _patch_adapter(monkeypatch, adapter)

    notes = [_note(_url(NID_A))]
    fetcher = HybridCommentFetcher(max_reads=6)
    stats = asyncio.run(fetcher.fetch_for_selected(notes))

    assert stats.failed == 1
    assert len(notes) == 1


def test_comment_budget_cap(monkeypatch):
    """预算上限：最多采集 max_reads 篇，其余跳过。"""
    urls = [f"https://www.xiaohongshu.com/explore/nid{i:016x}" for i in range(10)]
    adapter = FakeAdapter(
        {u: FakeCommentsResult(success=True, comments=[{"text": "x"}]) for u in urls}
    )
    _patch_adapter(monkeypatch, adapter)

    notes = [_note(u) for u in urls]
    fetcher = HybridCommentFetcher(max_reads=6)
    stats = asyncio.run(fetcher.fetch_for_selected(notes))

    assert stats.candidates == 10
    assert stats.attempted == 6
    assert len(adapter.calls) == 6
    assert stats.skipped_budget == 4
    assert stats.ok == 6
    # 所有笔记都还在
    assert len(notes) == 10


def test_comment_max_reads_zero_skips_all(monkeypatch):
    """预算为 0 → 完全不采集，但笔记保留。"""
    adapter = FakeAdapter({})
    _patch_adapter(monkeypatch, adapter)

    notes = [_note(_url(NID_A))]
    fetcher = HybridCommentFetcher(max_reads=0)
    stats = asyncio.run(fetcher.fetch_for_selected(notes))

    assert stats.attempted == 0
    assert adapter.calls == []
    assert len(notes) == 1


def test_existing_comments_are_merged_not_overwritten(monkeypatch):
    """关键边界：已有评论不重复覆盖或清空（真实验证 merge_comments）。"""
    from app.services import note_bundle_store

    nid = NID_A
    b = note_bundle_store.NoteBundle(
        note_id=nid,
        title="旧标题",
        url=_url(nid),
        meta_metrics=note_bundle_store.NoteMetaMetrics(
            likes=7, collects=3, comments=2
        ),
        raw_content="旧正文",
        comments_raw=["旧评论一", "旧评论二"],
    )
    note_bundle_store.save_bundle(b)

    merged = note_bundle_store.merge_comments(
        nid, [{"text": "旧评论一"}, {"text": "新评论"}], max_comments=50
    )
    assert merged is not None
    # 旧评论保留，新评论追加，重复的不重复加
    assert merged.comments_raw == ["旧评论一", "旧评论二", "新评论"]
    # 点赞/收藏不受影响
    assert merged.meta_metrics.likes == 7
    assert merged.meta_metrics.collects == 3
    # 计数单调递增
    assert merged.meta_metrics.comments == 3
    # 正文/标题不被评论合并改动
    assert merged.raw_content == "旧正文"
    assert merged.title == "旧标题"

    # 清理
    from app.services.note_bundle_store import note_path

    p = note_path(nid)
    if p.exists():
        p.unlink()


def test_merge_comments_missing_bundle_returns_none():
    """Bundle 不存在 → 返回 None，不抛异常（调用方不得因此丢笔记）。"""
    from app.services import note_bundle_store

    assert note_bundle_store.merge_comments("nonexistent_nid_xxxx", [{"text": "a"}]) is None


def test_comment_snapshot_preserved_on_merge(monkeypatch):
    """评论分析器不改：已有 comment_snapshot 在合并后保留。"""
    from app.services import note_bundle_store
    from app.services.note_bundle_store import note_path

    nid = NID_B
    snap = note_bundle_store.CommentAnalysisSnapshot(
        discussion_topic="讨论主题",
        consensus="共识",
        controversy="分歧",
        audience_dislikes="雷点",
        sentiment_trend="友好探讨",
    )
    b = note_bundle_store.NoteBundle(
        note_id=nid,
        title="t",
        url=_url(nid),
        meta_metrics=note_bundle_store.NoteMetaMetrics(likes=1, collects=1, comments=1),
        raw_content="c",
        comments_raw=["旧"],
        comment_snapshot=snap,
    )
    note_bundle_store.save_bundle(b)

    merged = note_bundle_store.merge_comments(nid, [{"text": "新"}], max_comments=50)
    assert merged is not None
    assert merged.comment_snapshot is not None
    assert merged.comment_snapshot.consensus == "共识"

    p = note_path(nid)
    if p.exists():
        p.unlink()


def test_noteitem_count_never_decreases(monkeypatch):
    """NoteItem.comments 只增不减（已有更大计数时不改小）。"""
    monkeypatch.setattr(
        "app.services.research.hybrid_comment_fetcher.merge_comments",
        lambda nid, comments, max_comments=50: None,
    )
    adapter = FakeAdapter(
        {_url(NID_A): FakeCommentsResult(success=True, comments=[{"text": "x"}])}
    )
    _patch_adapter(monkeypatch, adapter)

    n = _note(_url(NID_A), comments=99)
    fetcher = HybridCommentFetcher(max_reads=6)
    asyncio.run(fetcher.fetch_for_selected([n]))
    assert n.comments == 99


def test_session_failure_stops_remaining(monkeypatch):
    """会话失效 → 停止剩余读取，但已入选笔记保留。

    使用真实的 session 错误标记（见 opencli_limits.OPENCLI_SESSION_ERROR_MARKERS）。
    """
    adapter = FakeAdapter(
        {
            _url(NID_A): FakeCommentsResult(
                success=False,
                error="opencli failed: browser bridge not connected / session closed",
            ),
            _url(NID_B): FakeCommentsResult(success=True, comments=[{"text": "x"}]),
        }
    )
    _patch_adapter(monkeypatch, adapter)

    notes = [_note(_url(NID_A)), _note(_url(NID_B))]
    fetcher = HybridCommentFetcher(max_reads=6)
    stats = asyncio.run(fetcher.fetch_for_selected(notes))

    assert stats.session_guard is True
    assert stats.attempted == 1
    assert len(notes) == 2


def test_adapter_created_and_closed(monkeypatch):
    """适配器必须被关闭（避免进程泄漏）。"""
    adapter = FakeAdapter({})
    _patch_adapter(monkeypatch, adapter)

    fetcher = HybridCommentFetcher(max_reads=6)
    asyncio.run(fetcher.fetch_for_selected([_note(_url(NID_A))]))
    assert adapter.closed is True


def test_stats_to_dict_shape():
    d = CommentFetchStats(candidates=3, attempted=2, ok=1).to_dict()
    for k in (
        "candidates",
        "attempted",
        "ok",
        "failed",
        "empty",
        "merged",
        "new_comments",
        "skipped_budget",
        "session_guard",
        "elapsed_sec",
    ):
        assert k in d
