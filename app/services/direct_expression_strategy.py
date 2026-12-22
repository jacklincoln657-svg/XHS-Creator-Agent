# -*- coding: utf-8 -*-
"""
Direct 成文前表达策略决策（阶段二）。

- 仅 Direct 路径调用；一次短 LLM 决策；不创建 Agent。
- 复用 content_service.build_llm（现有模型配置）。
- JSON 校验失败有限重试；超限保守降级并标记。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate

from app.core.config import settings
from app.models.expression_strategy import (
    ExpressionStrategy,
    ExpressionStrategyDecisionResult,
    StrategyReasoning,
)
from app.services.content_service import build_llm
from app.services.creator_experience_utils import (
    coerce_allow_fictional_experience,
    is_provided_creator_experience,
)

STRATEGY_PROMPT_PATH = "app/prompts/direct_expression_strategy_prompt.txt"
MAX_ATTEMPTS = 2
GENERIC_STRUCTURES = {"逻辑清晰", "结构完整", "条理清楚", "清晰", "完整"}


class ExpressionStrategyError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _load_prompt() -> str:
    path = Path(STRATEGY_PROMPT_PATH)
    if not path.is_file():
        raise ExpressionStrategyError("prompt_missing", f"缺少策略 Prompt：{STRATEGY_PROMPT_PATH}")
    return path.read_text(encoding="utf-8")


def _clip(text: str, n: int) -> str:
    s = (text or "").strip()
    if len(s) <= n:
        return s
    return s[: max(0, n - 1)].rstrip() + "…"


def validate_expression_strategy(
    strategy: ExpressionStrategy,
    *,
    has_creator_experience: bool,
    allow_fictional_experience: bool = True,
) -> List[str]:
    """返回错误列表；空列表表示通过。

    亲历者 / fp=required 仅当 has_creator_experience OR allow_fictional_experience。
    二者禁止互相推导。
    """
    errors: List[str] = []
    axis = (strategy.core_axis_reasoning or "").strip()
    if not axis:
        errors.append("core_axis_reasoning_empty")
    elif len(axis) < 8:
        errors.append("core_axis_reasoning_too_short")

    structure = (strategy.structure or "").strip()
    if not structure:
        errors.append("structure_empty")
    elif structure in GENERIC_STRUCTURES or len(structure) < 4:
        errors.append("structure_too_generic")

    can_experiential = bool(has_creator_experience) or bool(
        allow_fictional_experience
    )
    if strategy.stance == "亲历者" and not can_experiential:
        errors.append("stance_experiential_without_creator_experience")
    if strategy.first_person_policy == "required" and not can_experiential:
        errors.append("first_person_required_without_creator_experience")

    basis = list(strategy.reasoning.material_basis or [])
    if not any(str(x).strip() for x in basis):
        # 允许空依据，但必须进入 uncertainties
        if not any(str(u).strip() for u in (strategy.uncertainties or [])):
            errors.append("missing_material_basis_without_uncertainty")

    return errors


def conservative_fallback_strategy(
    *,
    task_goal: str = "",
    audience_need: str = "",
    reason: str = "strategy_decision_failed",
) -> ExpressionStrategy:
    return ExpressionStrategy(
        genre="观点",
        stance="观察者",
        core_axis_reasoning=(
            "降级策略：以观察者立场说明可核对现象与要点，"
            "不另立导购或机制第二主轴。"
        ),
        structure="现象说明与可核对要点，避免无依据亲历叙事",
        first_person_policy="optional",
        reasoning=StrategyReasoning(
            task_goal=_clip(task_goal, 200) or "（未提供）",
            material_basis=[],
            audience_need=_clip(audience_need, 200) or "（未提供）",
        ),
        uncertainties=[
            f"策略决策降级：{reason}",
            "材料依据未在本轮可靠确认，禁止编造亲历与具体履历",
        ],
    )


def format_strategy_constraint_block(
    strategy: ExpressionStrategy,
    *,
    has_creator_experience: Optional[bool] = None,
    allow_fictional_experience: Optional[bool] = None,
) -> str:
    """注入 Writer task_context 的硬约束块（回退至 233559 / Step2 前口径）。"""
    from app.services.internal_leak_guard import (
        sanitize_strategy_structure,
        sanitize_strategy_uncertainty,
    )

    basis = strategy.reasoning.material_basis or []
    basis_txt = "；".join(
        str(b).strip() for b in basis if str(b).strip()
    ) or "（无明确材料条目，须保守）"
    unc = [
        sanitize_strategy_uncertainty(str(u))
        for u in (strategy.uncertainties or [])
        if str(u).strip()
    ]
    unc_txt = "；".join(u for u in unc if u.strip()) or "（无）"
    structure_txt = sanitize_strategy_structure(strategy.structure or "")
    # 约束块只给 Writer 短承诺句，不灌完整思维链。
    axis_txt = _clip((strategy.core_axis_reasoning or "").strip(), 160) or "（见结构）"
    fp = strategy.first_person_policy
    if fp == "required":
        fp_rule = "需要自然的第一人称（须有创作者真实经历或已确认依据支撑）。"
    elif fp == "avoid":
        fp_rule = "不要采用第一人称亲历叙述；可用非亲历的判断表述，禁止虚构『我亲自…』。"
    else:
        fp_rule = "可用『我认为/我更在意』等观点表达；禁止无依据亲历细节、行程与履历。"

    auth_lines: List[str] = []
    if has_creator_experience is not None or allow_fictional_experience is not None:
        has_exp = bool(has_creator_experience) if has_creator_experience is not None else False
        allow_f = (
            bool(allow_fictional_experience)
            if allow_fictional_experience is not None
            else True
        )
        auth_lines.append(
            f"- 任务授权：创作者真实经历={'有' if has_exp else '无'}；"
            f"允许虚构第一人称亲历={'是' if allow_f else '否'}。"
            "允许虚构≠伪造第三方来源身份或可核验事件。"
        )
        auth_lines.append(
            "- 材料身份：内容材料中的「亲历/观点」属第三方；可借鉴做法与感受，"
            "不得继承为创作者『我试了/我做成了』；关虚构时改观察者/读者视角，"
            "仍须保留材料有价值的具体做法，禁止整段削成空泛客观说明。"
        )

    return (
        "【Direct 表达策略（成文必须遵守）】\n"
        f"- 文体 genre：{strategy.genre}\n"
        f"- 叙述立场 stance：{strategy.stance}\n"
        f"- 核心承诺（整篇须服务这一条）：{axis_txt}\n"
        f"- 内容结构 structure：{structure_txt}\n"
        f"- 第一人称策略 first_person_policy：{fp}。{fp_rule}\n"
        + (("\n".join(auth_lines) + "\n") if auth_lines else "")
        + f"- 任务目标对齐：{strategy.reasoning.task_goal or '（见上方创作任务）'}\n"
        f"- 受众需求对齐：{strategy.reasoning.audience_need or '（见选题/机会）'}\n"
        f"- 材料依据：{basis_txt}\n"
        f"- 不确定与限制（**内部执行纪律，成文必须遵守，但不要写进正文**）：{unc_txt}\n"
        "- 内部控制≠读者正文：上述不确定/限制用于指导取舍与表述强度；"
        "**禁止**为证明自己遵守约束而向读者汇报核验状态、待确认操作或研究过程"
        "（如「没有一手核验」「先标待确认」「本文不替官方下结论」）；"
        "无充分依据且非文章核心的信息直接省略；有充分依据的事实正常写；"
        "仅当材料能支撑、且争议本身对读者有价值时，才写成自然的读者向讨论。\n"
        "- 结论范围约束：结论的覆盖面不得超过材料依据的实际覆盖面；"
        "不得把个别来源的判断扩展为整个题材/品类/生态的结论；"
        "若确需跨作品归纳，必须有多篇独立来源支撑。\n"
        "- 事实边界：不得超出材料与已确认创作者经历；不得为凑体裁编造亲测。"
    )


def build_strategy_input_snapshot(
    *,
    topic: str,
    reason: str,
    task_goal: str,
    content_angle: str,
    tone: str,
    audience: str,
    research_subject: str,
    creator_experience: str,
    audience_insights: str,
    opportunity_summary: str,
    evidence_scope: str = "",
    allow_fictional_experience: bool = True,
    creation_goal: str = "",
    inferred_execution_goal: str = "",
) -> Dict[str, Any]:
    """组装 Strategy 的输入快照。

    P2-A 三类语义分轨：
    - creation_goal = 用户明确提出的交付承诺（可空）
    - inferred_execution_goal = Agent 推断的执行目标（可空；不得冒充用户承诺）
    - content_angle = 确认的内容切入方向
    - task_goal = 旧兼容总线，可能同时含创作与研究表述，只作背景

    历史缺陷：task_goal 曾被渲染成「创作目标：」；空 creation_goal 时又用 angle
    静默顶替。二者均已禁止。
    """
    has_exp = is_provided_creator_experience(creator_experience)
    allow_f = coerce_allow_fictional_experience(
        allow_fictional_experience, default=True
    )
    return {
        "topic": topic,
        "reason": reason,
        "creation_goal": (creation_goal or "").strip(),
        "inferred_execution_goal": (inferred_execution_goal or "").strip(),
        "task_goal": task_goal,
        "content_angle": content_angle,
        "tone": tone,
        "audience": audience,
        "research_subject": research_subject,
        "has_creator_experience": has_exp,
        "allow_fictional_experience": allow_f,
        "creator_experience_excerpt": _clip(creator_experience, 500) if has_exp else "（无）",
        "opportunity_summary": _clip(opportunity_summary, 800) or "（无）",
        "evidence_scope": _clip(evidence_scope, 2000) or "（未提供证据范围统计）",
        # 内容+写法参考+受众合计可超旧 3500；抬到 4800，写法参考另有 800 硬预算。
        "audience_insights": _clip(audience_insights, 4800)
        or "（无写作素材包）",
    }


def _strip_code_fence(text: str) -> str:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def decide_expression_strategy(
    *,
    topic: str,
    reason: str,
    task_goal: str,
    content_angle: str,
    tone: str,
    audience: str,
    research_subject: str = "",
    creator_experience: str = "",
    audience_insights: str = "",
    opportunity_summary: str = "",
    evidence_scope: str = "",
    allow_fictional_experience: bool = True,
    creation_goal: str = "",
    inferred_execution_goal: str = "",
    max_attempts: int = MAX_ATTEMPTS,
) -> ExpressionStrategyDecisionResult:
    """同步 LLM 决策 + 校验；失败则降级。

    creation_goal = 用户明确交付承诺（可空）；inferred_execution_goal = Agent 推断执行目标；
    content_angle = 确认切入；task_goal 仅作背景。三者不得合并。
    """
    has_exp = is_provided_creator_experience(creator_experience)
    allow_f = coerce_allow_fictional_experience(
        allow_fictional_experience, default=True
    )
    parser = PydanticOutputParser(pydantic_object=ExpressionStrategy)
    prompt = ChatPromptTemplate.from_template(_load_prompt())
    llm = build_llm()
    chain = prompt | llm

    snap = build_strategy_input_snapshot(
        topic=topic,
        reason=reason,
        task_goal=task_goal,
        content_angle=content_angle,
        tone=tone,
        audience=audience,
        research_subject=research_subject,
        creator_experience=creator_experience,
        audience_insights=audience_insights,
        opportunity_summary=opportunity_summary,
        evidence_scope=evidence_scope,
        allow_fictional_experience=allow_f,
        creation_goal=creation_goal,
        inferred_execution_goal=inferred_execution_goal,
    )
    invoke_vars = {
        **snap,
        "has_creator_experience": "是" if has_exp else "否",
        "allow_fictional_experience": "是" if allow_f else "否",
        "format_instructions": parser.get_format_instructions(),
    }

    errors_all: List[str] = []
    raw_last = ""
    started = time.perf_counter()
    attempts = 0

    for attempt in range(1, max(1, max_attempts) + 1):
        attempts = attempt
        try:
            msg = chain.invoke(invoke_vars)
            raw_last = getattr(msg, "content", None) or str(msg)
            raw_last = _strip_code_fence(raw_last)
            parsed = parser.parse(raw_last)
            if not isinstance(parsed, ExpressionStrategy):
                parsed = ExpressionStrategy.model_validate(parsed)
            verr = validate_expression_strategy(
                parsed,
                has_creator_experience=has_exp,
                allow_fictional_experience=allow_f,
            )
            if verr:
                errors_all.append(f"attempt{attempt}:validation:{','.join(verr)}")
                continue
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            return ExpressionStrategyDecisionResult(
                strategy=parsed,
                status="ok",
                errors=[],
                raw_response=raw_last,
                attempts=attempts,
                model=str(settings.openai_model or ""),
                elapsed_ms=elapsed_ms,
            )
        except Exception as e:
            errors_all.append(f"attempt{attempt}:{type(e).__name__}:{e}")
            continue

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    degraded = conservative_fallback_strategy(
        task_goal=(creation_goal or inferred_execution_goal or task_goal),
        audience_need=opportunity_summary or reason,
        reason="; ".join(errors_all[-3:]) or "unknown",
    )
    return ExpressionStrategyDecisionResult(
        strategy=degraded,
        status="degraded",
        errors=errors_all,
        raw_response=raw_last,
        attempts=attempts,
        model=str(settings.openai_model or ""),
        elapsed_ms=elapsed_ms,
        degraded_reason="; ".join(errors_all[-3:]) or "validation_or_parse_failed",
    )


def decision_to_trace_dict(
    result: ExpressionStrategyDecisionResult,
    *,
    input_snapshot: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "status": result.status,
        "attempts": result.attempts,
        "model": result.model,
        "elapsed_ms": result.elapsed_ms,
        "errors": list(result.errors or []),
        "degraded_reason": result.degraded_reason,
        "raw_response": (result.raw_response or "")[:4000],
        "strategy": result.strategy.model_dump(mode="json"),
        "constraint_block": format_strategy_constraint_block(
            result.strategy,
            has_creator_experience=(
                bool((input_snapshot or {}).get("has_creator_experience"))
                if input_snapshot is not None
                else None
            ),
            allow_fictional_experience=(
                coerce_allow_fictional_experience(
                    (input_snapshot or {}).get("allow_fictional_experience"),
                    default=True,
                )
                if input_snapshot is not None
                else None
            ),
        ),
        "input_snapshot": input_snapshot or {},
    }
