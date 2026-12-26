"""评论阶段进度换算：累计状态 → `on_progress` 需要的增量。

不跑真实采集、不调真实 LLM。
"""
from __future__ import annotations

from app.services.research.insight_collection import (
    InsightCollectResult,
    NoteCollectRow,
    comment_progress_delta,
)
from app.services.research.models import CandidateCard


def _row(i: int, stop: str) -> NoteCollectRow:
    return NoteCollectRow(
        card=CandidateCard(url=f"https://xhs/{i}", keyword="k"),
        comments=[],
        stop_reason=stop,
        processed=stop != "unprocessed",
    )


def _coll(rows, failed: int = 0) -> InsightCollectResult:
    c = InsightCollectResult()
    c.rows = rows
    c.failed = failed
    return c


def test_delta_counts_only_attempted_notes():
    coll = _coll([_row(1, "ok"), _row(2, "ok"), _row(3, "unprocessed")])
    d_ok, d_fail, ok_now, fail_now = comment_progress_delta(coll, 0, 0)
    assert (d_ok, d_fail) == (2, 0)
    assert (ok_now, fail_now) == (2, 0)


def test_delta_is_incremental_not_cumulative():
    coll = _coll([_row(1, "ok"), _row(2, "ok"), _row(3, "ok")])
    d_ok, d_fail, ok_now, fail_now = comment_progress_delta(coll, 2, 0)
    assert (d_ok, d_fail) == (1, 0)
    assert ok_now == 3


def test_delta_counts_failures():
    coll = _coll([_row(1, "ok"), _row(2, "failed")], failed=1)
    d_ok, d_fail, _, _ = comment_progress_delta(coll, 0, 0)
    assert d_ok == 2
    assert d_fail == 1


def test_delta_never_goes_negative():
    """rows 变少（例如补采去重）时不得回退成负增量。"""
    coll = _coll([_row(1, "ok")])
    d_ok, d_fail, ok_now, fail_now = comment_progress_delta(coll, 5, 2)
    assert (d_ok, d_fail) == (0, 0)
    assert (ok_now, fail_now) == (5, 2)


def test_unprocessed_rows_do_not_count_as_progress():
    coll = _coll([_row(1, "unprocessed"), _row(2, "unprocessed")])
    d_ok, _, _, _ = comment_progress_delta(coll, 0, 0)
    assert d_ok == 0
