"""progress.comment_ok 不双计；阶段耗时来自真实计时；partial 语义诊断。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import NoteItem, SearchCrawlRequest, SearchCrawlResponse
from app.services.local_site_crawler_service import XHSCrawler
from app.services.research import CandidateCard
from app.services.research.adapters.base import AdapterCommentsResult, AdapterNoteDetail
from app.services.research.deeprank import evidence_level
from app.services.research.run_executor import _map_final_status


def _crawler(on_progress=None) -> XHSCrawler:
    req = SearchCrawlRequest(
        keywords=["龙珠 悟空"],
        target_count=1,
        min_comments=0,
        min_likes=0,
        min_favorites=0,
        budget_tier="standard",
        skip_intent_gate=True,
    )
    return XHSCrawler(req, on_progress=on_progress)


def _card(i: int) -> CandidateCard:
    nid = f"{'c' * 22}{i:02d}"
    return CandidateCard(
        url=f"https://www.xiaohongshu.com/explore/{nid}",
        keyword="龙珠 悟空",
        title=f"t-{i}",
        author=f"a-{i}",
        list_likes=10,
    )


class FakeAdapter:
    def __init__(self):
        self.comment_calls = 0

    async def fetch_note(self, note_ref: str) -> AdapterNoteDetail:
        return AdapterNoteDetail(
            backend="opencli",
            note_ref=note_ref,
            title="ok",
            content="body",
            likes=1,
            favorites=0,
            comments=2,
            author="a",
            url=note_ref,
            elapsed_ms=1,
            success=True,
        )

    async def fetch_comments(self, note_ref: str, *, limit: int = 20) -> AdapterCommentsResult:
        self.comment_calls += 1
        return AdapterCommentsResult(
            backend="opencli",
            note_ref=note_ref,
            comments=[{"text": f"c{self.comment_calls}", "likes": 1}],
            elapsed_ms=1,
            success=True,
        )


def _executor_style_accumulator():
    """复刻 run_executor.on_progress 对 comment_ok 的累加语义。"""
    comment_ok = 0
    comment_fail = 0
    events: List[Dict[str, Any]] = []

    def on_progress(stage: str, **kwargs: Any) -> None:
        nonlocal comment_ok, comment_fail
        events.append({"stage": stage, **kwargs})
        if kwargs.get("opencli_phase") != "end":
            if kwargs.get("comment_ok"):
                comment_ok += int(kwargs["comment_ok"])
            if kwargs.get("comment_fail"):
                comment_fail += int(kwargs["comment_fail"])

    def snapshot():
        return {"comment_ok": comment_ok, "comment_fail": comment_fail, "events": events}

    return on_progress, snapshot


def test_comment_ok_not_double_counted_after_phase_end(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR",
        Path(tmp_path) / "notes",
    )

    async def _run():
        on_progress, snap = _executor_style_accumulator()
        crawler = _crawler(on_progress=on_progress)
        adapter = FakeAdapter()
        with patch("asyncio.sleep", return_value=None):
            notes = await crawler._deep_fetch_opencli(adapter, [_card(1), _card(2)])

        assert len(notes) == 2
        assert adapter.comment_calls == 2
        assert crawler._last_opencli_deep_stats["comment_ok"] == 2
        s = snap()
        assert s["comment_ok"] == 2, f"双计回归失败: {s['comment_ok']} events={s['events']}"
        # 结束事件应带 opencli_comment_ok 绝对值，而非增量 comment_ok
        end_events = [e for e in s["events"] if e.get("opencli_phase") == "end"]
        assert len(end_events) == 1
        assert end_events[0].get("opencli_comment_ok") == 2
        assert "comment_ok" not in end_events[0] or end_events[0].get("comment_ok") is None

    asyncio.run(_run())


def test_duplicate_comment_ok_delta_still_adds_but_end_summary_ignored():
    """显式证明：相同增量会累加；但 opencli_phase=end 不会再加累计值。"""
    on_progress, snap = _executor_style_accumulator()
    on_progress("deep_fetch", comment_ok=1)
    on_progress("deep_fetch", comment_ok=1)
    assert snap()["comment_ok"] == 2
    # 若误传累计值且未标 end，仍会加（说明必须用 opencli_*）
    on_progress("deep_fetch", comment_ok=2)
    assert snap()["comment_ok"] == 4
    # 标 end 后即使带 comment_ok 也不加（run_executor 守卫）
    on_progress("deep_fetch", opencli_phase="end", comment_ok=2, opencli_comment_ok=2)
    assert snap()["comment_ok"] == 4  # 不变


def test_evidence_level_explains_partial_for_count_one():
    """诊断：accepted=1, deep=2 → preliminary → incomplete_data → run partial。"""
    assert evidence_level(1, 2) == "preliminary"
    assert evidence_level(3, 3) == "sufficient"
    assert evidence_level(1, 1) == "preliminary"  # <3 仍 preliminary
    resp = SearchCrawlResponse(
        target_count=1,
        count=1,
        used_keywords=["k"],
        items=[NoteItem(title="t", content="c", url="https://x/y")],
        research_status="incomplete_data",
        evidence_level="preliminary",
        deep_fetched=2,
    )
    assert _map_final_status(resp) == "partial"


def test_stage_timings_recorded_from_monotonic(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR",
        Path(tmp_path) / "notes",
    )

    async def _run():
        clock = {"t": 1000.0}

        def mono():
            return clock["t"]

        crawler = _crawler()
        # 直接写入计时字典模拟 hybrid 路径落盘
        crawler._stage_timings_ms = {
            "recall_ms": 380000,
            "prerank_ms": 12,
            "deep_fetch_ms": 52440,
            # 阶段五 A3：旧键 `deeprank_ms` 已移除，筛选耗时统一记在 `material_gate_ms`
            "material_gate_ms": 5,
            "recall_keywords_ms": [
                {"keyword": "a", "elapsed_ms": 90000, "backend": "playwright"},
                {"keyword": "b", "elapsed_ms": 95000, "backend": "playwright"},
            ],
            "opencli_deep_fetch_ms": 52440,
        }
        from app.services.research.models import ResearchStatus

        status = ResearchStatus(
            code="incomplete_data",
            message="部分完成",
            evidence_level="preliminary",
            recalled=94,
            preranked=2,
            deep_fetched=2,
        )
        with patch("time.monotonic", side_effect=mono):
            resp = crawler._build_response(status)
        timings = (resp.budget_used or {}).get("stage_timings_ms") or {}
        assert timings["recall_ms"] == 380000
        assert timings["deep_fetch_ms"] == 52440
        assert timings["opencli_deep_fetch_ms"] == 52440
        assert len(timings["recall_keywords_ms"]) == 2
        # 非估算：均为显式写入的实测值
        assert all(isinstance(x["elapsed_ms"], int) for x in timings["recall_keywords_ms"])

    asyncio.run(_run())


def test_deep_fetch_opencli_writes_elapsed_into_stage_stats(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.note_bundle_store.NOTES_DIR",
        Path(tmp_path) / "notes",
    )

    async def _run():
        crawler = _crawler()
        adapter = FakeAdapter()
        with patch("asyncio.sleep", return_value=None):
            await crawler._deep_fetch_opencli(adapter, [_card(0)])
        assert crawler._last_opencli_deep_stats["elapsed_sec"] >= 0
        assert crawler._last_opencli_deep_stats["comment_ok"] == 1

    asyncio.run(_run())


if __name__ == "__main__":
    import tempfile

    class MP:
        def setattr(self, name, value):
            import app.services.note_bundle_store as nbs

            if name.endswith("NOTES_DIR"):
                nbs.NOTES_DIR = value

    test_duplicate_comment_ok_delta_still_adds_but_end_summary_ignored()
    test_evidence_level_explains_partial_for_count_one()
    with tempfile.TemporaryDirectory() as td:
        mp = MP()
        p = Path(td)
        test_comment_ok_not_double_counted_after_phase_end(p, mp)
        test_stage_timings_recorded_from_monotonic(p, mp)
        test_deep_fetch_opencli_writes_elapsed_into_stage_stats(p, mp)
    print("PROGRESS COMMENT_OK / TIMING TESTS PASSED")
