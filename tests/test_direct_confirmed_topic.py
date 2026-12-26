# -*- coding: utf-8 -*-
"""Direct 写稿阶段：用户确认的选题方案必须被原样采用。

覆盖产品语义：
- 候选选题生成阶段不变（前端仍可生成/选择多个候选）。
- 写稿阶段**不再**二次调用 generate_topics。
- Writer / Strategy / Critic / 阶段产物使用同一份确认快照。
- angle 不被旧的 content_angle 覆盖；title / why / caution / evidence 不丢失。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from app.models.schemas import (
    AgentRunRequest,
    ContentGenerateResponse,
    ContentItem,
    OpportunityCandidate,
)
from app.services.direct import writer_service as dws
from app.services.direct.task_store import load_task, save_task


CONFIRMED_TITLE = "《小小梦魇2》到底难在哪：手残玩家该不该入"
CONFIRMED_ANGLE = "犹豫玩家最关心我能不能玩下去"
CONFIRMED_WHY = "现有讨论停在排名，缺少关卡机制层面的适配判断"
CONFIRMED_CAUTION = "陶瓷小孩关卡仅一条评论提及，不能写成公认最难关卡"
CONFIRMED_EVIDENCE = "手残玩家关注入门门槛，如晕3D能否玩"


@pytest.fixture()
def isolated_dirs(tmp_path, monkeypatch):
    tasks = tmp_path / "direct_tasks"
    tasks.mkdir()
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setattr("app.services.direct.task_store.TASKS_DIR", tasks)
    monkeypatch.setattr("app.services.debug_artifacts.ARTIFACT_ROOT", runs)
    return tasks, runs


@pytest.fixture(autouse=True)
def _stub_research_need_assessment(monkeypatch):
    """隔离外部调研判定这一真实 LLM 入口。

    本文件验证的是「确认选题如何贯穿写稿」，与调研判定语义无关；
    不隔离时 `run_direct_content_pipeline` 会经
    `build_writing_ammo(enable_external_research=True)` 走到 `build_llm()`，
    在无网络/无响应时无限等待。
    """
    from app.models.external_facts import ResearchNeedAssessmentResult

    def fake_assess(*_a, **_kw):
        return ResearchNeedAssessmentResult(
            decision="SKIP", reason="test stub: no external research", ok=True
        )

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", fake_assess
    )


def _opportunity() -> OpportunityCandidate:
    return OpportunityCandidate(
        index=0,
        title=CONFIRMED_TITLE,
        audience_need=CONFIRMED_ANGLE,
        novelty=CONFIRMED_WHY,
        limitations=CONFIRMED_CAUTION,
        claim_type="hypothesis",
        evidence_strength="weak",
        evidence=[
            {
                "note_id": "n1",
                "note_title": "小小梦魇3部曲都玩完了",
                "kind": "comment",
                "text": CONFIRMED_EVIDENCE,
            }
        ],
    )


def _agent_req(**over: Any) -> AgentRunRequest:
    base = dict(
        audience="大学生女性",
        tone="",
        topic_count=1,
        content_count_per_topic=1,
        items=[],
        material_source="items",
        research_subject="小小梦魇2",
        task_goal="整理关卡与氛围评价要点",
        content_angle="从关卡设计切入",  # 旧的任务角度（与确认 angle 不同）
        prompt_template_path=None,
        selected_opportunity_snapshot=_opportunity(),
    )
    base.update(over)
    return AgentRunRequest(**base)


def _stub_contents(monkeypatch, *, writer_title: str = "WRITER 自己改的标题"):
    """stub Writer：故意返回与确认标题不同的标题，验证确定性兜底。"""

    def fake_generate_contents(req):
        assert "WRITER 自己改的标题" not in req.topic
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title=writer_title,
                    body="正文内容",
                    hashtags=["a", "b", "c"],
                    cta="",
                    image_suggestion="i",
                    content_type="测评",
                )
            ]
        )

    monkeypatch.setattr(dws, "generate_contents", fake_generate_contents)


def _stub_strategy(monkeypatch, captured: Dict[str, Any]):
    from app.models.expression_strategy import ExpressionStrategy

    def fake_decide(**kwargs):
        from app.services.direct_expression_strategy import (
            ExpressionStrategyDecisionResult,
        )

        captured.update(kwargs)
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
                "uncertainties": ["样本有限"],
            },
        )
        return ExpressionStrategyDecisionResult(
            strategy=strategy,
            status="ok",
            attempts=1,
            reason="stub",
        )

    monkeypatch.setattr(dws, "decide_expression_strategy", fake_decide)


def _build_task(tasks_dir, **snap_over: Any):
    from app.services.direct.task_store import create_task_record

    rec = create_task_record(subject="小小梦魇2", user_goal="整理评价要点")
    rec["stage"] = "angle_confirmed"
    rec["run_id"] = "run_stub_1"
    rec["content_angle"] = "从关卡设计与美术氛围切入"  # 旧角度，会与确认 angle 冲突
    snap = {
        "title": CONFIRMED_TITLE,
        "angle": CONFIRMED_ANGLE,
        "why": CONFIRMED_WHY,
        "caution": CONFIRMED_CAUTION,
        "evidence": [
            {
                "note_id": "n1",
                "note_title": "小小梦魇3部曲都玩完了",
                "kind": "comment",
                "text": CONFIRMED_EVIDENCE,
            }
        ],
        "writer_opportunity_block": "【用户选中的内容机会】\n机会：" + CONFIRMED_TITLE,
        "opportunity": {
            "index": 0,
            "title": CONFIRMED_TITLE,
            "audience_need": CONFIRMED_ANGLE,
            "novelty": CONFIRMED_WHY,
            "limitations": CONFIRMED_CAUTION,
            "claim_type": "hypothesis",
            "evidence_strength": "weak",
            "evidence": [
                {
                    "note_id": "n1",
                    "note_title": "小小梦魇3部曲都玩完了",
                    "kind": "comment",
                    "text": CONFIRMED_EVIDENCE,
                }
            ],
        },
    }
    snap.update(snap_over)
    rec["angle_snapshot"] = snap
    save_task(rec)
    return rec


# ────────────────────────────── 核心断言 ──────────────────────────────


def test_direct_writer_does_not_call_generate_topics(isolated_dirs, monkeypatch):
    """写稿阶段不再调用 generate_topics（模块上也已移除该符号）。"""
    assert not hasattr(dws, "generate_topics")

    tasks, runs = isolated_dirs
    rec = _build_task(tasks)
    _stub_strategy(monkeypatch, {})
    _stub_contents(monkeypatch)

    dws.run_direct_content_pipeline(
        _agent_req(),
        creator_experience="",
        task_id=rec["task_id"],
        research_run_id=rec["run_id"],
    )
    # 能跑通即证明没有走二次选题生成


def test_writer_uses_confirmed_title_and_reason(isolated_dirs, monkeypatch):
    """Writer Prompt 的选题标题 == 确认 title；reason == 确认 why。"""
    tasks, runs = isolated_dirs
    rec = _build_task(tasks)
    _stub_strategy(monkeypatch, {})
    _stub_contents(monkeypatch)

    resp, trace = dws.run_direct_content_pipeline(
        _agent_req(),
        creator_experience="",
        task_id=rec["task_id"],
        research_run_id=rec["run_id"],
    )

    run_dir = runs / trace["writer_run_id"]
    prompt_text = (run_dir / "04_writer_prompt.txt").read_text(encoding="utf-8")
    assert f"选题标题：\n{CONFIRMED_TITLE}" in prompt_text
    assert f"选题理由：\n{CONFIRMED_WHY}" in prompt_text

    # 成稿 topic 也是确认的那份
    topic = resp.results[0].topic
    assert topic.title == CONFIRMED_TITLE
    assert topic.reason == CONFIRMED_WHY


def test_writer_final_title_equals_confirmed_title(isolated_dirs, monkeypatch):
    """Writer 不得改写标题：最终稿件标题必须与确认 title 完全一致。"""
    tasks, runs = isolated_dirs
    rec = _build_task(tasks)
    _stub_strategy(monkeypatch, {})
    _stub_contents(monkeypatch, writer_title="WRITER 自己改的标题")

    resp, _trace = dws.run_direct_content_pipeline(
        _agent_req(),
        creator_experience="",
        task_id=rec["task_id"],
        research_run_id=rec["run_id"],
    )
    assert resp.results[0].contents[0].title == CONFIRMED_TITLE


def test_confirmed_angle_not_overridden_by_task_content_angle(isolated_dirs, monkeypatch):
    """确认快照的 angle 优先于任务创建时的 content_angle。"""
    tasks, runs = isolated_dirs
    rec = _build_task(tasks)
    captured: Dict[str, Any] = {}
    _stub_strategy(monkeypatch, captured)
    _stub_contents(monkeypatch)

    dws.run_direct_content_pipeline(
        _agent_req(),
        creator_experience="",
        task_id=rec["task_id"],
        research_run_id=rec["run_id"],
    )
    assert captured["content_angle"] == CONFIRMED_ANGLE
    assert captured["topic"] == CONFIRMED_TITLE
    assert captured["reason"] == CONFIRMED_WHY


def test_evidence_binding_preserved_in_prompt(isolated_dirs, monkeypatch):
    """evidence / caution / claim_type / evidence_strength 完整保留。"""
    tasks, runs = isolated_dirs
    rec = _build_task(tasks)
    _stub_strategy(monkeypatch, {})
    _stub_contents(monkeypatch)

    resp, trace = dws.run_direct_content_pipeline(
        _agent_req(),
        creator_experience="",
        task_id=rec["task_id"],
        research_run_id=rec["run_id"],
    )
    run_dir = runs / trace["writer_run_id"]
    prompt_text = (run_dir / "04_writer_prompt.txt").read_text(encoding="utf-8")
    assert CONFIRMED_EVIDENCE in prompt_text
    assert CONFIRMED_CAUTION in prompt_text
    assert "hypothesis" in prompt_text
    assert "weak" in prompt_text


def test_02_topics_artifact_marks_user_confirmed(isolated_dirs, monkeypatch):
    """02_topics.json 保留文件名，语义改为用户确认的选题方案。"""
    tasks, runs = isolated_dirs
    rec = _build_task(tasks)
    _stub_strategy(monkeypatch, {})
    _stub_contents(monkeypatch)

    _resp, trace = dws.run_direct_content_pipeline(
        _agent_req(),
        creator_experience="",
        task_id=rec["task_id"],
        research_run_id=rec["run_id"],
    )
    run_dir = runs / trace["writer_run_id"]
    data = json.loads((run_dir / "02_topics.json").read_text(encoding="utf-8"))["data"]

    assert data["source"] == "user_confirmed"
    assert data["generated_by_llm"] is False
    # 兼容既有消费者的 topics 数组结构
    assert isinstance(data["topics"], list) and len(data["topics"]) == 1
    assert data["topics"][0]["title"] == CONFIRMED_TITLE
    assert data["topics"][0]["reason"] == CONFIRMED_WHY
    # 完整确认快照
    snap = data["confirmed_snapshot"]
    assert snap["title"] == CONFIRMED_TITLE
    assert snap["angle"] == CONFIRMED_ANGLE
    assert snap["why"] == CONFIRMED_WHY
    assert snap["caution"] == CONFIRMED_CAUTION
    assert snap["claim_type"] == "hypothesis"
    assert snap["evidence_strength"] == "weak"
    assert snap["evidence"]
    assert snap["evidence"][0]["text"] == CONFIRMED_EVIDENCE


def test_stage_a_artifacts_still_complete(isolated_dirs, monkeypatch):
    """阶段 A 追溯产物完整。"""
    tasks, runs = isolated_dirs
    rec = _build_task(tasks)
    _stub_strategy(monkeypatch, {})
    _stub_contents(monkeypatch)

    _resp, trace = dws.run_direct_content_pipeline(
        _agent_req(),
        creator_experience="",
        task_id=rec["task_id"],
        research_run_id=rec["run_id"],
    )
    run_dir = runs / trace["writer_run_id"]
    for name in (
        "01_analysis.json",
        "01b_writing_ammo.json",
        "02_topics.json",
        "02b_expression_strategy.json",
        "04_writer_prompt.txt",
        "04_writer_prompt.json",
        "03_agent_generated.json",
    ):
        assert (run_dir / name).is_file(), f"缺产物 {name}"


def test_shared_path_still_calls_its_own_generate_topics():
    """回归：共享路径（项目一/二）仍使用自己的 generate_topics。"""
    from app.services import agent_service as ag

    assert hasattr(ag, "generate_topics")
    src = Path("app/services/agent_service.py").read_text(encoding="utf-8")
    assert "generate_topics(" in src


def test_candidate_stage_unchanged():
    """回归：候选选题生成阶段仍然产出多个候选（≤3），与 topic_count 无关。"""
    src = Path("app/services/direct/insights_service.py").read_text(encoding="utf-8")
    assert "len(filtered) >= 3" in src
    assert "pack_to_direct_payload" in src


def test_topic_count_param_still_accepted():
    """回归：写稿 API 的 topic_count 参数保留（契约兼容），不影响行为。"""
    from app.models.schemas import DirectWriteRequest

    req = DirectWriteRequest(topic_count=3)
    assert req.topic_count == 3


def test_critic_context_uses_confirmed_angle_not_task_angle(isolated_dirs):
    """Critic 的任务上下文用确认快照的 angle，不被旧 content_angle 覆盖。"""
    from app.services.direct.critic_service import build_direct_task_context

    rec = {
        "subject": "小小梦魇2",
        "user_goal": "整理评价要点",
        "content_angle": "旧的任务角度：从关卡设计与美术氛围切入",
        "writing_constraints": "",
        "angle_snapshot": {
            "title": CONFIRMED_TITLE,
            "angle": CONFIRMED_ANGLE,
            "why": CONFIRMED_WHY,
        },
    }
    ctx = build_direct_task_context(rec)
    assert f"内容角度：{CONFIRMED_ANGLE}" in ctx
    assert "旧的任务角度" not in ctx
    assert f"已确认选题：{CONFIRMED_TITLE}" in ctx


def test_critic_adopt_preserves_confirmed_title(isolated_dirs, monkeypatch):
    """采用修订稿时标题必须回退为确认标题（修订只改正文）。"""
    from app.services.direct import critic_service as dcs

    tasks, _runs = isolated_dirs
    rec = _build_task(tasks)
    rec["stage"] = "done"
    rec["writer_status"] = "succeeded"
    rec["writer_result"] = {
        "results": [
            {
                "topic": {"title": CONFIRMED_TITLE, "reason": CONFIRMED_WHY},
                "contents": [{"title": CONFIRMED_TITLE, "body": "原正文"}],
            }
        ],
        "audience_insights": "",
    }
    save_task(rec)

    snap = {
        "decision": "pending",
        "adopted_ready": True,
        "protection_violated": False,
        "protected_sentences": [],
        "changed": True,
        "draft_a": {"title": CONFIRMED_TITLE, "body": "原正文"},
        "draft_b": {"title": "审稿改写的标题", "body": "改写后的正文"},
    }
    rec["critic_result"] = snap
    save_task(rec)

    dcs.adopt_direct_critic_draft(rec["task_id"])

    stored = load_task(rec["task_id"])
    assert stored["writer_result"]["results"][0]["contents"][0]["title"] == CONFIRMED_TITLE
    assert stored["writer_result"]["results"][0]["contents"][0]["body"] == "改写后的正文"
