# -*- coding: utf-8 -*-
"""Batch2A：Direct 研究结果读取、run 归属、轮询同步（无 REAL_CRAWL）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.schemas import ResearchBrief
from app.services.direct import task_service as dts
from app.services.direct.task_store import load_task, save_task


@pytest.fixture()
def tasks_dir(tmp_path, monkeypatch):
    d = tmp_path / "direct_tasks"
    d.mkdir()
    monkeypatch.setattr("app.services.direct.task_store.TASKS_DIR", d)
    return d


def _ready_brief() -> ResearchBrief:
    return ResearchBrief.model_validate(
        {
            "status": "ready",
            "assistant_reply": "ok",
            "subject": "郴州旅游",
            "domain": "旅游",
            "task_goal": "分享",
            "search_keywords": ["郴州"],
            "exclude_terms": [],
            "clarifying_question": "",
        }
    )


def _bind_crawling(task_id: str, run_id: str) -> None:
    rec = load_task(task_id)
    assert rec
    rec["stage"] = "crawling"
    rec["run_id"] = run_id
    rec["preview_id"] = "prev_x"
    rec["scope_fingerprint"] = "fp_x"
    rec["research_brief"] = _ready_brief().model_dump(mode="json")
    save_task(rec)


def test_task_a_cannot_read_task_b_run(tasks_dir, monkeypatch):
    a = dts.create_direct_task(subject="任务A", user_goal="分享")
    b = dts.create_direct_task(subject="任务B", user_goal="分享")
    _bind_crawling(a["task_id"], "run_a")
    _bind_crawling(b["task_id"], "run_b")

    runs = {
        "run_a": {
            "run_id": "run_a",
            "status": "succeeded",
            "result_available": True,
            "stage": "done",
        },
        "run_b": {
            "run_id": "run_b",
            "status": "succeeded",
            "result_available": True,
            "stage": "done",
        },
    }
    results = {
        "run_a": {
            "count": 1,
            "items": [{"title": "A笔记", "content": "aaa" * 20, "likes": 1}],
            "target_count": 20,
            "used_keywords": [],
        },
        "run_b": {
            "count": 1,
            "items": [{"title": "B笔记", "content": "bbb" * 20, "likes": 1}],
            "target_count": 20,
            "used_keywords": [],
        },
    }

    monkeypatch.setattr(dts, "load_run", lambda rid: runs.get(rid))
    monkeypatch.setattr(dts, "load_result", lambda rid: results.get(rid))

    out_a = dts.get_direct_research_result(a["task_id"])
    out_b = dts.get_direct_research_result(b["task_id"])
    assert out_a["run_id"] == "run_a"
    assert out_b["run_id"] == "run_b"
    assert out_a["notes_brief"][0]["title"] == "A笔记"
    assert out_b["notes_brief"][0]["title"] == "B笔记"
    # A 的权威 run 不是 B
    assert load_task(a["task_id"])["run_id"] == "run_a"


def test_crawling_not_results_ready(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_crawling(t["task_id"], "run_live")
    monkeypatch.setattr(
        dts,
        "load_run",
        lambda rid: {
            "run_id": rid,
            "status": "running",
            "stage": "deep_fetch",
            "result_available": False,
            "progress": {"recalled": 10, "deep_accepted": 2},
        },
    )
    pub = dts.sync_direct_task_run(t["task_id"])
    assert pub["stage"] == "crawling"
    with pytest.raises(dts.DirectTaskError) as ei:
        dts.get_direct_research_result(t["task_id"])
    assert ei.value.code == "result_not_ready"


def test_failed_run_cannot_writer_stage(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_crawling(t["task_id"], "run_fail")
    monkeypatch.setattr(
        dts,
        "load_run",
        lambda rid: {
            "run_id": rid,
            "status": "failed",
            "error": "browser crashed",
            "result_available": False,
        },
    )
    pub = dts.sync_direct_task_run(t["task_id"])
    assert pub["stage"] == "failed"
    with pytest.raises(dts.DirectTaskError) as ei:
        dts.get_direct_research_result(t["task_id"])
    assert ei.value.code == "research_failed"


def test_empty_result_not_results_ready(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_crawling(t["task_id"], "run_empty")
    monkeypatch.setattr(
        dts,
        "load_run",
        lambda rid: {
            "run_id": rid,
            "status": "succeeded",
            "result_available": True,
        },
    )
    monkeypatch.setattr(
        dts,
        "load_result",
        lambda rid: {"count": 0, "items": [], "target_count": 20, "used_keywords": []},
    )
    pub = dts.sync_direct_task_run(t["task_id"])
    assert pub["stage"] == "failed"
    assert "没有找到可用" in (pub.get("error") or "")


def test_success_sets_results_ready_and_snapshot(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_crawling(t["task_id"], "run_ok")
    monkeypatch.setattr(
        dts,
        "load_run",
        lambda rid: {"run_id": rid, "status": "succeeded", "result_available": True},
    )
    monkeypatch.setattr(
        dts,
        "load_result",
        lambda rid: {
            "count": 2,
            "items": [
                {"title": "笔记一", "content": "内容" * 30, "likes": 3},
                {"title": "笔记二", "content": "内容" * 30, "likes": 1},
            ],
            "target_count": 20,
            "used_keywords": ["郴州"],
        },
    )
    pub = dts.sync_direct_task_run(t["task_id"])
    assert pub["stage"] == "results_ready"
    assert pub["result_snapshot"]["count"] == 2
    assert "笔记一" in pub["result_snapshot"]["sample_titles"]

    res = dts.get_direct_research_result(t["task_id"])
    assert res["count"] == 2
    assert res["items_for_client"] is False
    assert len(res["notes_brief"]) == 2


def test_missing_run_file_fails(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_crawling(t["task_id"], "run_gone")
    monkeypatch.setattr(dts, "load_run", lambda rid: None)
    with pytest.raises(dts.DirectTaskError) as ei:
        dts.sync_direct_task_run(t["task_id"])
    assert ei.value.code == "run_not_found"


def test_api_research_status_and_result(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_crawling(t["task_id"], "run_api")
    monkeypatch.setattr(
        dts,
        "load_run",
        lambda rid: {
            "run_id": rid,
            "status": "succeeded",
            "result_available": True,
            "progress": {"deep_accepted": 4},
        },
    )
    monkeypatch.setattr(
        dts,
        "load_result",
        lambda rid: {
            "count": 1,
            "items": [{"title": "API笔记", "content": "x" * 40, "likes": 2}],
            "target_count": 20,
            "used_keywords": [],
        },
    )
    client = TestClient(app)
    st = client.get(f"/direct/tasks/{t['task_id']}/research-status")
    assert st.status_code == 200, st.text
    body = st.json()
    assert body["task"]["stage"] == "results_ready"
    assert body["run_id"] == "run_api"

    rs = client.get(f"/direct/tasks/{t['task_id']}/research-result")
    assert rs.status_code == 200, rs.text
    assert rs.json()["notes_brief"][0]["title"] == "API笔记"
    assert rs.json()["items_for_client"] is False


def test_api_rejects_result_while_running(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_crawling(t["task_id"], "run_busy")
    monkeypatch.setattr(
        dts,
        "load_run",
        lambda rid: {"run_id": rid, "status": "running", "result_available": False},
    )
    client = TestClient(app)
    r = client.get(f"/direct/tasks/{t['task_id']}/research-result")
    assert r.status_code == 400
    assert r.json()["detail"]["error"] == "result_not_ready"


def test_frontend_has_direct_poll_and_restore():
    from pathlib import Path

    html = (Path(__file__).resolve().parents[1] / "static" / "generate.html").read_text(
        encoding="utf-8"
    )
    assert "/direct/tasks/" in html
    assert "research-status" in html
    assert "research-result" in html
    assert "restoreDirectTaskIfAny" in html
    assert "startDirectPoll" in html
    assert 'id="directResultsBox"' in html
