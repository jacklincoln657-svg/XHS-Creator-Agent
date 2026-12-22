# -*- coding: utf-8 -*-
"""研究必要性判断：轻量、无工具的一次 LLM 结构化调用。

不是联网 Agent，不跑 ReAct。职责：
  · decision: REQUIRED / USEFUL / SKIP（外研能否为创作提供价值）
  · content_directions: 内容研究方向（阶段 2 可执行；assessment 产出 pending）
  · research_targets: 事实核验目标（供 normalize_targets_to_claims → 现有 ReAct）

生产接线见 writing_ammo._attach_external_reference（选题对齐共用入口）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.models.external_facts import (
    DECISION_REQUIRED,
    DECISION_SKIP,
    DECISION_USEFUL,
    DECISION_VALUES,
    EXECUTION_STATUS_PENDING,
    FACT_STATUS_SUPPORTED,
    ContentResearchDirection,
    ExternalFactBlock,
    ExternalFactItem,
    ResearchNeedAssessmentResult,
    ResearchTarget,
)

PROMPT_PATH = "app/prompts/research_need_assessment_prompt.txt"
MAX_TARGETS = 3
MAX_DIRECTIONS = 3


def load_assessment_prompt() -> str:
    path = Path(PROMPT_PATH)
    if not path.is_file():
        raise RuntimeError(f"缺少研究必要性判断 Prompt：{PROMPT_PATH}")
    return path.read_text(encoding="utf-8")


def render_assessment_prompt(
    template: str,
    *,
    topic: str = "(无)",
    angle: str = "(无)",
    confirmed_direction: str = "(无)",
    task_goal: str = "(无)",
    creation_goal: str = "(无)",
    research_request: str = "(无)",
    writing_constraints: str = "(无)",
    material_summary: str = "(无)",
    material_claims: str = "(无)",
    comment_leads: str = "(无)",
    existing_facts: str = "(无)",
    open_gaps: str = "(无)",
    trigger_hint: str = "(无命中)",
) -> str:
    """渲染 Assessment Prompt。

    Prompt 中 JSON 示例的字面量花括号须写成 ``{{`` / ``}}``；
    业务占位符保持单层 ``{topic}`` 等形式。
    """
    return template.format(
        topic=topic,
        angle=angle,
        confirmed_direction=confirmed_direction,
        task_goal=task_goal,
        creation_goal=creation_goal,
        research_request=research_request,
        writing_constraints=writing_constraints,
        material_summary=material_summary,
        material_claims=material_claims,
        comment_leads=comment_leads,
        existing_facts=existing_facts,
        open_gaps=open_gaps,
        trigger_hint=trigger_hint,
    )


def _clip(text: str, n: int) -> str:
    t = (text or "").strip()
    if len(t) <= n:
        return t
    return t[: max(0, n - 1)] + "…"


def _as_bullet_list(items: Sequence[str], *, empty: str = "(无)", limit: int = 12) -> str:
    lines = [f"- {_clip(str(x), 240)}" for x in list(items or [])[:limit] if str(x).strip()]
    return "\n".join(lines) if lines else empty


def summarize_existing_facts(
    block: Optional[ExternalFactBlock],
    *,
    limit: int = 12,
) -> Tuple[str, List[str], List[str]]:
    """把已有 FactBlock 压成 Assessment 可读摘要。

    返回：(existing_facts 文本, resolved_hints, open_gaps)
    - supported 仅作为「可能已解决」提示；是否仍适用由 LLM 结合当前主题判断，
      Python 不永久锁定为已解决。
    - partial/conflicting/unverified/contradicted → open_gaps
    """
    if block is None or not getattr(block, "items", None):
        return "(无)", [], []

    lines: List[str] = []
    resolved: List[str] = []
    open_gaps: List[str] = []
    for item in list(block.items)[:limit]:
        if not isinstance(item, ExternalFactItem):
            continue
        claim = (item.claim or "").strip()
        status = (item.status or "").strip() or "unknown"
        scope = (item.scope or "").strip()
        line = f"- [{status}] {claim}"
        if scope:
            line += f"（范围：{_clip(scope, 80)}）"
        lines.append(line)
        if status == FACT_STATUS_SUPPORTED and claim:
            resolved.append(claim)
        elif claim:
            open_gaps.append(f"{claim}（当前状态 {status}，未完全解决）")
    return ("\n".join(lines) if lines else "(无)"), resolved, open_gaps


def normalize_targets_to_claims(
    targets: Sequence[Any],
    *,
    max_claims: int = MAX_TARGETS,
) -> List[Dict[str, str]]:
    """把 Assessment **核验** targets 确定性转成 ReAct 使用的 claim 字典。

    只接受 ResearchTarget / claim 字典；**绝不**把 content_directions 转成 claim。
    """
    out: List[Dict[str, str]] = []
    seen: set = set()
    for raw in list(targets or []):
        if len(out) >= max_claims:
            break
        if isinstance(raw, ContentResearchDirection):
            # 显式拒绝：内容方向不得进入核验执行器
            continue
        if isinstance(raw, ResearchTarget):
            claim = (raw.claim or "").strip()
            priority = (raw.priority or "medium").strip() or "medium"
            purpose = (raw.purpose or "").strip()
        elif isinstance(raw, dict):
            # 有 direction 无 claim → 当作内容方向误入，跳过
            if str(raw.get("direction") or "").strip() and not str(
                raw.get("claim") or raw.get("text") or ""
            ).strip():
                continue
            claim = str(raw.get("claim") or raw.get("text") or "").strip()
            priority = str(raw.get("priority") or "medium").strip() or "medium"
            purpose = str(raw.get("purpose") or "").strip()
        else:
            claim = str(raw or "").strip()
            priority, purpose = "medium", ""
        if not claim:
            continue
        key = claim.casefold()
        if key in seen:
            continue
        seen.add(key)
        if priority not in ("high", "medium"):
            priority = "medium"
        i = len(out) + 1
        out.append(
            {
                "claim_id": f"c{i}",
                "claim": claim,
                "priority": priority,
                "purpose": purpose,
            }
        )
    return out


def _extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    raw = (text or "").strip()
    if not raw:
        return None
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        raw = fence.group(1)
    else:
        start = raw.find("{")
        end = raw.rfind("}")
        if start >= 0 and end > start:
            raw = raw[start : end + 1]
    try:
        data = json.loads(raw)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _parse_content_directions(raw: Any) -> List[ContentResearchDirection]:
    """解析 content_directions；缺字段/非列表 → []（旧 JSON 兼容）。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        return []
    out: List[ContentResearchDirection] = []
    for item in raw[:MAX_DIRECTIONS]:
        if isinstance(item, str):
            direction = item.strip()
            if not direction:
                continue
            out.append(
                ContentResearchDirection(
                    direction=direction,
                    execution_status=EXECUTION_STATUS_PENDING,
                )
            )
            continue
        if not isinstance(item, dict):
            continue
        direction = str(item.get("direction") or item.get("text") or "").strip()
        if not direction:
            continue
        priority = str(item.get("priority") or "medium").strip() or "medium"
        if priority not in ("high", "medium"):
            priority = "medium"
        out.append(
            ContentResearchDirection(
                direction=direction,
                purpose=str(item.get("purpose") or "").strip(),
                expected_value=str(item.get("expected_value") or "").strip(),
                priority=priority,
                # 忽略模型自报的 execution_status；接线后固定 pending
                execution_status=EXECUTION_STATUS_PENDING,
            )
        )
    return out


def _parse_research_targets(raw: Any) -> List[ResearchTarget]:
    if raw is None or not isinstance(raw, list):
        return []
    targets: List[ResearchTarget] = []
    for t in raw[:MAX_TARGETS]:
        if isinstance(t, str):
            claim = t.strip()
            if claim:
                targets.append(ResearchTarget(claim=claim))
            continue
        if not isinstance(t, dict):
            continue
        claim = str(t.get("claim") or t.get("text") or "").strip()
        if not claim:
            continue
        targets.append(
            ResearchTarget(
                claim=claim,
                priority=str(t.get("priority") or "medium").strip() or "medium",
                purpose=str(t.get("purpose") or "").strip(),
            )
        )
    return targets


def parse_assessment_payload(content: str) -> ResearchNeedAssessmentResult:
    """解析 LLM 输出；失败时 ok=False。

    一致性：
      · SKIP → 两列表强制空
      · REQUIRED/USEFUL → 至少一个列表非空，否则 ok=False（不静默丢方向、不伪造 claim）
      · 缺 content_directions 字段 → []
    """
    data = _extract_json_object(content)
    if not data:
        return ResearchNeedAssessmentResult(
            ok=False,
            error="unparseable_assessment_json",
            decision=DECISION_SKIP,
        )

    decision = str(data.get("decision") or "").strip().upper()
    if decision not in DECISION_VALUES:
        return ResearchNeedAssessmentResult(
            ok=False,
            error=f"invalid_decision:{decision or 'empty'}",
            decision=DECISION_SKIP,
            reason=str(data.get("reason") or "").strip(),
        )

    # 旧 JSON 无 content_directions → .get 得 None → []
    directions = _parse_content_directions(data.get("content_directions"))
    targets = _parse_research_targets(data.get("research_targets"))

    gaps = data.get("evidence_gaps") or []
    prefs = data.get("source_preferences") or []
    if not isinstance(gaps, list):
        gaps = [str(gaps)]
    if not isinstance(prefs, list):
        prefs = [str(prefs)]

    reason = str(data.get("reason") or "").strip()
    gap_list = [str(x).strip() for x in gaps if str(x).strip()]
    pref_list = [str(x).strip() for x in prefs if str(x).strip()]

    if decision == DECISION_SKIP:
        # 强制清空；不保留模型误带的方向/核验
        return ResearchNeedAssessmentResult(
            ok=True,
            decision=DECISION_SKIP,
            reason=reason,
            research_targets=[],
            content_directions=[],
            evidence_gaps=gap_list,
            source_preferences=pref_list,
        )

    if decision in (DECISION_REQUIRED, DECISION_USEFUL):
        if not targets and not directions:
            return ResearchNeedAssessmentResult(
                ok=False,
                error="empty_research_plan",
                decision=decision,
                reason=reason,
                research_targets=[],
                content_directions=[],
                evidence_gaps=gap_list,
                source_preferences=pref_list,
            )

    return ResearchNeedAssessmentResult(
        ok=True,
        decision=decision,
        reason=reason,
        research_targets=targets,
        content_directions=directions,
        evidence_gaps=gap_list,
        source_preferences=pref_list,
    )


def assess_research_need(
    *,
    topic: str = "",
    angle: str = "",
    confirmed_direction: str = "",
    task_goal: str = "",
    creation_goal: str = "",
    research_request: str = "",
    writing_constraints: str = "",
    material_summary: str = "",
    material_claims: Sequence[str] = (),
    comment_leads: Sequence[str] = (),
    existing_facts_text: str = "",
    open_gaps: Sequence[str] = (),
    trigger_hint: Sequence[str] = (),
    llm: Optional[Any] = None,
) -> ResearchNeedAssessmentResult:
    """执行一次必要性判断。永不抛异常：失败返回 ok=False。

    优先消费 research_request（意图种子）与 creation_goal（相关性）；
    writing_constraints 可选透传；缺省时回退旧 task_goal。

    ⚠️ **2026-12-02**：`confirmed_direction` = 用户真正敲定的标题/切入方向。
       此前判定只看 `angle`（泛的旧角度）⇒ 不知道用户实际要写哪个方向
       ⇒ 判出来的核验目标可能不准。
    """
    try:
        template = load_assessment_prompt()
    except Exception as e:
        return ResearchNeedAssessmentResult(
            ok=False,
            error=f"prompt_missing:{type(e).__name__}",
            decision=DECISION_SKIP,
        )

    try:
        prompt = render_assessment_prompt(
            template,
            topic=_clip(topic, 400) or "(无)",
            angle=_clip(angle, 400) or "(无)",
            confirmed_direction=_clip(confirmed_direction, 600) or "(无)",
            task_goal=_clip(task_goal, 800) or "(无)",
            creation_goal=_clip(creation_goal, 600) or "(无)",
            research_request=_clip(research_request, 800) or "(无)",
            writing_constraints=_clip(writing_constraints, 800) or "(无)",
            material_summary=_clip(material_summary, 1200) or "(无)",
            material_claims=_as_bullet_list(material_claims),
            comment_leads=_as_bullet_list(comment_leads),
            existing_facts=_clip(existing_facts_text, 1600) or "(无)",
            open_gaps=_as_bullet_list(open_gaps),
            trigger_hint=", ".join(str(x) for x in trigger_hint if x) or "(无命中)",
        )
    except Exception as e:
        return ResearchNeedAssessmentResult(
            ok=False,
            error=f"prompt_format_fail:{type(e).__name__}",
            decision=DECISION_SKIP,
        )

    try:
        from app.services.content_service import build_llm

        client = llm if llm is not None else build_llm()
        resp = client.invoke(prompt)
        content = getattr(resp, "content", "") or str(resp)
    except Exception as e:
        return ResearchNeedAssessmentResult(
            ok=False,
            error=f"llm_invoke_fail:{type(e).__name__}",
            decision=DECISION_SKIP,
        )

    try:
        return parse_assessment_payload(content)
    except Exception as e:
        return ResearchNeedAssessmentResult(
            ok=False,
            error=f"parse_fail:{type(e).__name__}",
            decision=DECISION_SKIP,
        )


__all__ = [
    "MAX_DIRECTIONS",
    "MAX_TARGETS",
    "assess_research_need",
    "load_assessment_prompt",
    "normalize_targets_to_claims",
    "parse_assessment_payload",
    "render_assessment_prompt",
    "summarize_existing_facts",
]
