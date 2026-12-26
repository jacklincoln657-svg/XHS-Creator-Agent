# -*- coding: utf-8 -*-
"""Direct 写稿请求级 enable_external_research 闸门（离线，无 REAL_LLM/CRAWL）。"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.expression_strategy import ExpressionStrategy
from app.models.schemas import (
    AgentRunRequest,
    AgentRunResponse,
    ContentGenerateResponse,
    ContentItem,
    DirectWriteRequest,
    NoteItem,
    OpportunityCandidate,
    ResearchBrief,
)
from app.services.direct import insights_service as dis
from app.services.direct import task_service as dts
from app.services.direct import writer_service as dws
from app.services import writing_ammo as wa
from app.services.content_opportunity import (
    ContentOpportunity,
    EvidenceRef,
    OpportunityPack,
)
from app.services.direct_expression_strategy import ExpressionStrategyDecisionResult
from app.services.direct.task_store import load_task, save_task
from app.services.writing_ammo import WritingAmmoPack


@pytest.fixture()
def tasks_dir(tmp_path, monkeypatch):
    d = tmp_path / "direct_tasks"
    d.mkdir()
    monkeypatch.setattr("app.services.direct.task_store.TASKS_DIR", d)
    return d


@pytest.fixture()
def runs_dir(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setattr("app.services.debug_artifacts.ARTIFACT_ROOT", runs)
    return runs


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
    rec["result_snapshot"] = {"count": 1, "has_items": True, "sample_titles": ["a"]}
    save_task(rec)


def _mock_materials(monkeypatch, run_id: str) -> None:
    items = [
        {
            "title": "试用期崩溃了",
            "content": "每天开会到很晚，很焦虑。" * 5,
            "likes": 10,
            "url": "https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaa",
        }
    ]
    monkeypatch.setattr(
        dis,
        "load_run",
        lambda rid: {"run_id": rid, "status": "succeeded", "result_available": True}
        if rid == run_id
        else None,
    )
    monkeypatch.setattr(
        dis, "load_result", lambda rid: {"count": 1, "items": items} if rid == run_id else None
    )
    monkeypatch.setattr(dis, "load_bundle", lambda _n: None)
    monkeypatch.setattr(dis, "count_materials_with_comment_text", lambda _n: 0)


def _pack() -> OpportunityPack:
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


def _agent_req() -> AgentRunRequest:
    return AgentRunRequest(
        audience="大学生女性",
        tone="",
        topic_count=1,
        content_count_per_topic=1,
        material_source="items",
        research_subject="职场新人",
        task_goal="真实分享",
        content_angle="想知道怎么熬过开会地狱",
        items=[
            NoteItem(
                title="试用期崩溃了",
                content="每天开会到很晚，很焦虑。" * 5,
                likes=10,
                url="https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaa",
            )
        ],
        selected_opportunity_snapshot=OpportunityCandidate(
            index=0,
            title="试用期如何撑过焦虑周",
            audience_need="想知道怎么熬过开会地狱",
            novelty="给可执行的小步骤",
            limitations="样本有限",
            claim_type="hypothesis",
            evidence_strength="weak",
            evidence=[],
        ),
    )


def _empty_ammo() -> WritingAmmoPack:
    return WritingAmmoPack(
        content_material_block="【内容材料】stub",
        audience_insight_block="【受众洞察】stub",
        external_reference_block="",
    )


def _stub_pipeline_downstream(monkeypatch) -> Dict[str, int]:
    counts = {"strategy": 0, "contents": 0, "analyze": 0}

    def fake_analyze(notes):
        counts["analyze"] += 1
        # 轻量 stub：pipeline 只依赖可序列化字段，避免 AnalyzeResponse 全量装配
        return type(
            "AnalyzeStub",
            (),
            {
                "total_count": len(notes or []),
                "top_notes": [],
                "summary": "ok",
                "top_keywords": [],
                "top_tags": [],
                "title_patterns": [],
                "insight_points": [],
                "title_feature_stats": {
                    "average_title_length": 0.0,
                    "titles_with_numbers": 0,
                    "titles_with_recommendation_words": 0,
                    "titles_with_question_marks": 0,
                },
                "model_dump": lambda self=None, **kw: {
                    "total_count": len(notes or []),
                    "top_notes": [],
                    "summary": "ok",
                    "top_keywords": [],
                    "top_tags": [],
                    "title_patterns": [],
                    "insight_points": [],
                    "title_feature_stats": {
                        "average_title_length": 0.0,
                        "titles_with_numbers": 0,
                        "titles_with_recommendation_words": 0,
                        "titles_with_question_marks": 0,
                    },
                },
            },
        )()

    monkeypatch.setattr(dws, "analyze_notes", fake_analyze)

    def fake_decide(**kwargs):
        counts["strategy"] += 1
        strategy = ExpressionStrategy(
            genre="教程",
            stance="整理者",
            core_axis_reasoning="唯一主轴是帮新人撑过焦虑周，步骤为论据。",
            structure="先写问题再给步骤",
            first_person_policy="avoid",
            reasoning={
                "task_goal": "真实分享",
                "material_basis": [],
                "audience_need": "焦虑",
            },
        )
        return ExpressionStrategyDecisionResult(
            strategy=strategy,
            status="ok",
            attempts=1,
        )

    monkeypatch.setattr(dws, "decide_expression_strategy", fake_decide)

    def fake_generate(req):
        counts["contents"] += 1
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title=req.topic,
                    body="正文",
                    hashtags=["a"],
                    cta="",
                    image_suggestion="",
                    content_type="教程",
                )
            ]
        )

    monkeypatch.setattr(dws, "generate_contents", fake_generate)
    monkeypatch.setattr(dws, "render_prompt", lambda req: f"PROMPT:{req.topic}")
    return counts


# ── Schema / 默认 ─────────────────────────────────────────────────────


def test_direct_write_request_default_enable_external_research_true():
    req = DirectWriteRequest()
    assert req.enable_external_research is True


def test_direct_write_request_explicit_false():
    req = DirectWriteRequest(enable_external_research=False)
    assert req.enable_external_research is False


# ── 路由 → run_direct_writer ──────────────────────────────────────────


def test_api_write_passes_enable_external_research_false(tasks_dir, monkeypatch):
    client = TestClient(app)
    t = dts.create_direct_task(subject="职场新人", user_goal="真实分享")
    _bind(t["task_id"], "run_gate_api", stage="results_ready")
    _mock_materials(monkeypatch, "run_gate_api")
    out = dis.prepare_direct_insights(t["task_id"], build_fn=lambda notes, **kw: _pack())
    dis.confirm_direct_angle(t["task_id"], angle_id=out["angle_candidates"][0]["angle_id"])

    captured: Dict[str, Any] = {}

    async def fake_writer(task_id, **kwargs):
        captured.update(kwargs)
        captured["task_id"] = task_id
        return {
            "task": load_task(task_id),
            "writer_result": {},
            "writer_status": "succeeded",
            "writer_error": None,
            "writer_input_trace": {},
            "experience_confirmation": None,
            "reused_existing": False,
        }

    import app.api.routes_direct as rd

    monkeypatch.setattr(rd, "run_direct_writer", fake_writer)

    r = client.post(
        f"/direct/tasks/{t['task_id']}/write",
        json={"enable_external_research": False, "force": True},
    )
    assert r.status_code == 200
    assert captured.get("enable_external_research") is False


def test_api_write_default_omits_field_means_true(tasks_dir, monkeypatch):
    client = TestClient(app)
    t = dts.create_direct_task(subject="职场新人", user_goal="真实分享")
    _bind(t["task_id"], "run_gate_api2", stage="results_ready")
    _mock_materials(monkeypatch, "run_gate_api2")
    out = dis.prepare_direct_insights(t["task_id"], build_fn=lambda notes, **kw: _pack())
    dis.confirm_direct_angle(t["task_id"], angle_id=out["angle_candidates"][0]["angle_id"])

    captured: Dict[str, Any] = {}

    async def fake_writer(task_id, **kwargs):
        captured.update(kwargs)
        return {
            "task": load_task(task_id),
            "writer_result": {},
            "writer_status": "succeeded",
            "writer_error": None,
            "writer_input_trace": {},
            "experience_confirmation": None,
            "reused_existing": False,
        }

    import app.api.routes_direct as rd

    monkeypatch.setattr(rd, "run_direct_writer", fake_writer)

    r = client.post(f"/direct/tasks/{t['task_id']}/write", json={})
    assert r.status_code == 200
    assert captured.get("enable_external_research") is True


# ── run_direct_writer → pipeline ──────────────────────────────────────


def test_run_direct_writer_passes_flag_to_pipeline(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="职场新人", user_goal="真实分享")
    _bind(t["task_id"], "run_gate_w")
    _mock_materials(monkeypatch, "run_gate_w")
    out = dis.prepare_direct_insights(t["task_id"], build_fn=lambda notes, **kw: _pack())
    dis.confirm_direct_angle(t["task_id"], angle_id=out["angle_candidates"][0]["angle_id"])

    captured: Dict[str, Any] = {}

    def fake_pipeline(req, **kwargs):
        captured["kwargs"] = dict(kwargs)
        return AgentRunResponse(
            analysis_summary="ok",
            top_keywords=[],
            top_tags=[],
            title_patterns=[],
            insight_points=[],
            results=[],
            audience_insights="",
        ), {"writer_run_id": "direct_writer_test"}

    monkeypatch.setattr(dws, "run_direct_content_pipeline", fake_pipeline)

    asyncio.run(
        dws.run_direct_writer(t["task_id"], enable_external_research=False)
    )
    assert captured["kwargs"].get("enable_external_research") is False
    assert load_task(t["task_id"]).get("writer_input_trace", {}).get(
        "enable_external_research"
    ) is False

    asyncio.run(
        dws.run_direct_writer(t["task_id"], enable_external_research=True, force=True)
    )
    assert captured["kwargs"].get("enable_external_research") is True

    t2 = dts.create_direct_task(subject="职场新人", user_goal="真实分享")
    _bind(t2["task_id"], "run_gate_w2")
    _mock_materials(monkeypatch, "run_gate_w2")
    out2 = dis.prepare_direct_insights(
        t2["task_id"], build_fn=lambda notes, **kw: _pack()
    )
    dis.confirm_direct_angle(
        t2["task_id"], angle_id=out2["angle_candidates"][0]["angle_id"]
    )
    asyncio.run(dws.run_direct_writer(t2["task_id"]))
    assert captured["kwargs"].get("enable_external_research") is True


# ── pipeline → build_writing_ammo ─────────────────────────────────────


def test_pipeline_default_and_explicit_flags_reach_build_writing_ammo(
    runs_dir, monkeypatch
):
    counts = _stub_pipeline_downstream(monkeypatch)
    seen: List[bool] = []

    def capture_ammo(*args, **kwargs):
        seen.append(bool(kwargs.get("enable_external_research")))
        return _empty_ammo()

    monkeypatch.setattr(dws, "build_writing_ammo", capture_ammo)

    req = _agent_req()
    dws.run_direct_content_pipeline(req)
    dws.run_direct_content_pipeline(req, enable_external_research=True)
    dws.run_direct_content_pipeline(req, enable_external_research=False)

    assert seen == [True, True, False]
    assert counts["analyze"] == 3
    assert counts["strategy"] == 3
    assert counts["contents"] == 3


def test_pipeline_off_skips_assessment_and_react(runs_dir, monkeypatch):
    counts = _stub_pipeline_downstream(monkeypatch)
    called = {"assess": 0, "research": 0}

    def boom_assess(*a, **kw):
        called["assess"] += 1
        raise AssertionError("OFF 不应调用 assess_research_need")

    def boom_research(*a, **kw):
        called["research"] += 1
        raise AssertionError("OFF 不应调用 run_external_research")

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", boom_assess
    )
    monkeypatch.setattr(
        "app.services.external_research_service.run_external_research", boom_research
    )
    # 使用真实 build_writing_ammo（经 dws 命名空间）
    monkeypatch.setattr(dws, "build_writing_ammo", wa.build_writing_ammo)

    resp, _trace = dws.run_direct_content_pipeline(
        _agent_req(),
        enable_external_research=False,
    )
    assert called["assess"] == 0
    assert called["research"] == 0
    assert "【外部事实参考" not in (resp.audience_insights or "")
    assert counts["analyze"] == 1
    assert counts["strategy"] == 1
    assert counts["contents"] == 1


def test_build_writing_ammo_off_empty_external_block(monkeypatch):
    called = {"assess": 0, "research": 0}

    def boom_assess(*a, **kw):
        called["assess"] += 1
        raise AssertionError("should not assess")

    def boom_research(*a, **kw):
        called["research"] += 1
        raise AssertionError("should not research")

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", boom_assess
    )
    monkeypatch.setattr(
        "app.services.external_research_service.run_external_research", boom_research
    )

    pack = wa.build_writing_ammo(
        [
            NoteItem(
                title="t",
                content="c" * 40,
                likes=1,
                url="https://www.xiaohongshu.com/explore/cccccccccccccccc",
            )
        ],
        topic="职场新人",
        angle="焦虑",
        goal="真实分享",
        enable_external_research=False,
        allow_on_demand_analyze=False,
        allow_body_analyze=False,
    )
    assert called["assess"] == 0
    assert called["research"] == 0
    assert pack.external_reference_block == ""
