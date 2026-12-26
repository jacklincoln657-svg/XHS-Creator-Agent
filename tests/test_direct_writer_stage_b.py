# -*- coding: utf-8 -*-
"""阶段 B：Direct Writer 门禁 / 隔离 / 失败保确认（无 LIVE_LLM）。"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.schemas import AgentRunResponse, NoteItem, ResearchBrief
from app.services.direct import insights_service as dis
from app.services.direct import task_service as dts
from app.services.direct import writer_service as dws
from app.services.content_opportunity import ContentOpportunity, EvidenceRef, OpportunityPack
from app.services.direct.task_store import load_task, save_task


@pytest.fixture()
def tasks_dir(tmp_path, monkeypatch):
    d = tmp_path / "direct_tasks"
    d.mkdir()
    monkeypatch.setattr("app.services.direct.task_store.TASKS_DIR", d)
    return d


def _brief() -> ResearchBrief:
    return ResearchBrief.model_validate(
        {
            "status": "ready",
            "assistant_reply": "ok",
            "subject": "职场新人",
            "domain": "职场",
            "task_goal": "真实分享",
            "search_keywords": ["职场"],
            "exclude_terms": [],
            "clarifying_question": "",
        }
    )


def _bind(task_id: str, run_id: str, stage: str = "results_ready") -> None:
    rec = load_task(task_id)
    rec["stage"] = stage
    rec["run_id"] = run_id
    rec["research_brief"] = _brief().model_dump(mode="json")
    rec["result_snapshot"] = {"count": 2, "has_items": True, "sample_titles": ["a", "b"]}
    save_task(rec)


def _mock_materials(monkeypatch, run_id: str):
    items = [
        {
            "title": "试用期崩溃了",
            "content": "每天开会到很晚，很焦虑。" * 5,
            "likes": 10,
            "url": "https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaa",
        },
        {
            "title": "新人适应期",
            "content": "前三个月最难，建议先活下来。" * 5,
            "likes": 8,
            "url": "https://www.xiaohongshu.com/explore/bbbbbbbbbbbbbbbb",
        },
    ]
    monkeypatch.setattr(
        dis,
        "load_run",
        lambda rid: {"run_id": rid, "status": "succeeded", "result_available": True}
        if rid == run_id
        else None,
    )
    monkeypatch.setattr(
        dis, "load_result", lambda rid: {"count": 2, "items": items} if rid == run_id else None
    )
    monkeypatch.setattr(dis, "load_bundle", lambda _n: None)
    monkeypatch.setattr(dis, "count_materials_with_comment_text", lambda _n: 0)


def _pack():
    return OpportunityPack(
        opportunities=[
            ContentOpportunity(
                title="试用期如何撑过焦虑周",
                audience_need="想知道怎么熬过开会地狱",
                novelty="给可执行的小步骤",
                limitations="样本有限",
                evidence=[
                    EvidenceRef(
                        note_id="aaaaaaaaaaaaaaaa",
                        note_title="试用期崩溃了",
                        kind="body",
                        text="每天开会到很晚，很焦虑",
                    )
                ],
            )
        ],
        observed_facts=["新人焦虑开会"],
        limitations=[],
    )


def test_writer_requires_angle_confirmed(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="职场新人", user_goal="真实分享")
    _bind(t["task_id"], "run_w1", stage="results_ready")
    _mock_materials(monkeypatch, "run_w1")
    with pytest.raises(dws.DirectWriterError) as ei:
        asyncio.run(dws.run_direct_writer(t["task_id"]))
    assert ei.value.code == "invalid_stage"


def test_writer_uses_bound_run_only(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="职场新人", user_goal="真实分享")
    _bind(t["task_id"], "run_w2")
    _mock_materials(monkeypatch, "run_w2")
    out = dis.prepare_direct_insights(t["task_id"], build_fn=lambda notes, **kw: _pack())
    dis.confirm_direct_angle(t["task_id"], angle_id=out["angle_candidates"][0]["angle_id"])

    captured = {}

    def fake_pipeline(req, **kwargs):
        captured["req"] = req
        assert req.material_source == "items"
        assert req.items and all(isinstance(n, NoteItem) for n in req.items)
        assert req.selected_opportunity_snapshot is not None
        assert req.selected_opportunity_snapshot.title
        return AgentRunResponse(
            analysis_summary="ok",
            top_keywords=[],
            top_tags=[],
            title_patterns=[],
            insight_points=[],
            results=[],
            audience_insights="",
        ), {}

    monkeypatch.setattr(dws, "run_direct_content_pipeline", fake_pipeline)
    result = asyncio.run(dws.run_direct_writer(t["task_id"]))
    assert result["writer_status"] == "succeeded"
    assert load_task(t["task_id"])["stage"] == "done"
    assert captured["req"].research_subject == "职场新人"


def test_writer_failure_keeps_confirm(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="职场新人", user_goal="真实分享")
    _bind(t["task_id"], "run_w3")
    _mock_materials(monkeypatch, "run_w3")
    out = dis.prepare_direct_insights(t["task_id"], build_fn=lambda notes, **kw: _pack())
    dis.confirm_direct_angle(t["task_id"], angle_id=out["angle_candidates"][0]["angle_id"])

    def boom(_req, **kwargs):
        raise RuntimeError("llm timeout")

    monkeypatch.setattr(dws, "run_direct_content_pipeline", boom)
    with pytest.raises(dws.DirectWriterError) as ei:
        asyncio.run(dws.run_direct_writer(t["task_id"]))
    assert ei.value.code == "writer_failed"
    rec = load_task(t["task_id"])
    assert rec["stage"] == "angle_confirmed"
    assert rec["angle_snapshot"]
    assert rec["writer_status"] == "failed"
    assert rec.get("writer_result") is None


def test_writer_does_not_overwrite_success_without_force(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="职场新人", user_goal="真实分享")
    _bind(t["task_id"], "run_w4")
    _mock_materials(monkeypatch, "run_w4")
    out = dis.prepare_direct_insights(t["task_id"], build_fn=lambda notes, **kw: _pack())
    dis.confirm_direct_angle(t["task_id"], angle_id=out["angle_candidates"][0]["angle_id"])

    def ok(_req, **kwargs):
        return AgentRunResponse(
            analysis_summary="v1",
            top_keywords=[],
            top_tags=[],
            title_patterns=[],
            insight_points=[],
            results=[],
            audience_insights="v1",
        ), {}

    monkeypatch.setattr(dws, "run_direct_content_pipeline", ok)
    r1 = asyncio.run(dws.run_direct_writer(t["task_id"]))
    assert r1["writer_result"]["analysis_summary"] == "v1"
    r2 = asyncio.run(dws.run_direct_writer(t["task_id"]))
    assert r2["reused_existing"] is True


def test_api_write_gate(tasks_dir, monkeypatch):
    client = TestClient(app)
    t = dts.create_direct_task(subject="职场新人", user_goal="真实分享")
    _bind(t["task_id"], "run_api_w")
    r = client.post(f"/direct/tasks/{t['task_id']}/write", json={})
    assert r.status_code == 400
    assert r.json()["detail"]["error"] == "invalid_stage"


def test_cross_task_cannot_write_other_run(tasks_dir, monkeypatch):
    a = dts.create_direct_task(subject="A", user_goal="分享")
    b = dts.create_direct_task(subject="B", user_goal="分享")
    _bind(a["task_id"], "run_a")
    _bind(b["task_id"], "run_b")
    _mock_materials(monkeypatch, "run_a")
    # B 绑不同 run，材料 mock 只认 run_a → B prepare 会 empty/missing
    monkeypatch.setattr(
        dis,
        "load_run",
        lambda rid: {"run_id": rid, "status": "succeeded", "result_available": True},
    )
    monkeypatch.setattr(
        dis,
        "load_result",
        lambda rid: {
            "count": 1,
            "items": [
                {
                    "title": "B专用",
                    "content": "bbb" * 30,
                    "url": "https://www.xiaohongshu.com/explore/bbbbbbbbbbbbbbbb",
                }
            ],
        }
        if rid == "run_b"
        else {
            "count": 2,
            "items": [
                {
                    "title": "试用期崩溃了",
                    "content": "每天开会到很晚，很焦虑。" * 5,
                    "url": "https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaa",
                },
                {
                    "title": "新人适应期",
                    "content": "前三个月最难，建议先活下来。" * 5,
                    "url": "https://www.xiaohongshu.com/explore/cccccccccccccccc",
                },
            ],
        },
    )
    monkeypatch.setattr(dis, "load_bundle", lambda _n: None)
    monkeypatch.setattr(dis, "count_materials_with_comment_text", lambda _n: 0)

    out_a = dis.prepare_direct_insights(a["task_id"], build_fn=lambda notes, **kw: _pack())
    dis.confirm_direct_angle(a["task_id"], angle_id=out_a["angle_candidates"][0]["angle_id"])
    # A 的确认 angle 不能被 B 拿去确认
    with pytest.raises(dis.DirectTaskInsightsError):
        dis.confirm_direct_angle(b["task_id"], angle_id=out_a["angle_candidates"][0]["angle_id"])
