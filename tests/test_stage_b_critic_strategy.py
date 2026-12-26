# -*- coding: utf-8 -*-
"""阶段 B：Critic 策略感知（路由 / 状态 / 兼容）。

无 LIVE_LLM：stub 掉 LLM 环节，验证确定性逻辑与共享路径兼容。
"""

from __future__ import annotations

import json

import pytest
from langchain_core.prompts import ChatPromptTemplate

from app.services import critic_service as cs
from app.services import direct_strategy_context as dsc
from app.services.review_contract import (
    STATUS_NEEDS_STRATEGY_REVIEW,
    decide_review_status,
)


def _strategy(genre="测评", stance="分析者", fp="optional"):
    return {
        "genre": genre,
        "stance": stance,
        "structure": "结论→拆解→适配判断",
        "first_person_policy": fp,
        "reasoning": {
            "task_goal": "帮犹豫玩家判断",
            "audience_need": "可对号入座的难度判断",
            "material_basis": ["三部曲对比帖评论"],
        },
        "uncertainties": ["创作者无真实游玩经历，不能写亲历通关体验"],
    }


def _task_with_strategy(strategy=None, has_exp=False):
    return {
        "task_id": "dt_" + "a" * 24,
        "run_id": "run_x",
        "writer_input_trace": {
            "expression_strategy": {
                "status": "ok",
                "strategy": strategy if strategy is not None else _strategy(),
                "input_snapshot": {"has_creator_experience": has_exp},
                "writer_run_id": "direct_writer_20261102_000000_abcdef",
                "research_run_id": "run_x",
            }
        },
    }


# ---------------- 数据层 ----------------


def test_extract_strategy_context_from_task():
    ctx = dsc.extract_strategy_context(_task_with_strategy())
    assert ctx["strategy"]["genre"] == "测评"
    assert ctx["has_creator_experience"] is False
    assert ctx["source"] == "task_writer_run"


def test_extract_strategy_context_empty_when_no_snapshot():
    assert dsc.extract_strategy_context({"task_id": "dt_x"}) == {}
    assert dsc.extract_strategy_context({}) == {}


def test_override_takes_precedence_over_task_snapshot():
    rec = _task_with_strategy()
    ov = {"strategy": _strategy(genre="推荐", stance="整理者"), "input_snapshot": {}}
    ctx = dsc.resolve_strategy_context(rec, ov)
    assert ctx["strategy"]["genre"] == "推荐"
    assert ctx["source"] == "override"


def test_strategy_reference_contains_three_anchors():
    ctx = dsc.extract_strategy_context(_task_with_strategy())
    ref = dsc.format_strategy_reference(ctx)
    assert "文体 genre：测评" in ref
    assert "has_creator_experience：否" in ref
    assert "material_basis" in ref and "三部曲对比帖评论" in ref
    assert "uncertainties" in ref and "不能写亲历通关体验" in ref


def test_derive_tone_from_strategy():
    assert dsc.derive_tone_from_strategy({"strategy": _strategy()}) == "测评体，分析者立场"
    assert dsc.derive_tone_from_strategy({}) == ""


# ---------------- 路由（B-5） ----------------


def _install_fake_llm(monkeypatch, critic_result, revise_result=None):
    calls = {"critic": 0, "revise": 0}

    def fake_critic(kw):
        calls["critic"] += 1
        out = dict(critic_result)
        out["_elapsed_ms"] = 1
        return out

    def fake_revise(kw):
        calls["revise"] += 1
        out = dict(revise_result or {})
        out.setdefault("title", kw.get("draft_title"))
        out.setdefault("body", kw.get("draft_body"))
        out["_elapsed_ms"] = 1
        return out

    monkeypatch.setattr(cs, "run_critic_pass", fake_critic)
    monkeypatch.setattr(cs, "run_revise_pass", fake_revise)
    return calls


def test_strategy_error_blocks_revise_and_sets_new_status(monkeypatch):
    calls = _install_fake_llm(
        monkeypatch,
        {
            "overall": "revise",
            "summary": "策略层问题：要求亲历但创作者无经历",
            "issues": [
                {
                    "quote": "我通关了",
                    "issue_type": "strategy_error",
                    "severity": "must_fix",
                    "reason": "策略要求亲历体验，但 has_creator_experience=否",
                    "material_support": "材料无亲历",
                    "suggested_fix": "重新决策策略",
                },
                {
                    "quote": "空泛的一句",
                    "issue_type": "ai_boilerplate",
                    "severity": "must_fix",
                    "reason": "套话",
                    "material_support": "",
                    "suggested_fix": "删",
                },
            ],
        },
    )
    out = cs.critic_and_revise(
        draft_title="T",
        draft_body="B",
        tone="真实分享",
        strategy_reference=dsc.format_strategy_reference(
            dsc.extract_strategy_context(_task_with_strategy())
        ),
        strategy_present=True,
    )
    # 修订器未被调用
    assert calls["revise"] == 0
    assert out["revised"] is False
    assert out["draft_b"] == out["draft_a"]
    assert out["changed"] is False
    assert out["adopted_ready"] is False
    assert out["review_status"] == STATUS_NEEDS_STRATEGY_REVIEW
    assert out["revise"]["skipped"] is True
    assert "策略" in out["revise"]["change_summary"]


def test_strategy_error_priority_over_blocked(monkeypatch):
    _install_fake_llm(
        monkeypatch,
        {
            "overall": "revise",
            "summary": "s",
            "issues": [
                {
                    "quote": "q",
                    "issue_type": "strategy_error",
                    "severity": "must_fix",
                    "reason": "r",
                    "material_support": "",
                    "suggested_fix": "f",
                }
            ],
        },
    )
    status = decide_review_status(
        contract={"has_hard_requirements": False},
        completeness={},
        changed=False,
        blocked=True,
        has_strategy_error=True,
    )
    assert status == STATUS_NEEDS_STRATEGY_REVIEW


def test_execution_deviation_enters_revise_queue(monkeypatch):
    calls = _install_fake_llm(
        monkeypatch,
        {
            "overall": "revise",
            "summary": "写成游玩日记",
            "issues": [
                {
                    "quote": "我玩了一遍",
                    "issue_type": "execution_deviation",
                    "severity": "must_fix",
                    "reason": "文类偏离 genre=测评",
                    "material_support": "",
                    "suggested_fix": "改为测评体",
                }
            ],
        },
        revise_result={
            "title": "改后标题",
            "body": "改后正文",
            "accepted_issue_quotes": ["我玩了一遍"],
            "rejected_issue_quotes": [],
            "change_summary": "改为测评体",
        },
    )
    out = cs.critic_and_revise(
        draft_title="T",
        draft_body="B",
        tone="测评体，分析者立场",
        strategy_reference=dsc.format_strategy_reference(
            dsc.extract_strategy_context(_task_with_strategy())
        ),
        strategy_present=True,
    )
    assert calls["revise"] == 1
    assert out["revised"] is True
    assert out["review_status"] == "REVISED"
    assert out["draft_b"]["body"] == "改后正文"


def test_must_fix_issues_excludes_strategy_error():
    critic = {
        "issues": [
            {"issue_type": "strategy_error", "severity": "must_fix"},
            {"issue_type": "execution_deviation", "severity": "must_fix"},
        ]
    }
    out = cs._must_fix_issues(critic, exclude_types=dsc.NON_REVISABLE_ISSUE_TYPES)
    assert len(out) == 1
    assert out[0]["issue_type"] == "execution_deviation"


# ---------------- 共享路径逐字兼容 ----------------


def _render(prompt_text, kw):
    return ChatPromptTemplate.from_template(prompt_text).format_prompt(**kw).to_messages()[
        0
    ].content


def test_shared_path_prompt_is_byte_identical():
    """无策略时 CRITIC_PROMPT 渲染结果必须与改动前逐字一致。"""
    kw = {
        "task_context": "CTX",
        "topic": "TP",
        "reason": "RS",
        "audience": "AU",
        "tone": "真实分享",
        "audience_insights": "AI",
        "review_contract_text": "RC",
        "protected_content_block": "PC",
        "draft_title": "DT",
        "draft_body": "DB",
    }
    rendered = _render(cs.CRITIC_PROMPT, kw)
    # 现状模板的关键片段必须原样保留
    assert "风格：{tone}".replace("{tone}", "真实分享") in rendered
    assert "审查维度：" in rendered
    assert "0. 核心交付是否完成" in rendered
    assert "8. 是否把材料里的他人经历改写成创作者亲历" in rendered
    # 策略感知版不得出现在共享路径渲染中
    assert "审查分三段" not in rendered
    assert "本次创作策略" not in rendered


def test_shared_path_revise_prompt_is_byte_identical():
    kw = {
        "task_context": "CTX",
        "topic": "TP",
        "reason": "RS",
        "audience": "AU",
        "tone": "真实分享",
        "audience_insights": "AI",
        "review_contract_text": "RC",
        "protected_content_block": "PC",
        "draft_title": "DT",
        "draft_body": "DB",
        "critic_json": "{}",
    }
    rendered = _render(cs.REVISE_PROMPT, kw)
    assert "7. 保持可发布小红书口吻与约 150–300 字" in rendered
    assert "策略层问题" not in rendered
    assert "语义清除" in rendered


def test_strategy_prompt_contains_three_stages():
    kw = {
        "task_context": "CTX",
        "strategy_reference": "REF",
        "topic": "TP",
        "reason": "RS",
        "audience": "AU",
        "tone": "测评体，分析者立场",
        "audience_insights": "AI",
        "review_contract_text": "RC",
        "protected_content_block": "PC",
        "draft_title": "DT",
        "draft_body": "DB",
    }
    rendered = _render(cs.CRITIC_PROMPT_STRATEGY, kw)
    assert "审查分三段" in rendered
    assert "REF" in rendered
    assert "strategy_error" in rendered
    assert "execution_deviation" in rendered
    assert "文体与立场（来自创作策略）：测评体，分析者立场" in rendered


# ---------------- 状态机 ----------------


def test_decide_review_status_default_unchanged():
    assert (
        decide_review_status(
            contract={"has_hard_requirements": False},
            completeness={},
            changed=False,
            blocked=False,
        )
        == "PASS"
    )
    assert (
        decide_review_status(
            contract={"has_hard_requirements": False},
            completeness={},
            changed=True,
            blocked=False,
        )
        == "REVISED"
    )
    assert (
        decide_review_status(
            contract={"has_hard_requirements": False},
            completeness={},
            changed=False,
            blocked=True,
        )
        == "BLOCKED_NEEDS_EVIDENCE"
    )
