# -*- coding: utf-8 -*-
"""
共享创作核心（项目二对齐）· 编排层。

职责边界
--------
复用（不复制）：
  · ExpressionStrategy 决策核 —— app.services.direct_expression_strategy
  · Writer 核             —— app.services.content_service.generate_contents
  · Critic 核             —— app.services.critic_service.critic_and_revise

不复现（Direct 业务专属，明确排除）：
  · Direct Task / Store 依赖
  · 个人经历保护流程（collect_protected_sentences / experience_confirmation）
  · Direct 的策略快照溯源（resolve_strategy_context / derive_tone_from_strategy 的 Task 侧读法）

本模块只做"接线"：把共享核串成 strategy → writer → critic，并如实记录每个环节的执行状态。

执行状态（必须留痕，不静默降级）：
  strategy: generated | skipped | failed
  critic:   completed | skipped | failed

无状态说明
----------
decide_expression_strategy / critic_and_revise 内部会调用 LLM，
因此**不是纯函数**；它们是「无业务状态依赖的可复用服务能力」。
本模块据此对每个环节做 try/except 隔离，确保单环节失败不污染其它环节与 Writer 结果。
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.services.critic_service import critic_and_revise
from app.services.direct_expression_strategy import (
    build_strategy_input_snapshot,
    decide_expression_strategy,
    decision_to_trace_dict,
    format_strategy_constraint_block,
)

# 状态常量
STRATEGY_GENERATED = "generated"
STRATEGY_SKIPPED = "skipped"
STRATEGY_FAILED = "failed"
CRITIC_COMPLETED = "completed"
CRITIC_SKIPPED = "skipped"
CRITIC_FAILED = "failed"

STRATEGY_BLOCK_MARKER = "【Direct 表达策略"  # 复用既有块标题，便于与 Direct 产物对齐识别


def select_confirmed_topic(
    *,
    confirmed_title: str = "",
    confirmed_angle: str = "",
    fallback_topic: str = "",
) -> Tuple[str, str]:
    """选定策略的 topic / reason。

    优先级（用户校准）：
      1. selected_opportunity.title —— 用户已确认的选题（首选）
      2. confirmed_title            —— IntentPack 收敛标题
      3. fallback_topic             —— 模型重新生成的候选选题（仅合法回退时使用）

    绝不让模型重新生成的候选覆盖用户已确认的标题。
    """
    title = (confirmed_title or "").strip()
    reason = (confirmed_angle or "").strip()
    if title:
        return title, reason or title
    fb = (fallback_topic or "").strip()
    if fb:
        return fb, reason or fb
    return "", ""


def build_strategy_inputs(
    *,
    topic: str,
    reason: str,
    task_goal: str,
    content_angle: str,
    tone: str,
    audience: str,
    research_subject: str = "",
    audience_insights: str = "",
    opportunity_summary: str = "",
    writing_constraints: str = "",
    evidence_scope: str = "",
    creator_experience: str = "",
    allow_fictional_experience: bool = True,
    creation_goal: str = "",
    inferred_execution_goal: str = "",
) -> Dict[str, Any]:
    """装配 decide_expression_strategy 的输入。

    creator_experience / allow_fictional_experience：任务级授权与真实经历，
      与 Direct 共用同一套真值函数；缺省经历空、允许虚构 True。
    writing_constraints：用户确认的硬约束。
      前端已把约束块并入 task_goal（带【写稿要求】标头），此处**不重复注入**；
      仅当 task_goal 中未包含该约束时，才并入 reason（该核唯一接收"写作要求"的位置）。
    opportunity_summary 保持独立（选题背景），两者不合并成同一字段。
    evidence_scope：证据范围覆盖面描述（只描述事实，不判定充分性）；空串表示未提供。
    creation_goal：用户明确交付承诺；空则保持为空，**不得**用 content_angle 填充。
    inferred_execution_goal：Agent 推断执行目标；与 creation_goal / content_angle 分轨。
      **不得退回 task_goal**（旧总线含研究表述，会被当成正文要写的内容）。
    """
    constraint = (writing_constraints or "").strip()
    effective_reason = reason or ""
    if constraint and constraint not in (task_goal or ""):
        effective_reason = (
            f"{effective_reason}（用户确认的硬约束：{constraint}）"
            if effective_reason
            else f"用户确认的硬约束：{constraint}"
        )
    inferred = (inferred_execution_goal or "").strip()
    if not inferred and not (creation_goal or "").strip():
        # 共享路径：无用户承诺时，用确认角度作轻量推断（不写入 creation_goal）
        from app.services.writing_intent import infer_execution_goal

        inferred = infer_execution_goal(content_angle=content_angle)
    return {
        "topic": topic,
        "reason": effective_reason,
        "creation_goal": (creation_goal or "").strip(),
        "inferred_execution_goal": inferred,
        "task_goal": task_goal,
        "content_angle": content_angle,
        "tone": tone,
        "audience": audience,
        "research_subject": research_subject,
        "creator_experience": (creator_experience or "").strip(),
        "audience_insights": audience_insights,
        "opportunity_summary": opportunity_summary,
        "evidence_scope": evidence_scope,
        "allow_fictional_experience": bool(allow_fictional_experience),
    }


def run_shared_strategy(
    *,
    topic: str,
    reason: str,
    task_goal: str,
    content_angle: str,
    tone: str,
    audience: str,
    research_subject: str = "",
    audience_insights: str = "",
    opportunity_summary: str = "",
    writing_constraints: str = "",
    evidence_scope: str = "",
    creator_experience: str = "",
    allow_fictional_experience: bool = True,
    creation_goal: str = "",
    inferred_execution_goal: str = "",
) -> Tuple[Optional[Dict[str, Any]], str, str]:
    """执行共享 ExpressionStrategy。

    返回 (trace_dict, status, strategy_block)
      status ∈ {generated, skipped, failed}
      trace_dict 在 skipped/failed 时仍返回（记录原因），供运行记录留痕。
    """
    if not topic.strip():
        return (
            {"status": STRATEGY_SKIPPED, "reason": "no_confirmed_topic", "strategy": {}},
            STRATEGY_SKIPPED,
            "",
        )

    inputs = build_strategy_inputs(
        topic=topic,
        reason=reason,
        task_goal=task_goal,
        content_angle=content_angle,
        tone=tone,
        audience=audience,
        research_subject=research_subject,
        audience_insights=audience_insights,
        opportunity_summary=opportunity_summary,
        writing_constraints=writing_constraints,
        evidence_scope=evidence_scope,
        creator_experience=creator_experience,
        allow_fictional_experience=allow_fictional_experience,
        creation_goal=creation_goal,
        inferred_execution_goal=inferred_execution_goal,
    )
    try:
        decision = decide_expression_strategy(**inputs)
    except Exception as e:
        return (
            {
                "status": STRATEGY_FAILED,
                "reason": f"{type(e).__name__}: {e}",
                "strategy": {},
                "input_snapshot": inputs,
            },
            STRATEGY_FAILED,
            "",
        )

    snap = build_strategy_input_snapshot(**inputs)
    trace = decision_to_trace_dict(decision, input_snapshot=snap)
    # decision_to_trace_dict 记录的是内核状态（ok / degraded）。
    # 本层的 status 是**执行状态**（generated / failed），两者语义不同，分别保留。
    trace["decision_status"] = str(decision.status or "")
    trace["status"] = STRATEGY_GENERATED if decision.status == "ok" else STRATEGY_FAILED
    # 使用带授权真值的约束块（与 Direct / decision_to_trace_dict 一致）
    block = str(trace.get("constraint_block") or "").strip()
    if not block:
        block = format_strategy_constraint_block(
            decision.strategy,
            has_creator_experience=bool(snap.get("has_creator_experience")),
            allow_fictional_experience=bool(snap.get("allow_fictional_experience")),
        )
        trace["constraint_block"] = block
    trace["strategy_block_sha256"] = _sha256_text(block)
    trace["strategy_block_in_task_context"] = False  # 由调用方在合并后回填
    return trace, trace["status"], block


def run_shared_critic(
    *,
    draft_title: str,
    draft_body: str,
    topic: str,
    reason: str,
    audience: str,
    tone: str,
    task_context: str = "",
    audience_insights: str = "",
    account_id: Optional[str] = None,
    research_subject: str = "",
    task_goal: str = "",
    content_angle: str = "",
    writing_constraints: str = "",
    aligned_intent_context: str = "",
    strategy_reference: str = "",
    strategy_present: bool = False,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """执行共享 Critic 核。

    返回 (result_dict, status)
      status ∈ {completed, skipped, failed}

    说明：项目二无个人经历 → protected_sentences 传空列表。
    Critic **不作为写稿阻断器**：失败只影响 critic_result，不影响 Writer 结果。
    """
    if not (draft_title or "").strip() and not (draft_body or "").strip():
        return None, CRITIC_SKIPPED
    try:
        raw = critic_and_revise(
            draft_title=draft_title,
            draft_body=draft_body,
            topic=topic,
            reason=reason,
            audience=audience,
            tone=tone,
            task_context=task_context,
            audience_insights=audience_insights,
            account_id=account_id,
            research_subject=research_subject,
            task_goal=task_goal,
            content_angle=content_angle,
            writing_constraints=writing_constraints,
            aligned_intent_context=aligned_intent_context,
            protected_sentences=[],  # 项目二无个人经历保护
            strategy_reference=strategy_reference,
            strategy_present=strategy_present,
        )
    except Exception as e:
        return (
            {"status": CRITIC_FAILED, "error": f"{type(e).__name__}: {e}"},
            CRITIC_FAILED,
        )
    out = dict(raw or {})
    out["status"] = CRITIC_COMPLETED
    # 回显策略参照使用情况（运行记录必须能看出 Critic 是否对照策略审稿）
    out["strategy_present"] = bool(strategy_present and str(strategy_reference or "").strip())
    out["strategy_reference_chars"] = len(strategy_reference or "")
    return out, CRITIC_COMPLETED


def _sha256_text(text: str) -> str:
    import hashlib

    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


__all__ = [
    "CRITIC_COMPLETED",
    "CRITIC_FAILED",
    "CRITIC_SKIPPED",
    "STRATEGY_BLOCK_MARKER",
    "STRATEGY_FAILED",
    "STRATEGY_GENERATED",
    "STRATEGY_SKIPPED",
    "build_strategy_inputs",
    "run_shared_critic",
    "run_shared_strategy",
    "select_confirmed_topic",
]
