# -*- coding: utf-8 -*-
"""阶段 A：Direct writer_run 追溯性（策略快照 + Writer 实际 Prompt + SHA + Task 绑定）。

无 LIVE_LLM：用 stub 替换 LLM 环节，验证产物结构与一致性。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.models.schemas import (
    AgentRunResponse,
    ContentGenerateResponse,
    ContentItem,
)
from app.services.direct import writer_service as dws
from app.services.direct.task_store import load_task, save_task


@pytest.fixture(autouse=True)
def _stub_research_need_assessment(monkeypatch):
    """隔离外部调研判定这一真实 LLM 入口。

    本文件验证 Writer 追溯性产物，与调研判定语义无关；不隔离时
    `run_direct_content_pipeline` 会经 `build_writing_ammo` 触发真实 LLM 调用。
    """
    from app.models.external_facts import ResearchNeedAssessmentResult

    def fake_assess(*_a, **_kw):
        return ResearchNeedAssessmentResult(
            decision="SKIP", reason="test stub: no external research", ok=True
        )

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", fake_assess
    )


@pytest.fixture()
def isolated_dirs(tmp_path, monkeypatch):
    tasks = tmp_path / "direct_tasks"
    tasks.mkdir()
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setattr("app.services.direct.task_store.TASKS_DIR", tasks)
    monkeypatch.setattr("app.services.debug_artifacts.ARTIFACT_ROOT", runs)
    return tasks, runs


def _confirmed_snapshot():
    """用户确认的完整选题方案快照（Direct 写稿阶段的选题唯一来源）。"""
    return {
        "title": "确认的选题",
        "angle": "从关卡设计切入",
        "why": "值得做",
        "caution": "样本小",
        "writer_opportunity_block": "【用户选中的内容机会】\n机会：确认的切入",
        "evidence": [],
        "opportunity": {
            "index": 0,
            "title": "确认的选题",
            "audience_need": "从关卡设计切入",
            "novelty": "值得做",
            "limitations": "样本小",
            "claim_type": "interpretation",
            "evidence_strength": "medium",
            "evidence": [],
        },
    }


def _stub_strategy(monkeypatch):
    from app.models.expression_strategy import ExpressionStrategy

    def fake_decide(**kwargs):
        from app.services.direct_expression_strategy import (
            ExpressionStrategyDecisionResult,
        )

        strategy = ExpressionStrategy(
            genre="测评",
            stance="分析者",
            core_axis_reasoning="唯一主轴是帮犹豫玩家判断适不适合，表现细节作论据。",
            structure="表现→后果→评价",
            first_person_policy="avoid",
            reasoning={
                "task_goal": "整理评价要点",
                "audience_need": "帮犹豫的玩家判断",
                "material_basis": ["材料条目A"],
            },
            uncertainties=["样本小"],
        )
        return ExpressionStrategyDecisionResult(
            strategy=strategy,
            status="ok",
            errors=[],
            raw_response="{}",
            attempts=1,
            model="stub",
            elapsed_ms=1,
        )

    monkeypatch.setattr(dws, "decide_expression_strategy", fake_decide)


def _stub_contents(monkeypatch):
    def fake_generate_contents(request):
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="标题",
                    body="正文",
                    hashtags=["#a"],
                    cta="",
                    image_suggestion="配图",
                    content_type="测评",
                )
            ]
        )

    monkeypatch.setattr(dws, "generate_contents", fake_generate_contents)


def _build_task(tasks_dir):
    from app.services.direct.task_store import create_task_record

    rec = create_task_record(subject="小小梦魇2", user_goal="整理评价要点")
    rec["stage"] = "angle_confirmed"
    rec["run_id"] = "run_stub_1"
    rec["angle_snapshot"] = _confirmed_snapshot()
    save_task(rec)
    return rec


def test_writer_run_snapshot_has_strategy_prompt_and_binding(
    isolated_dirs, monkeypatch
):
    tasks, runs = isolated_dirs
    rec = _build_task(tasks)

    _stub_strategy(monkeypatch)
    _stub_contents(monkeypatch)

    # 绕开真实材料加载与机会快照，直接调管线
    from app.models.schemas import AgentRunRequest, OpportunityCandidate

    req = AgentRunRequest(
        audience="大学生女性",
        tone="",
        topic_count=1,
        content_count_per_topic=1,
        items=[],
        material_source="items",
        research_subject="小小梦魇2",
        task_goal="整理评价要点",
        content_angle="从关卡设计切入",
        prompt_template_path=None,
        selected_opportunity_snapshot=OpportunityCandidate(
            index=0,
            title="确认的选题",
            audience_need="从关卡设计切入",
            novelty="值得做",
            limitations="样本小",
            claim_type="interpretation",
            evidence_strength="medium",
            evidence=[],
        ),
    )

    resp, trace = dws.run_direct_content_pipeline(
        req,
        creator_experience="",
        task_id=rec["task_id"],
        research_run_id=rec["run_id"],
    )

    writer_run_id = trace["writer_run_id"]
    run_dir = runs / writer_run_id
    assert run_dir.is_dir()

    # 策略快照落盘且字段齐全
    snap = json.loads((run_dir / "02b_expression_strategy.json").read_text(encoding="utf-8"))["data"]
    assert snap["task_id"] == rec["task_id"]
    assert snap["research_run_id"] == rec["run_id"]
    assert snap["writer_run_id"] == writer_run_id
    assert snap["status"] == "ok"
    assert snap["strategy"]["genre"] == "测评"
    assert snap["strategy_block_sha256"]
    # R-3 修复：落盘内容必须已含内容追踪与 pipeline_run_id
    assert snap["content_request_traces"]
    assert snap["pipeline_run_id"] == writer_run_id

    # Writer 实际 Prompt 已落盘，且策略块逐字命中
    prompt_path = run_dir / "04_writer_prompt.txt"
    meta_path = run_dir / "04_writer_prompt.json"
    assert prompt_path.is_file() and meta_path.is_file()
    prompt_text = prompt_path.read_text(encoding="utf-8")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert snap["constraint_block"] in prompt_text
    assert meta["strategy_block_in_prompt"] is True
    assert meta["strategy_block_sha256"] == snap["strategy_block_sha256"]
    assert meta["writer_prompt_sha256"]
    assert meta["prompt_template_sha256"]
    assert meta["task_id"] == rec["task_id"]
    assert meta["research_run_id"] == rec["run_id"]

    # 成稿落盘
    assert (run_dir / "03_agent_generated.json").is_file()


def test_task_writer_runs_summary_appended(isolated_dirs, monkeypatch):
    tasks, runs = isolated_dirs
    rec = _build_task(tasks)

    _stub_strategy(monkeypatch)
    _stub_contents(monkeypatch)

    from app.models.schemas import AgentRunRequest, OpportunityCandidate

    req = AgentRunRequest(
        audience="大学生女性",
        tone="",
        topic_count=1,
        content_count_per_topic=1,
        items=[],
        material_source="items",
        research_subject="小小梦魇2",
        task_goal="整理评价要点",
        content_angle="从关卡设计切入",
        prompt_template_path=None,
        selected_opportunity_snapshot=OpportunityCandidate(
            index=0,
            title="确认的选题",
            audience_need="从关卡设计切入",
            novelty="值得做",
            limitations="样本小",
            claim_type="interpretation",
            evidence_strength="medium",
            evidence=[],
        ),
    )

    resp, trace = dws.run_direct_content_pipeline(
        req,
        creator_experience="",
        task_id=rec["task_id"],
        research_run_id=rec["run_id"],
    )

    dws._append_writer_run_summary(rec, trace)
    save_task(rec)

    stored = load_task(rec["task_id"])
    runs_list = stored["writer_runs"]
    assert len(runs_list) == 1
    item = runs_list[0]
    assert item["writer_run_id"] == trace["writer_run_id"]
    assert item["research_run_id"] == rec["run_id"]
    assert item["strategy_genre"] == "测评"
    assert item["content_type"] == "测评"
    assert item["strategy_block_sha256"] == trace["strategy_block_sha256"]
    assert item["writer_prompt_sha256"]
    # Task 侧不复制策略正文 / Prompt 正文
    assert "constraint_block" not in item
    assert "writer_prompt" not in item
    assert "strategy" not in item


def test_multiple_writer_runs_append_not_replace(isolated_dirs, monkeypatch):
    tasks, runs = isolated_dirs
    rec = _build_task(tasks)

    _stub_strategy(monkeypatch)
    _stub_contents(monkeypatch)

    from app.models.schemas import AgentRunRequest, OpportunityCandidate

    req = AgentRunRequest(
        audience="大学生女性",
        tone="",
        topic_count=1,
        content_count_per_topic=1,
        items=[],
        material_source="items",
        research_subject="小小梦魇2",
        task_goal="整理评价要点",
        content_angle="从关卡设计切入",
        prompt_template_path=None,
        selected_opportunity_snapshot=OpportunityCandidate(
            index=0,
            title="确认的选题",
            audience_need="从关卡设计切入",
            novelty="值得做",
            limitations="样本小",
            claim_type="interpretation",
            evidence_strength="medium",
            evidence=[],
        ),
    )

    ids = []
    for _ in range(2):
        _resp, trace = dws.run_direct_content_pipeline(
            req,
            creator_experience="",
            task_id=rec["task_id"],
            research_run_id=rec["run_id"],
        )
        dws._append_writer_run_summary(rec, trace)
        ids.append(trace["writer_run_id"])

    save_task(rec)
    stored = load_task(rec["task_id"])
    assert len(stored["writer_runs"]) == 2
    assert ids[0] != ids[1]
    assert [r["writer_run_id"] for r in stored["writer_runs"]] == ids


def test_render_prompt_matches_chain_rendering():
    """render_prompt 必须与实际 LLM 调用同源（否则保存的 Prompt 不能作为证据）。"""
    from langchain_core.prompts import ChatPromptTemplate

    from app.models.schemas import ContentGenerateRequest
    from app.services.content_service import (
        build_prompt_vars,
        load_prompt_template,
        render_prompt,
    )

    request = ContentGenerateRequest(
        topic="T",
        reason="R",
        audience="A",
        tone="由表达策略与任务决定",
        count=1,
        audience_insights="I",
        task_context="【Direct 表达策略（成文必须遵守）】\n- 文体 genre：测评",
        prompt_template_path=None,
    )
    template = load_prompt_template(request.prompt_template_path)
    prompt = ChatPromptTemplate.from_template(template)
    chain_text = "\n".join(
        str(m.content) for m in prompt.format_prompt(**build_prompt_vars(request)).to_messages()
    )
    assert render_prompt(request) == chain_text
