# -*- coding: utf-8 -*-
"""共享创作核心接线（项目二对齐）· 单元测试。

覆盖范围（对应 P5 Mock 回放的可复用部分）：
  · 选题优先级：用户确认 > IntentPack > 模型候选
  · constraints 传递（不与 task_goal 重复、不与 opportunity_summary 合并）
  · 策略失败 / Critic 失败 → 状态留痕 + Writer 结果保留
  · 未启用 → 旧行为不变
  · 返回契约：可选字段默认 None，旧消费方不受影响
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.models.schemas import AgentRunRequest, AgentRunResponse, NoteItem
from app.services import agent_service as ag
from app.services import shared_creation_core as scc

ROOT = Path(__file__).resolve().parents[1]


def _note(nid: str = "n1") -> NoteItem:
    return NoteItem(
        title="笔记标题", content="笔记正文内容", likes=0, comments=0, url="", note_id=nid
    )


def _mock_strategy_decider(calls: dict):
    from app.models.expression_strategy import ExpressionStrategy, StrategyReasoning
    from app.services.direct_expression_strategy import ExpressionStrategyDecisionResult

    def _decide(**kw):
        calls["strategy"] = calls.get("strategy", 0) + 1
        st = ExpressionStrategy(
            genre="推荐",
            stance="观察者",
            core_axis_reasoning="唯一主轴是把可核对要点讲清，服务当前推荐任务。",
            structure="现象说明与可核对要点",
            first_person_policy="optional",
            reasoning=StrategyReasoning(
                task_goal=kw.get("task_goal", ""),
                material_basis=["样本 #1"],
                audience_need=kw.get("opportunity_summary", ""),
            ),
            uncertainties=["证据有限"],
        )
        return ExpressionStrategyDecisionResult(
            strategy=st,
            status="ok",
            errors=[],
            raw_response="",
            attempts=1,
            model="MOCK",
            elapsed_ms=1,
        )

    return _decide


def _mock_critic(calls: dict):
    def _critic(**kw):
        calls["critic"] = calls.get("critic", 0) + 1
        return {
            "draft_a": {"title": kw.get("draft_title"), "body": kw.get("draft_body")},
            "draft_b": {"title": kw.get("draft_title"), "body": kw.get("draft_body")},
            "critic": {"issues": []},
            "revised": False,
            "changed": False,
            "adopted_ready": False,
            "review_status": "PASS",
        }

    return _critic


def _mock_writer(calls: dict):
    from app.models.schemas import ContentGenerateResponse, ContentItem, TopicGenerateResponse, TopicItem

    def _topics(req):
        return TopicGenerateResponse(
            topics=[
                TopicItem(
                    title="模型生成的候选题",
                    reason="模型生成的理由",
                    audience_need="",
                    novelty="",
                    limitations="",
                )
            ]
        )

    def _contents(req):
        calls["writer"] = calls.get("writer", 0) + 1
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="稿件标题",
                    body="稿件正文",
                    hashtags=["#t"],
                    cta="",
                    image_suggestion="",
                    content_type="图文",
                )
            ]
        )

    return _topics, _contents


class TestTopicPriority:
    """选题优先级：用户确认的标题不得被模型候选覆盖。"""

    def test_confirmed_title_wins(self):
        topic, _ = scc.select_confirmed_topic(
            confirmed_title="用户确认的题", fallback_topic="模型候选"
        )
        assert topic == "用户确认的题"

    def test_fallback_only_when_no_confirmed(self):
        topic, _ = scc.select_confirmed_topic(fallback_topic="模型候选")
        assert topic == "模型候选"

    def test_no_source_yields_empty(self):
        topic, reason = scc.select_confirmed_topic()
        assert topic == ""
        assert reason == ""

    def test_angle_used_as_reason(self):
        topic, reason = scc.select_confirmed_topic(
            confirmed_title="确认题", confirmed_angle="确认角度"
        )
        assert topic == "确认题"
        assert reason == "确认角度"


class TestConstraintPassing:
    """constraints（硬约束）与 opportunity_summary（选题背景）必须分离。"""

    def test_constraint_merged_into_reason_when_absent_from_goal(self):
        inputs = scc.build_strategy_inputs(
            topic="T", reason="R", task_goal="G", content_angle="A",
            tone="真实分享", audience="大学生女性",
            writing_constraints="少写方法论清单",
        )
        assert "少写方法论清单" in inputs["reason"]

    def test_no_duplicate_when_already_in_task_goal(self):
        goal = "写一篇推荐稿\n\n【写稿要求】\n少写方法论清单"
        inputs = scc.build_strategy_inputs(
            topic="T", reason="R", task_goal=goal, content_angle="A",
            tone="真实分享", audience="大学生女性",
            writing_constraints="少写方法论清单",
        )
        assert inputs["reason"] == "R"

    def test_opportunity_summary_stays_separate(self):
        inputs = scc.build_strategy_inputs(
            topic="T", reason="R", task_goal="G", content_angle="A",
            tone="真实分享", audience="大学生女性",
            opportunity_summary="选题背景", writing_constraints="硬约束",
        )
        assert inputs["opportunity_summary"] == "选题背景"
        assert "硬约束" in inputs["reason"]

    def test_creator_experience_defaults_empty_and_allow_fictional_true(self):
        inputs = scc.build_strategy_inputs(
            topic="T", reason="R", task_goal="G", content_angle="A",
            tone="真实分享", audience="大学生女性",
        )
        assert inputs["creator_experience"] == ""
        assert inputs["allow_fictional_experience"] is True

    def test_creator_experience_and_auth_passthrough(self):
        inputs = scc.build_strategy_inputs(
            topic="T", reason="R", task_goal="G", content_angle="A",
            tone="真实分享", audience="大学生女性",
            creator_experience="去年我关掉工作室后去朋友店帮忙",
            allow_fictional_experience=False,
        )
        assert "关掉工作室" in inputs["creator_experience"]
        assert inputs["allow_fictional_experience"] is False


class TestFailureIsolation:
    """策略/Critic 失败必须留痕，且不影响 Writer 结果。"""

    def test_strategy_exception_marks_failed(self, monkeypatch):
        def _boom(**kw):
            raise RuntimeError("LLM_DOWN")

        monkeypatch.setattr(scc, "decide_expression_strategy", _boom)
        trace, status, block = scc.run_shared_strategy(
            topic="T", reason="R", task_goal="G", content_angle="A",
            tone="真实分享", audience="大学生女性",
        )
        assert status == scc.STRATEGY_FAILED
        assert "LLM_DOWN" in str(trace)
        assert block == ""

    def test_critic_exception_marks_failed(self, monkeypatch):
        def _boom(**kw):
            raise RuntimeError("CRITIC_DOWN")

        monkeypatch.setattr(scc, "critic_and_revise", _boom)
        result, status = scc.run_shared_critic(
            draft_title="T", draft_body="B", topic="X", reason="Y",
            audience="大学生女性", tone="真实分享",
        )
        assert status == scc.CRITIC_FAILED
        assert "CRITIC_DOWN" in str(result)

    def test_empty_draft_skips_critic(self):
        result, status = scc.run_shared_critic(
            draft_title="", draft_body="", topic="X", reason="Y",
            audience="大学生女性", tone="真实分享",
        )
        assert status == scc.CRITIC_SKIPPED
        assert result is None


class TestPipelineWiring:
    """端到端接线（Mock LLM）。"""

    def test_enabled_runs_strategy_and_critic(self, monkeypatch):
        calls: dict = {}
        monkeypatch.setattr(scc, "decide_expression_strategy", _mock_strategy_decider(calls))
        monkeypatch.setattr(scc, "critic_and_revise", _mock_critic(calls))
        topics, contents = _mock_writer(calls)
        monkeypatch.setattr(ag, "generate_topics", topics)
        monkeypatch.setattr(ag, "generate_contents", contents)

        req = AgentRunRequest(
            audience="大学生女性", tone="真实分享", topic_count=1, content_count_per_topic=1,
            material_source="items", items=[_note()],
            research_subject="主题", task_goal="目标", content_angle="角度",
            enable_creation_core=True,
        )
        resp = asyncio.run(ag.run_agent_pipeline(req))

        assert calls.get("strategy") == 1
        assert calls.get("critic") == 1
        assert resp.creation_core_status["strategy"] == "generated"
        assert resp.creation_core_status["critic"] == "completed"
        assert resp.strategy_trace is not None
        assert resp.critic_result is not None
        assert resp.results and resp.results[0].contents

    def test_disabled_keeps_legacy_behavior(self, monkeypatch):
        calls: dict = {}
        monkeypatch.setattr(scc, "decide_expression_strategy", _mock_strategy_decider(calls))
        monkeypatch.setattr(scc, "critic_and_revise", _mock_critic(calls))
        topics, contents = _mock_writer(calls)
        monkeypatch.setattr(ag, "generate_topics", topics)
        monkeypatch.setattr(ag, "generate_contents", contents)

        req = AgentRunRequest(
            audience="大学生女性", tone="真实分享", topic_count=1, content_count_per_topic=1,
            material_source="items", items=[_note()],
            research_subject="主题", task_goal="目标",
        )
        resp = asyncio.run(ag.run_agent_pipeline(req))

        assert calls.get("strategy", 0) == 0
        assert calls.get("critic", 0) == 0
        assert resp.strategy_trace is None
        assert resp.critic_result is None
        assert resp.creation_core_status["strategy"] == "skipped"
        assert resp.results and resp.results[0].contents

    def test_formal_path_forces_core_without_flag(self, monkeypatch):
        """正式路径（aligned_intent / 快照）即使未传 enable_creation_core 也必跑 Strategy+Critic。"""
        calls: dict = {}
        monkeypatch.setattr(scc, "decide_expression_strategy", _mock_strategy_decider(calls))
        monkeypatch.setattr(scc, "critic_and_revise", _mock_critic(calls))
        topics, contents = _mock_writer(calls)
        monkeypatch.setattr(ag, "generate_topics", topics)
        monkeypatch.setattr(ag, "generate_contents", contents)

        req = AgentRunRequest(
            audience="大学生女性", tone="真实分享", topic_count=1, content_count_per_topic=1,
            material_source="items", items=[_note()],
            research_subject="主题", task_goal="目标",
            enable_creation_core=False,
            aligned_intent_context="【Intent Pack】确认标题：试用期第三个月",
        )
        resp = asyncio.run(ag.run_agent_pipeline(req))

        assert calls.get("strategy") == 1
        assert calls.get("critic") == 1
        assert resp.creation_core_status["strategy"] == "generated"
        assert resp.creation_core_status["critic"] == "completed"

    def test_strategy_receives_style_reference_not_writer(self, monkeypatch):
        """Strategy 吃写法参考；Writer 的 audience_insights 不含写法参考头。"""
        from app.services.material_blocks import STYLE_REFERENCE_BLOCK_HEADER
        from app.services.writing_ammo import WritingAmmoPack

        captured: dict = {}

        def _decide(**kw):
            captured["strategy_insights"] = kw.get("audience_insights") or ""
            return _mock_strategy_decider({})(**kw)

        def _contents(req):
            captured["writer_insights"] = getattr(req, "audience_insights", "") or ""
            return _mock_writer({})[1](req)

        monkeypatch.setattr(scc, "decide_expression_strategy", _decide)
        monkeypatch.setattr(scc, "critic_and_revise", _mock_critic({}))
        monkeypatch.setattr(ag, "generate_topics", _mock_writer({})[0])
        monkeypatch.setattr(ag, "generate_contents", _contents)

        def _ammo(*_a, **_k):
            pack = WritingAmmoPack()
            pack.content_material_block = "【内容材料】\n样本正文"
            pack.audience_insight_block = "【受众洞察】\n评论信号"
            pack.style_reference_block = (
                STYLE_REFERENCE_BLOCK_HEADER + "\n先痛点后做法"
            )
            return pack

        monkeypatch.setattr(ag, "build_writing_ammo", _ammo)

        req = AgentRunRequest(
            audience="大学生女性", tone="真实分享", topic_count=1, content_count_per_topic=1,
            material_source="items", items=[_note()],
            research_subject="主题", task_goal="目标",
            enable_creation_core=True,
        )
        asyncio.run(ag.run_agent_pipeline(req))

        assert STYLE_REFERENCE_BLOCK_HEADER in captured.get("strategy_insights", "")
        assert STYLE_REFERENCE_BLOCK_HEADER not in captured.get("writer_insights", "")

    def test_auth_and_experience_reach_strategy(self, monkeypatch):
        captured: dict = {}

        def _decide(**kw):
            captured.update(kw)
            return _mock_strategy_decider({})(**kw)

        monkeypatch.setattr(scc, "decide_expression_strategy", _decide)
        monkeypatch.setattr(scc, "critic_and_revise", _mock_critic({}))
        topics, contents = _mock_writer({})
        monkeypatch.setattr(ag, "generate_topics", topics)
        monkeypatch.setattr(ag, "generate_contents", contents)

        exp = "去年我关掉工作室后去朋友店帮忙"
        req = AgentRunRequest(
            audience="大学生女性", tone="真实分享", topic_count=1, content_count_per_topic=1,
            material_source="items", items=[_note()],
            research_subject="主题", task_goal="目标",
            enable_creation_core=True,
            creator_experience=exp,
            allow_fictional_experience=False,
        )
        resp = asyncio.run(ag.run_agent_pipeline(req))

        assert captured.get("creator_experience") == exp
        assert captured.get("allow_fictional_experience") is False
        block = (resp.strategy_trace or {}).get("constraint_block") or ""
        assert "允许虚构第一人称亲历=否" in block
        assert "创作者真实经历=有" in block

    def test_strategy_failure_keeps_writer_result(self, monkeypatch):
        def _boom(**kw):
            raise RuntimeError("LLM_DOWN")

        monkeypatch.setattr(scc, "decide_expression_strategy", _boom)
        monkeypatch.setattr(scc, "critic_and_revise", _mock_critic({}))
        topics, contents = _mock_writer({})
        monkeypatch.setattr(ag, "generate_topics", topics)
        monkeypatch.setattr(ag, "generate_contents", contents)

        req = AgentRunRequest(
            audience="大学生女性", tone="真实分享", topic_count=1, content_count_per_topic=1,
            material_source="items", items=[_note()],
            research_subject="主题", task_goal="目标",
            enable_creation_core=True,
        )
        resp = asyncio.run(ag.run_agent_pipeline(req))

        assert resp.creation_core_status["strategy"] == "failed"
        assert resp.results and resp.results[0].contents
        assert resp.results[0].contents[0].body == "稿件正文"

    def test_critic_failure_keeps_writer_result(self, monkeypatch):
        def _boom(**kw):
            raise RuntimeError("CRITIC_DOWN")

        monkeypatch.setattr(scc, "decide_expression_strategy", _mock_strategy_decider({}))
        monkeypatch.setattr(scc, "critic_and_revise", _boom)
        topics, contents = _mock_writer({})
        monkeypatch.setattr(ag, "generate_topics", topics)
        monkeypatch.setattr(ag, "generate_contents", contents)

        req = AgentRunRequest(
            audience="大学生女性", tone="真实分享", topic_count=1, content_count_per_topic=1,
            material_source="items", items=[_note()],
            research_subject="主题", task_goal="目标",
            enable_creation_core=True,
        )
        resp = asyncio.run(ag.run_agent_pipeline(req))

        assert resp.creation_core_status["strategy"] == "generated"
        assert resp.creation_core_status["critic"] == "failed"
        assert resp.results and resp.results[0].contents


class TestResponseContract:
    """返回契约：可选字段向后兼容。"""

    def test_defaults_are_none(self):
        resp = AgentRunResponse(
            analysis_summary="s", top_keywords=[], top_tags=[], title_patterns=[],
            insight_points=[], results=[],
        )
        assert resp.strategy_trace is None
        assert resp.critic_result is None
        assert resp.creation_core_status is None

    def test_request_defaults_keep_legacy(self):
        req = AgentRunRequest()
        assert req.enable_creation_core is False
        assert req.writing_constraints == ""
        assert req.creator_experience == ""
        assert req.allow_fictional_experience is True

    def test_resolve_enable_creation_core_markers(self):
        from app.models.schemas import OpportunityCandidate

        plain = AgentRunRequest(research_subject="t", task_goal="g")
        assert ag.resolve_enable_creation_core(plain) is False

        flagged = AgentRunRequest(enable_creation_core=True)
        assert ag.resolve_enable_creation_core(flagged) is True

        aligned = AgentRunRequest(aligned_intent_context="已确认方向")
        assert ag.resolve_enable_creation_core(aligned) is True

        snap = AgentRunRequest(
            selected_opportunity_snapshot=OpportunityCandidate(
                title="确认题", audience_need="痛点"
            )
        )
        assert ag.resolve_enable_creation_core(snap) is True

    def test_legacy_fields_unchanged(self):
        resp = AgentRunResponse(
            analysis_summary="s", top_keywords=["k"], top_tags=["t"],
            title_patterns=["p"], insight_points=["i"], results=[],
        )
        assert resp.analysis_summary == "s"
        assert resp.top_keywords == ["k"]
        assert resp.results == []
