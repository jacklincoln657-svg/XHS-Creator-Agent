"""Direct 创作策略参照：取数 / 渲染 / 文体派生。

只做纯函数，不调用 LLM，不做任何判断。
策略来源有二：
  ① Task 记录中的 writer_run 策略快照（常规 Direct 路径）
  ② 显式注入的评审参照 strategy_override（用新策略复审旧稿、验证用样本）
两者返回同一 schema，下游渲染与判定锚点复用同一套代码。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

STRATEGY_ERROR_TYPE = "strategy_error"
EXECUTION_DEVIATION_TYPE = "execution_deviation"

# 策略层的新 issue_type 不进入修订队列（确定性过滤，不依赖 Prompt 约定）
NON_REVISABLE_ISSUE_TYPES = (STRATEGY_ERROR_TYPE,)


def _valid_strategy(s: Any) -> bool:
    return isinstance(s, dict) and bool(str(s.get("genre") or "").strip())


def extract_strategy_context(rec: Dict[str, Any]) -> Dict[str, Any]:
    """从 Task 记录取本次写稿的 ExpressionStrategy 参照；无有效策略返回 {}。"""
    if not isinstance(rec, dict):
        return {}
    trace = ((rec.get("writer_input_trace") or {}).get("expression_strategy")) or {}
    if not isinstance(trace, dict):
        return {}
    strategy = trace.get("strategy")
    if not _valid_strategy(strategy):
        return {}
    snap = trace.get("input_snapshot") if isinstance(trace.get("input_snapshot"), dict) else {}
    allow_raw = snap.get("allow_fictional_experience")
    allow_f = True if allow_raw is None else bool(allow_raw)
    return {
        "strategy": strategy,
        "input_snapshot": snap,
        "has_creator_experience": bool(snap.get("has_creator_experience")),
        "allow_fictional_experience": allow_f,
        "status": str(trace.get("status") or ""),
        "writer_run_id": str(trace.get("writer_run_id") or ""),
        "research_run_id": str(trace.get("research_run_id") or ""),
        "task_id": str(trace.get("task_id") or rec.get("task_id") or ""),
        "source": "task_writer_run",
    }


def build_strategy_context_from_override(
    override: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """由显式注入的评审参照构建 ctx（结构与 extract_strategy_context 一致）。"""
    if not isinstance(override, dict):
        return {}
    strategy = override.get("strategy") if isinstance(override.get("strategy"), dict) else override
    if not _valid_strategy(strategy):
        return {}
    snap = override.get("input_snapshot") if isinstance(override.get("input_snapshot"), dict) else {}
    allow_raw = override.get(
        "allow_fictional_experience", snap.get("allow_fictional_experience")
    )
    allow_f = True if allow_raw is None else bool(allow_raw)
    return {
        "strategy": strategy,
        "input_snapshot": snap,
        "has_creator_experience": bool(
            override.get("has_creator_experience", snap.get("has_creator_experience"))
        ),
        "allow_fictional_experience": allow_f,
        "status": str(override.get("status") or "ok"),
        "writer_run_id": str(override.get("writer_run_id") or ""),
        "research_run_id": str(override.get("research_run_id") or ""),
        "task_id": str(override.get("task_id") or ""),
        "source": "override",
    }


def resolve_strategy_context(
    rec: Dict[str, Any],
    strategy_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """优先级：显式 override > Task 记录内的 writer_run 快照。"""
    if strategy_override:
        return build_strategy_context_from_override(strategy_override)
    return extract_strategy_context(rec)


def _lines(items: Any) -> List[str]:
    if isinstance(items, str):
        items = [items]
    if not isinstance(items, list):
        return []
    return [str(x).strip() for x in items if str(x or "").strip()]


def format_strategy_reference(ctx: Dict[str, Any]) -> str:
    """渲染给 Critic 的策略参照块（含三锚点：经历有无 / 材料依据 / 不确定性）。"""
    if not ctx:
        return ""
    s = ctx.get("strategy") or {}
    reasoning = s.get("reasoning") if isinstance(s.get("reasoning"), dict) else {}
    basis = _lines(reasoning.get("material_basis"))
    unc = _lines(s.get("uncertainties"))
    has_exp = bool(ctx.get("has_creator_experience"))
    allow_raw = ctx.get("allow_fictional_experience")
    allow_f = True if allow_raw is None else bool(allow_raw)
    out = [
        "【本次创作策略（Writer 撰写本稿时遵循的参照）】",
        f"- 文体 genre：{s.get('genre') or ''}",
        f"- 叙述立场 stance：{s.get('stance') or ''}",
        f"- 内容结构 structure：{s.get('structure') or ''}",
        f"- 第一人称策略 first_person_policy：{s.get('first_person_policy') or ''}",
        f"- 创作者是否有真实经历 has_creator_experience：{'是' if has_exp else '否'}",
        f"- 是否允许虚构第一人称亲历 allow_fictional_experience：{'是' if allow_f else '否'}",
        f"- 策略依据的材料 material_basis：{'；'.join(basis) if basis else '（未列出）'}",
        f"- 策略自陈的不确定与限制 uncertainties：{'；'.join(unc) if unc else '（未列出）'}",
        f"- 策略任务目标 task_goal：{reasoning.get('task_goal') or ''}",
        f"- 策略受众需求 audience_need：{reasoning.get('audience_need') or ''}",
        "- 注意：策略是创作方向；允许虚构≠伪造第三方来源；内容材料「亲历」≠创作者经历。",
        "- false_first_person 只打个人事件/履历/身份串位，不因正文有「我认为/我更推荐」误杀。",
    ]
    return "\n".join(out)


def derive_tone_from_strategy(ctx: Dict[str, Any]) -> str:
    """由 genre + stance 派生文体/立场描述；无有效策略返回 ''（调用方回落到原兼容值）。"""
    if not ctx:
        return ""
    s = ctx.get("strategy") or {}
    genre = str(s.get("genre") or "").strip()
    stance = str(s.get("stance") or "").strip()
    if not genre and not stance:
        return ""
    if genre and stance:
        return f"{genre}体，{stance}立场"
    return genre or stance
