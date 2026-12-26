# -*- coding: utf-8 -*-
"""`insight_checkpoint.stage_span`：阶段状态的统一写入入口。

守的是什么：进入写 running、正常退出写 done、异常退出写 failed，
以及「在 with 块内 return」不会被误写成 done。
"""
from __future__ import annotations

import pytest

from app.services.research import insight_checkpoint as ckpt
from app.services.research import run_store


@pytest.fixture()
def rid(tmp_path, monkeypatch):
    monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path)
    run_id = "run_span_1"
    (tmp_path / run_id).mkdir(parents=True, exist_ok=True)
    run_store.create_run_record(run_id=run_id, request_payload={"x": 1})
    return run_id


def _stages(rid):
    return (ckpt.read_pipeline(rid) or {}).get("stages") or {}


def test_enters_as_running_and_exits_done(rid):
    seen = {}
    with ckpt.stage_span(rid, "c_layer"):
        seen = _stages(rid)
    assert seen == {"c_layer": "running"}
    assert _stages(rid) == {"c_layer": "done"}


def test_exception_marks_failed_and_propagates(rid):
    with pytest.raises(RuntimeError):
        with ckpt.stage_span(rid, "b_layer"):
            raise RuntimeError("boom")
    assert _stages(rid) == {"b_layer": "failed"}


def test_return_inside_block_defaults_to_done(rid):
    def body():
        with ckpt.stage_span(rid, "a_layer"):
            return "early"

    assert body() == "early"
    assert _stages(rid) == {"a_layer": "done"}


def test_explicit_state_overrides_default(rid):
    with ckpt.stage_span(rid, "report_layer") as span:
        span.state = "failed"
    assert _stages(rid) == {"report_layer": "failed"}


def test_does_not_touch_crawl_status(rid):
    before = run_store.load_run(rid)
    with ckpt.stage_span(rid, "c_layer"):
        pass
    after = run_store.load_run(rid)
    assert after["status"] == before["status"]
    assert after["stage"] == before["stage"]


def test_merges_with_other_stages(rid):
    ckpt.patch_pipeline(rid, stages={"materials": "done"})
    with ckpt.stage_span(rid, "c_layer"):
        pass
    assert _stages(rid) == {"materials": "done", "c_layer": "done"}
