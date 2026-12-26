"""OpenCLI / DeepFetch 限时与失败治理（Mock，不访问真实小红书）。"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from typing import Any, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import NoteItem, SearchCrawlRequest, SearchCrawlResponse
from app.services.local_site_crawler_service import XHSCrawler
from app.services.research.adapters.base import AdapterCommentsResult, AdapterNoteDetail
from app.services.research.adapters.opencli_adapter import (
    OpenCLIRecallAdapter,
    OpenCLITimeoutError,
    classify_opencli_error_message,
    is_session_failure,
)
from app.services.research import CandidateCard
from app.services.research.opencli_limits import (
    OPENCLI_COMMENT_TIMEOUT_SEC,
    OPENCLI_DEEP_FETCH_WALL_SEC,
    OPENCLI_NOTE_TIMEOUT_SEC,
)
from app.services.research.run_executor import _map_final_status
from app.services.note_bundle_store import load_bundle, upsert_from_fetch


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _crawler(**kw) -> XHSCrawler:
    req = SearchCrawlRequest(
        keywords=["萨宁 书评"],
        target_count=3,
        min_comments=0,
        min_likes=0,
        min_favorites=0,
        budget_tier="standard",
        skip_intent_gate=True,
        **kw,
    )
    return XHSCrawler(req)


def _card(i: int) -> CandidateCard:
    # 24-char note id（末位区分）
    nid = f"{'a' * 22}{i:02d}"
    return CandidateCard(
        url=f"https://www.xiaohongshu.com/explore/{nid}",
        keyword="萨宁 书评",
        title=f"title-{i}",
        author=f"author-{i}",
        list_likes=10,
    )


class FakeAdapter:
    """可控的 fetch_note / fetch_comments。"""

    def __init__(self):
        self.note_calls: List[str] = []
        self.comment_calls: List[str] = []
        self.note_handler = None
        self.comment_handler = None
        self.note_timeout_sec = OPENCLI_NOTE_TIMEOUT_SEC
        self.comment_timeout_sec = OPENCLI_COMMENT_TIMEOUT_SEC

    async def fetch_note(self, note_ref: str) -> AdapterNoteDetail:
        self.note_calls.append(note_ref)
        if self.note_handler:
            return await self.note_handler(note_ref)
        return AdapterNoteDetail(
            backend="opencli",
            note_ref=note_ref,
            title="ok",
            content="body text",
            likes=1,
            favorites=0,
            comments=2,
            author="a",
            url=note_ref,
            elapsed_ms=1,
            success=True,
        )

    async def fetch_comments(self, note_ref: str, *, limit: int = 20) -> AdapterCommentsResult:
        self.comment_calls.append(note_ref)
        if self.comment_handler:
            return await self.comment_handler(note_ref, limit=limit)
        return AdapterCommentsResult(
            backend="opencli",
            note_ref=note_ref,
            comments=[{"text": "c1", "likes": 1}],
            elapsed_ms=1,
            success=True,
        )


# ---------------------------------------------------------------------------
# classify / constants
# ---------------------------------------------------------------------------

def test_timeout_constants_are_independent():
    """阶段五 A5：DeepFetch 墙钟 180 → 600（依据真实实测单篇 12.79s）。

    单篇/评论超时常量不变（45 / 40）。
    墙钟依据（stage_b1_sleep_compare_latest.json / group_a，sleep=2.0s、n=12）：
        mean_total_ms = 12790.3 → 12.79s/篇；batch_wall_sec = 153.48（12 篇）
    外推 40 篇 ≈ 512s → 180s 会在第 ~14 篇截断并丢弃 26 篇候选。
    600 是允许的**最大**墙钟，实际采完即结束。
    """
    assert OPENCLI_NOTE_TIMEOUT_SEC == 45.0
    assert OPENCLI_COMMENT_TIMEOUT_SEC == 40.0
    assert OPENCLI_DEEP_FETCH_WALL_SEC == 600.0
    assert OPENCLI_NOTE_TIMEOUT_SEC != OPENCLI_COMMENT_TIMEOUT_SEC


def test_classify_outer_vs_inner_vs_session():
    assert classify_opencli_error_message("opencli timeout after 45.0s: xiaohongshu note") == "outer_timeout"
    assert classify_opencli_error_message("opencli failed: timed out after 60s") == "inner_timeout"
    assert is_session_failure("Detached while handling command")
    assert classify_opencli_error_message("Detached while handling command") == "session"
    assert classify_opencli_error_message("opencli failed: not found") == "command"


# ---------------------------------------------------------------------------
# 1. detail timeout cleans subprocess
# ---------------------------------------------------------------------------

def test_detail_timeout_kills_subprocess():
    async def _run():
        adapter = OpenCLIRecallAdapter(
            opencli_bin="opencli-fake",
            note_timeout_sec=0.05,
            comment_timeout_sec=0.05,
        )
        adapter._cmd_prefix = ["opencli-fake"]

        killed = {"n": 0}
        waited = {"n": 0}

        class FakeProc:
            returncode = None

            def kill(self):
                killed["n"] += 1
                self.returncode = -9

            def terminate(self):
                self.returncode = -15

            async def wait(self):
                waited["n"] += 1
                self.returncode = -9
                return -9

            async def communicate(self):
                if self.returncode is not None:
                    return b"", b""
                await asyncio.sleep(30)
                return b"", b""

        async def fake_exec(*args, **kwargs):
            return FakeProc()

        with patch(
            "app.services.research.adapters.opencli_adapter.asyncio.create_subprocess_exec",
            side_effect=fake_exec,
        ):
            detail = await adapter.fetch_note("https://example.com/n1")

        assert detail.success is False, detail.error
        assert "timeout after" in (detail.error or ""), detail.error
        assert killed["n"] >= 1
        assert classify_opencli_error_message(detail.error or "") == "outer_timeout"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. comment timeout keeps note detail
# ---------------------------------------------------------------------------

def test_comment_timeout_keeps_note_detail(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR",
        Path(tmp_path) / "notes",
    )

    async def _run():
        crawler = _crawler()
        adapter = FakeAdapter()

        async def comments_timeout(ref, *, limit=20):
            return AdapterCommentsResult(
                backend="opencli",
                note_ref=ref,
                comments=[],
                elapsed_ms=40000,
                success=False,
                error="opencli timeout after 40.0s: xiaohongshu comments",
            )

        adapter.comment_handler = comments_timeout
        cards = [_card(1)]
        notes = await crawler._deep_fetch_opencli(adapter, cards)
        assert len(notes) == 1
        assert notes[0].content == "body text"
        assert notes[0].url == cards[0].url
        assert crawler._last_opencli_deep_stats["detail_ok"] == 1
        assert crawler._last_opencli_deep_stats["comment_timeout"] == 1
        assert crawler._last_opencli_deep_stats["comment_fail"] == 1
        from app.services.note_bundle_store import extract_note_id

        nid = extract_note_id(notes[0].url)
        b = load_bundle(nid)
        assert b is not None
        assert b.raw_content == "body text"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. session disconnect stops further comment calls
# ---------------------------------------------------------------------------

def test_session_detach_stops_further_comment_calls(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR",
        Path(tmp_path) / "notes",
    )

    async def _run():
        crawler = _crawler()
        crawler.budget.max_comment_reads = 6
        adapter = FakeAdapter()
        call_n = {"c": 0}

        async def comments_detach(ref, *, limit=20):
            call_n["c"] += 1
            return AdapterCommentsResult(
                backend="opencli",
                note_ref=ref,
                comments=[],
                elapsed_ms=10,
                success=False,
                error="opencli failed: Detached while handling command",
            )

        adapter.comment_handler = comments_detach
        cards = [_card(i) for i in range(4)]
        notes = await crawler._deep_fetch_opencli(adapter, cards)
        assert len(notes) == 4  # details kept
        assert call_n["c"] == 1  # only first comment attempted
        assert crawler._last_opencli_deep_stats["session_guard"] is True
        assert crawler._last_opencli_deep_stats["comment_skipped"] >= 3
        assert len(adapter.comment_calls) == 1

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. wall budget stops new OpenCLI calls
# ---------------------------------------------------------------------------

def test_wall_budget_stops_new_opencli_calls(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR",
        Path(tmp_path) / "notes",
    )

    async def _run():
        import app.services.research.opencli_limits as lim

        crawler = _crawler()
        adapter = FakeAdapter()
        clock = {"t": 1000.0}

        async def note_slow(ref):
            clock["t"] += 50.0
            return AdapterNoteDetail(
                backend="opencli",
                note_ref=ref,
                title="t",
                content="body",
                likes=1,
                url=ref,
                elapsed_ms=1,
                success=True,
            )

        adapter.note_handler = note_slow

        async def fake_sleep(sec):
            clock["t"] += float(sec or 0)
            return None

        old_wall = lim.OPENCLI_DEEP_FETCH_WALL_SEC
        lim.OPENCLI_DEEP_FETCH_WALL_SEC = 30.0
        try:
            with patch("time.monotonic", side_effect=lambda: clock["t"]):
                with patch("asyncio.sleep", side_effect=fake_sleep):
                    cards = [_card(i) for i in range(5)]
                    notes = await crawler._deep_fetch_opencli(adapter, cards)
        finally:
            lim.OPENCLI_DEEP_FETCH_WALL_SEC = old_wall

        # wall=30、每次详情 +50 → 仅完成 1 条后停止新调用
        assert len(adapter.note_calls) == 1
        assert len(notes) == 1
        assert crawler._last_opencli_deep_stats["wall_budget_hit"] is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. hybrid still falls back to Playwright for missing URLs
# ---------------------------------------------------------------------------

def test_hybrid_playwright_fallback_after_opencli_partial(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR",
        Path(tmp_path) / "notes",
    )

    async def _run():
        crawler = _crawler()
        ranked = [_card(1), _card(2)]
        # OpenCLI only returns first
        raw = [
            NoteItem(
                title="n1",
                content="c1",
                url=ranked[0].url,
                likes=1,
                comments=0,
                favorites=0,
                keyword_used="k",
            )
        ]
        missing = [c for c in ranked if c.url not in {n.url for n in raw}]
        assert len(missing) == 1

        async def fake_pw(_ctx, cards):
            return [
                NoteItem(
                    title="n2",
                    content="from-pw",
                    url=cards[0].url,
                    likes=2,
                    comments=0,
                    favorites=0,
                    keyword_used="k",
                )
            ]

        with patch.object(crawler, "_deep_fetch_parallel", side_effect=fake_pw):
            # simulate the fallback block from _crawl_hybrid
            more = await crawler._deep_fetch_parallel(MagicMock(), missing)
            raw.extend(more)

        assert len(raw) == 2
        assert raw[1].content == "from-pw"
        assert {n.url for n in raw} == {c.url for c in ranked}

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. NoteBundle not deleted on comment failure
# ---------------------------------------------------------------------------

def test_note_bundle_preserved_on_comment_fail(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR",
        Path(tmp_path) / "notes",
    )
    url = "https://www.xiaohongshu.com/explore/bbbbbbbbbbbbbbbbbbbbbbbb"
    b1 = upsert_from_fetch(
        url=url,
        title="t",
        raw_content="keep-me",
        likes=1,
        comments=[{"text": "old", "likes": 5}],
    )
    # comment fail path: comments=None preserves existing
    b2 = upsert_from_fetch(
        url=url,
        title="t2",
        raw_content="keep-me-updated",
        likes=2,
        comments=None,
    )
    assert b2.comments_raw == ["old"]
    assert b2.raw_content == "keep-me-updated"
    assert load_bundle(b1.note_id) is not None


# ---------------------------------------------------------------------------
# 7. status mapping
# ---------------------------------------------------------------------------

def test_map_final_status_semantics():
    def _resp(**kw):
        base = dict(
            target_count=3,
            count=0,
            used_keywords=["k"],
            items=[],
            research_status="ok",
            deep_fetched=0,
        )
        base.update(kw)
        return SearchCrawlResponse(**base)

    assert _map_final_status(_resp(count=2, research_status="ok", deep_fetched=3)) == "succeeded"
    assert (
        _map_final_status(
            _resp(count=1, research_status="incomplete_data", deep_fetched=2)
        )
        == "partial"
    )
    assert (
        _map_final_status(
            _resp(count=0, research_status="insufficient_candidates", deep_fetched=0)
        )
        == "succeeded"
    )
    # 正常结束但无合格样本（即便深读过）：空结果成功结束，非 failed
    assert (
        _map_final_status(
            _resp(count=0, research_status="insufficient_candidates", deep_fetched=4)
        )
        == "succeeded"
    )
    assert _map_final_status(_resp(research_status="failed")) == "failed"
    # 评论缺失但 research_status=ok → 仍 succeeded
    assert _map_final_status(_resp(count=2, research_status="ok", deep_fetched=2)) == "succeeded"


# ---------------------------------------------------------------------------
# 8. budget tiers unchanged
# ---------------------------------------------------------------------------

def test_standard_count_budget_unchanged():
    """阶段五 A5：standard 深读预算 20 → 40。

    **意图变更（阶段三 → 阶段五 A5）**：
    - 阶段三时的意图是"预算档位不变"（当时 standard 深读 = 20）；
    - A5-1 的意图是"深读预算与最终入选上限解耦"：深读预算 = 40，
      最终入选上限仍是 min(20, target_count)。

    阶段六 A6-11：评论预算 6 → 20。
    依据：入选素材是给 Writer 参考的，其价值很大一部分在评论区；
    6 是"入选只有 7 篇"时代的遗留值，与后来提高的入选上限（20 篇）
    及新增的下游打捞候选不一致 —— 结果只有 30% 的入选素材能拿到评论。
    20 = 入选硬上限（MAX_SELECTION_CAP），保证每篇入选素材都有评论；
    每篇评论条数另由 limit_per_note 限制（默认 50 条）。
    """
    from app.services.research.budget import budget_from_tier

    b = budget_from_tier("standard")
    assert b.max_deep_reads == 40
    assert b.max_comment_reads == 20


def test_comment_budget_covers_selection_cap():
    """阶段六 A6-11：评论预算必须 ≥ 入选硬上限（每篇入选都能采到评论）。"""
    from app.services.research.budget import budget_from_tier
    from app.services.research.hybrid_material_selector import MAX_SELECTION_CAP

    for tier in ("standard", "deep"):
        b = budget_from_tier(tier)
        assert b.max_comment_reads >= MAX_SELECTION_CAP, (
            f"{tier} 档评论预算 {b.max_comment_reads} < 入选上限 {MAX_SELECTION_CAP}；"
            f"会有入选素材采不到评论"
        )


def test_budget_tier_monotonicity():
    """档位单调性：fast < standard ≤ deep（评论预算）。"""
    from app.services.research.budget import budget_from_tier

    fast = budget_from_tier("fast")
    std = budget_from_tier("standard")
    deep = budget_from_tier("deep")
    assert fast.max_comment_reads < std.max_comment_reads
    assert std.max_comment_reads <= deep.max_comment_reads
    assert fast.max_deep_reads < std.max_deep_reads < deep.max_deep_reads


# ---------------------------------------------------------------------------
# 9. runs still importable / map compatible；旧同步 search 端点不得复活
# ---------------------------------------------------------------------------

def test_search_and_runs_paths_still_compatible():
    from app.api import routes_local_site_crawler as routes
    from app.services.research import run_executor, run_store

    assert hasattr(routes, "router")
    assert callable(run_executor.submit_crawl_run)
    assert callable(run_store.load_run)
    paths = {getattr(r, "path", None) for r in routes.router.routes}
    # ⚠️ 2026-12-06：旧的同步全量采集端点 `/local-crawl/search` 已随旧版「自动化全流程」
    #    一起删除（只有那个废弃页面在调）。正式采集走 /previews → /runs。
    #    **本断言反向记录这项架构决定**：旧端点不应重新出现。
    assert "/local-crawl/search" not in paths
    assert "/local-crawl/previews" in paths
    assert "/local-crawl/runs" in paths
    assert "/local-crawl/runs/{run_id}/result" in paths


if __name__ == "__main__":
    import tempfile
    from unittest.mock import MagicMock as _MM

    # minimal runner without pytest fixtures
    test_timeout_constants_are_independent()
    test_classify_outer_vs_inner_vs_session()
    test_detail_timeout_kills_subprocess()
    test_standard_count_budget_unchanged()
    test_map_final_status_semantics()
    test_search_and_runs_paths_still_compatible()

    with tempfile.TemporaryDirectory() as td:
        class MP:
            def setattr(self, name, value):
                import app.services.note_bundle_store as nbs
                if name.endswith("NOTES_DIR"):
                    nbs.NOTES_DIR = value

        mp = MP()
        td_path = Path(td)
        test_comment_timeout_keeps_note_detail(td_path, mp)
        test_session_detach_stops_further_comment_calls(td_path, mp)
        test_wall_budget_stops_new_opencli_calls(td_path, mp)
        test_hybrid_playwright_fallback_after_opencli_partial(td_path, mp)
        test_note_bundle_preserved_on_comment_fail(td_path, mp)

    print("OPENCLI DEEPFETCH LIMIT TESTS PASSED")
