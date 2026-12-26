"""洞察分批分析编排：覆盖账本、批大小防护、失败不静默。不调真实模型。"""
from __future__ import annotations

import pytest

from app.services.research.insight_batch_analysis import (
    BatchTooLargeError,
    CoverageMismatchError,
    check_batch_fits,
    ledger_summary,
    run_corpus_batches,
    run_note_batches,
)
from app.services.research.insight_corpus import CorpusNote


def _note(n: int, note_id: str = "n1") -> CorpusNote:
    return CorpusNote(
        note_id=note_id,
        url=f"https://xhs/{note_id}",
        title="标题",
        source_keyword="k",
        comments=[f"c{i}" for i in range(n)],
    )


def _ok(texts, title):
    return {"n": len(texts), "texts": list(texts)}


def test_all_batches_succeed_and_cover_everything():
    note = _note(199)
    run = run_note_batches(note, _ok, batch_size=40)
    cov = run.coverage
    assert cov.total == 199
    assert cov.analyzed == 199
    assert cov.failed_batches == 0
    assert cov.failed_comments == 0
    assert cov.complete is True
    assert [o.size for o in run.outcomes] == [40, 40, 40, 40, 39]


def test_batch_indices_keep_global_position():
    note = _note(10)
    run = run_note_batches(note, _ok, batch_size=4)
    flat = [i for o in run.outcomes for i in o.indices]
    assert flat == list(range(10))


def test_batch_texts_match_indices():
    note = _note(10)
    run = run_note_batches(note, _ok, batch_size=4)
    for o in run.outcomes:
        for pos, idx in enumerate(o.indices):
            assert o.result["texts"][pos] == note.comments[idx]


def test_failed_batch_is_not_counted_as_analyzed():
    note = _note(10)

    def flaky(texts, title):
        if texts[0] == "c4":
            raise RuntimeError("boom")
        return _ok(texts, title)

    run = run_note_batches(
        note, flaky, batch_size=4, max_attempts=2, sleep=lambda _s: None
    )
    cov = run.coverage
    assert cov.analyzed == 6
    assert cov.failed_batches == 1
    assert cov.failed_comments == 4
    assert cov.complete is False
    cov.assert_balanced()


def test_retry_then_success_records_retries():
    note = _note(4)
    calls = {"n": 0}

    def once_fail(texts, title):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("429")
        return _ok(texts, title)

    sleeps = []
    run = run_note_batches(
        note, once_fail, batch_size=4, max_attempts=3, sleep=sleeps.append
    )
    assert run.coverage.analyzed == 4
    assert run.coverage.retries == 1
    assert run.outcomes[0].attempts == 2
    assert sleeps == [1.0]


def test_exhausted_retries_marked_failed():
    note = _note(4)

    def always_fail(texts, title):
        raise RuntimeError("down")

    run = run_note_batches(
        note, always_fail, batch_size=4, max_attempts=3, sleep=lambda _s: None
    )
    cov = run.coverage
    assert cov.analyzed == 0
    assert cov.failed_comments == 4
    assert cov.retries == 2
    assert run.outcomes[0].status == "failed"
    assert "down" in run.outcomes[0].error


def test_batch_too_large_raises_instead_of_silent_truncation():
    with pytest.raises(BatchTooLargeError):
        check_batch_fits(51)
    check_batch_fits(50)
    with pytest.raises(BatchTooLargeError):
        run_note_batches(_note(10), _ok, batch_size=51)


def test_batch_size_is_configurable_not_hardcoded():
    note = _note(20)
    for size in (1, 3, 7, 20):
        run = run_note_batches(note, _ok, batch_size=size)
        assert run.coverage.analyzed == 20
        assert len(run.outcomes) == (20 + size - 1) // size


def test_empty_note_has_zero_total():
    note = CorpusNote(note_id="e", url="", title="", source_keyword="")
    run = run_note_batches(note, _ok, batch_size=10)
    assert run.coverage.total == 0
    assert run.outcomes == []
    assert run.coverage.complete is False


def test_ledger_summary_balances():
    runs = run_corpus_batches(
        [_note(5, "a"), _note(7, "b")], _ok, batch_size=3
    )
    s = ledger_summary(runs)
    assert s["total_comments"] == 12
    assert s["analyzed_comments"] == 12
    assert s["failed_comments"] == 0
    assert s["coverage"] == 1.0
    assert s["all_complete"] is True
    assert len(s["per_note"]) == 2


def test_ledger_summary_reports_partial_coverage():
    def flaky(texts, title):
        if texts[0] == "c0":
            raise RuntimeError("x")
        return _ok(texts, title)

    runs = run_corpus_batches(
        [_note(4, "a")], flaky, batch_size=2, max_attempts=1, sleep=lambda _s: None
    )
    s = ledger_summary(runs)
    assert s["analyzed_comments"] == 2
    assert s["failed_comments"] == 2
    assert s["coverage"] == 0.5
    assert s["all_complete"] is False


def test_coverage_mismatch_is_detected():
    from app.services.research.insight_batch_analysis import NoteCoverage

    cov = NoteCoverage(note_id="x", total=10, analyzed=6, failed_comments=2)
    with pytest.raises(CoverageMismatchError):
        cov.assert_balanced()
