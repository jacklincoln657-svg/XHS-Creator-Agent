"""下游打捞通道（阶段六 A6-11）：从 v7 已排除的候选中捞回高价值素材。

定位
----
v7 单维相关性筛选（阶段四）只保留 ``direction ∈ (high, medium)``，
``low`` 一律排除。但实测（run ``c28b439e…``，某一具体题材）发现：

    83 篇 low 中有 40 篇同时具备「互动量 high/medium」
    → 用一次独立的 LLM 语义判断（场景指向性 + 可追问线索）
    → 40 篇收敛到 8 篇，其中 5 篇是**真素材**（含高质量动机/阻力描述）

本模块提供这条**下游通道**：只处理 v7 已判 low 的候选，
**不改动 v7 的任何判定逻辑、不改动标题/正文拆分、不改动排序规则**。

设计约束
--------
1. **不改变 v7 结论**：下游只处理 ``direction_level == "low"`` 的候选；
   v7 判 high/medium/incomplete/failed 的候选**完全不经过本模块**。
2. **不与 v7 竞争名额**：下游产出的是**附加**候选，
   由调用方决定如何与主通道合并（见 ``merge_downstream``）。
3. **判据必须泛化**：本模块**不含任何题材词**——判据里不出现任何具体研究对象的
   领域词汇（示例性说明见本文档，同样不参与判定）。
   全部研究对象信息来自 ``ResearchBrief``（subject / task_goal /
   creation_goal / content_angle / aliases）。换题材即换 brief，无需改代码。
4. **互动量只用于「筛掉明显无价值的高热帖」与排序**，不进入 LLM 判据
   （与 v7「互动不进入相关性判断」保持一致的立场）。
5. **失败不伪装成 low**：LLM 异常 → status=failed，不计入 low。

执行顺序
--------
```
v7 low 候选
  → 互动量过滤（overall_level ∈ {high, medium}；unknown 视为不达标）
  → 逐篇 LLM 场景判断（scene_level + has_lead）
  → scene_level ∈ {high, medium} 且 has_lead == yes  → 打捞候选
  → 按互动量降序
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from app.core.config import settings
from app.models.schemas import NoteBundle, ResearchBrief
from app.services.research.material_gate import (
    BODY_LLM_MAX_CHARS,
    _brief_block,
    _build_llm,
    _clip_body,
)

logger = logging.getLogger(__name__)

PROMPT_PATH = Path("app/prompts/downstream_salvage_prompt.txt")
PROMPT_VERSION = "downstream_salvage_v1_scene_lead"

# 下游候选的互动量档位门槛（池内分位，不是绝对值）
SALVAGE_ELIGIBLE_ENGAGEMENT = ("high", "medium")


# ── LLM schema ──────────────────────────────────────────────────────────────


class SalvageLLMOut(BaseModel):
    """下游打捞的结构化输出。"""

    status: str = "ok"
    scene_level: Optional[str] = None   # high / medium / low
    has_lead: Optional[str] = None      # yes / no
    reason: str = ""
    evidence: str = ""


@dataclass
class SalvageEval:
    """单篇下游判定结果。"""

    note_id: str
    status: str                          # ok / failed
    scene_level: Optional[str] = None
    has_lead: Optional[str] = None
    reason: str = ""
    evidence: str = ""
    error: str = ""
    elapsed_ms: float = 0.0
    prompt_version: str = PROMPT_VERSION

    @property
    def salvaged(self) -> bool:
        """是否应被打捞。

        口径：**场景指向 + 有可追问线索** 双条件。
        仅场景成立而无线索的笔记（结论已说完、无处可问）价值有限，
        实测中此类含较多误捞（独处/缺失叙事），故不纳入。
        """
        return (
            self.status == "ok"
            and self.scene_level in ("high", "medium")
            and self.has_lead == "yes"
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "note_id": self.note_id,
            "status": self.status,
            "scene_level": self.scene_level,
            "has_lead": self.has_lead,
            "salvaged": self.salvaged,
            "reason": self.reason,
            "evidence": self.evidence,
            "error": self.error,
            "elapsed_ms": self.elapsed_ms,
            "prompt_version": self.prompt_version,
        }


@dataclass
class SalvageCandidate:
    """下游打捞候选。"""

    note_id: str
    title: str = ""
    url: str = ""
    engagement_overall: str = "unknown"
    comments_value: Optional[int] = None
    likes_value: Optional[int] = None
    eval: Optional[SalvageEval] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "note_id": self.note_id,
            "title": self.title[:80],
            "url": self.url,
            "engagement_overall": self.engagement_overall,
            "comments": self.comments_value,
            "likes": self.likes_value,
            "scene_level": self.eval.scene_level if self.eval else None,
            "has_lead": self.eval.has_lead if self.eval else None,
        }


@dataclass
class SalvageObservation:
    """下游通道观测（写入 ``budget_used.material_gate.downstream``）。"""

    candidate_count: int = 0          # 进入下游通道的候选数（v7 low 且互动达标）
    evaluated_count: int = 0          # 实际完成 LLM 判断的篇数
    salvaged_count: int = 0           # 打捞成功篇数
    failed_count: int = 0             # 技术失败篇数
    scene_high_count: int = 0
    scene_medium_count: int = 0
    scene_low_count: int = 0
    lead_yes_count: int = 0
    elapsed_sec: float = 0.0
    prompt_version: str = PROMPT_VERSION
    per_note: List[Dict[str, Any]] = field(default_factory=list)
    salvaged: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "candidate_count": self.candidate_count,
            "evaluated_count": self.evaluated_count,
            "salvaged_count": self.salvaged_count,
            "failed_count": self.failed_count,
            "scene_high_count": self.scene_high_count,
            "scene_medium_count": self.scene_medium_count,
            "scene_low_count": self.scene_low_count,
            "lead_yes_count": self.lead_yes_count,
            "elapsed_sec": round(self.elapsed_sec, 3),
            "prompt_version": self.prompt_version,
            "per_note": list(self.per_note),
            "salvaged": list(self.salvaged),
        }


@dataclass
class SalvageResult:
    candidates: List[SalvageCandidate] = field(default_factory=list)
    observation: SalvageObservation = field(default_factory=SalvageObservation)


# ── LLM 调用 ────────────────────────────────────────────────────────────────


def _build_salvage_llm(*, temperature: float = 0.1) -> ChatOpenAI:
    return _build_llm(temperature=temperature)


def evaluate_salvage_llm(
    *,
    brief: ResearchBrief,
    note_id: str,
    title: str,
    raw_content: str,
    invoke_fn=None,
) -> SalvageEval:
    """对单篇做「场景指向性 + 可追问线索」判断。

    **不含任何题材词**：研究对象信息全部来自 brief。
    """
    nid = (note_id or "").strip()
    body = (raw_content or "").strip()
    model_name = str(settings.openai_model or "")

    if not body:
        # 无正文 → 无场景可判；不是 low，是无法判断
        return SalvageEval(
            note_id=nid,
            status="failed",
            error="正文为空，无法判断场景指向性",
        )

    parser = PydanticOutputParser(pydantic_object=SalvageLLMOut)
    prompt = ChatPromptTemplate.from_template(
        PROMPT_PATH.read_text(encoding="utf-8")
    )
    vars_ = {
        **_brief_block(brief),
        "title": (title or "").strip() or "（无标题）",
        "body": _clip_body(body, BODY_LLM_MAX_CHARS),
        "format_instructions": parser.get_format_instructions(),
    }

    t0 = time.perf_counter()
    try:
        if invoke_fn is not None:
            raw = invoke_fn(vars_)
        else:
            chain = prompt | _build_salvage_llm() | parser
            raw = chain.invoke(vars_)
        if isinstance(raw, SalvageLLMOut):
            out = raw
        elif isinstance(raw, dict):
            out = SalvageLLMOut.model_validate(raw)
        else:
            out = SalvageLLMOut.model_validate(raw)
    except Exception as e:
        logger.warning("downstream salvage LLM failed note=%s err=%s", nid, e)
        return SalvageEval(
            note_id=nid,
            status="failed",
            error=f"{type(e).__name__}: {e}"[:300],
            elapsed_ms=round((time.perf_counter() - t0) * 1000, 1),
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    status = (out.status or "ok").strip().lower()
    if status != "ok":
        return SalvageEval(
            note_id=nid,
            status="failed",
            reason=out.reason or "",
            error=out.reason or status,
            elapsed_ms=elapsed_ms,
        )

    scene = (out.scene_level or "").strip().lower() or None
    lead = (out.has_lead or "").strip().lower() or None
    return SalvageEval(
        note_id=nid,
        status="ok",
        scene_level=scene,
        has_lead=lead,
        reason=out.reason or "",
        evidence=out.evidence or "",
        elapsed_ms=elapsed_ms,
    )


# ── 主流程 ────────────────────────────────────────────────────────────────


def select_downstream_candidates(
    *,
    brief: ResearchBrief,
    bundles: Sequence[NoteBundle],
    v7_low_note_ids: Sequence[str],
    engagement_overall_by_id: Dict[str, str],
    comments_by_id: Optional[Dict[str, Optional[int]]] = None,
    likes_by_id: Optional[Dict[str, Optional[int]]] = None,
    invoke_fn=None,
) -> SalvageResult:
    """在 v7 已排除（low）的候选中做下游打捞。

    参数
    ----
    brief
        研究对象定义。**所有判据信息来自这里**（泛化要求）。
    bundles
        全部候选的 Bundle（按 note_id 索引外的顺序传入即可）。
    v7_low_note_ids
        v7 判为 ``low`` 的 note_id 序列（**只处理这些**）。
    engagement_overall_by_id
        note_id → 互动整体档位（high/medium/low/unknown）。
        只有 high/medium 进入下游；unknown 视为不达标（与 min_* 门槛语义一致）。
    comments_by_id / likes_by_id
        可选的原始值，用于观测与排序。
    invoke_fn
        LLM 调用注入点（测试用）。

    返回
    ----
    ``SalvageResult``：``candidates`` 为打捞成功的候选（按互动量降序），
    ``observation`` 为观测。
    """
    obs = SalvageObservation()
    t0 = time.perf_counter()

    comments_by_id = comments_by_id or {}
    likes_by_id = likes_by_id or {}

    low_set = {nid for nid in (v7_low_note_ids or []) if nid}
    if not low_set:
        obs.elapsed_sec = round(time.perf_counter() - t0, 3)
        return SalvageResult(observation=obs)

    # ── 1. 互动量过滤：只有明显有热度的 low 候选才值得再判一次 ──────────
    pool: List[NoteBundle] = []
    for b in bundles:
        nid = (getattr(b, "note_id", "") or "").strip()
        if not nid or nid not in low_set:
            continue
        if engagement_overall_by_id.get(nid) not in SALVAGE_ELIGIBLE_ENGAGEMENT:
            continue
        pool.append(b)
    obs.candidate_count = len(pool)
    if not pool:
        obs.elapsed_sec = round(time.perf_counter() - t0, 3)
        return SalvageResult(observation=obs)

    # ── 2. 逐篇 LLM 判断 ──────────────────────────────────────────────────
    salvaged: List[SalvageCandidate] = []
    for b in pool:
        nid = (getattr(b, "note_id", "") or "").strip()
        ev = evaluate_salvage_llm(
            brief=brief,
            note_id=nid,
            title=getattr(b, "title", "") or "",
            raw_content=getattr(b, "raw_content", "") or "",
            invoke_fn=invoke_fn,
        )
        obs.evaluated_count += 1
        if ev.status != "ok":
            obs.failed_count += 1
        else:
            if ev.scene_level == "high":
                obs.scene_high_count += 1
            elif ev.scene_level == "medium":
                obs.scene_medium_count += 1
            elif ev.scene_level == "low":
                obs.scene_low_count += 1
            if ev.has_lead == "yes":
                obs.lead_yes_count += 1

        obs.per_note.append(ev.to_dict())

        if ev.salvaged:
            salvaged.append(
                SalvageCandidate(
                    note_id=nid,
                    title=getattr(b, "title", "") or "",
                    url=getattr(b, "url", "") or "",
                    engagement_overall=engagement_overall_by_id.get(nid, "unknown"),
                    comments_value=comments_by_id.get(nid),
                    likes_value=likes_by_id.get(nid),
                    eval=ev,
                )
            )

    # ── 3. 排序：互动量降序（评论数 → 点赞数 → note_id，保证确定性）──────
    salvaged.sort(
        key=lambda c: (
            -(c.comments_value or 0),
            -(c.likes_value or 0),
            c.note_id,
        )
    )
    obs.salvaged_count = len(salvaged)
    obs.salvaged = [c.to_dict() for c in salvaged]
    obs.elapsed_sec = round(time.perf_counter() - t0, 3)

    return SalvageResult(candidates=salvaged, observation=obs)


def merge_downstream(
    *,
    main_candidates: Sequence[Any],
    downstream_candidates: Sequence[SalvageCandidate],
    max_n: int,
    url_to_note: Dict[str, Any],
) -> List[Any]:
    """合并主通道与下游打捞候选，并截断到 ``max_n``。

    规则
    ----
    1. 主通道候选**全部保留**（数量不超过 max_n 时原样返回）。
    2. 主通道已满 ``max_n`` → **下游不占用主通道名额**（保持 v7 语义不变）。
    3. 主通道未满 → 下游按互动量降序**补足**空位。
    4. 去重：同一 url 不重复入选。
    """
    main = list(main_candidates)
    seen_urls = set()
    for c in main:
        u = getattr(c, "url", "") or ""
        if u:
            seen_urls.add(u)

    out = list(main)
    if len(out) >= max_n:
        return out[:max_n]

    for dc in downstream_candidates:
        if len(out) >= max_n:
            break
        u = dc.url or ""
        if u and u in seen_urls:
            continue
        note = url_to_note.get(u)
        if note is None:
            continue
        if u:
            seen_urls.add(u)
        out.append(note)
    return out
