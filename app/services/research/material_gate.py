"""素材入池筛选核心（离线实验与未来生产共用）。

LLM：相关性判断（high/medium/low，单维度）
Python：互动分档 + 相关候选按互动排序截断 ≤20

不写入 NoteBundle.body_analysis；不修改 DeepRank 主链（由调用方决定是否接线）。
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, model_validator

from app.core.config import settings
from app.models.schemas import NoteBundle, ResearchBrief

logger = logging.getLogger(__name__)

GateLevel = Literal["high", "medium", "low"]
GateStatus = Literal["ok", "failed", "incomplete"]
EngagementLevel = Literal["high", "medium", "low", "unknown"]

PROMPT_PATH = Path("app/prompts/material_gate_prompt.txt")
# ⚠️ 模块 C · P2 · 2.4：洞察路径的筛选 prompt（**独立文件**）。
# ⚠️ 为什么独立而不是同一文件加分支 —— 两者的**对标物语义不同**：
#   · 创作研究：问「这篇能不能**供创作参考**」（对标物 = 创作目标 creation_goal）
#   · 洞察研究：问「这篇能不能**反映用户真实情况**」（对标物 = 研究问题 task_goal + 主题范围）
#   ⇒ 混在一个文件里，两套对标物会互相污染措辞 ⇒ 独立文件更安全。
# ⚠️ **共用**的部分（分档定义、判别规则、输出纪律）刻意保持一致措辞，
#    只改「判断什么」那一段 ⇒ 创作路径的 prompt 文件**一个字未动**。
INSIGHT_PROMPT_PATH = Path("app/prompts/material_gate_insight_prompt.txt")
PROMPT_VERSION = "material_gate_v7_relevance_only"
# ⚠️ 洞察分支的 prompt 版本号（单独标识，便于观测区分）
INSIGHT_PROMPT_VERSION = "material_gate_insight_v1_relevance_only"
BODY_LLM_MAX_CHARS = 3000

# 互动排序优先级：数值越小越优先
_ENGAGEMENT_RANK = {"high": 0, "medium": 1, "low": 2, "unknown": 3}
# 方向排序优先级：数值越小越优先
_DIRECTION_RANK = {"high": 0, "medium": 1, "low": 2}
# 相关性合格档位：low 排除；incomplete / failed 不参与排序
_ELIGIBLE_DIRECTION = ("high", "medium")


# ── LLM schema ──────────────────────────────────────────────────────────────


class MaterialGateLLMOut(BaseModel):
    """单篇 LLM 结构化输出。failed/incomplete 时 level 必须为 null。"""

    status: GateStatus = "ok"
    direction_level: Optional[GateLevel] = None
    reason: str = ""
    evidence: str = ""

    @model_validator(mode="after")
    def _check_levels(self) -> "MaterialGateLLMOut":
        if self.status == "ok":
            if self.direction_level is None:
                raise ValueError("status=ok 时必须给出 direction_level")
        else:
            # 不允许失败态带档位冒充已判定
            object.__setattr__(self, "direction_level", None)
        return self


@dataclass
class MaterialGateEval:
    note_id: str
    status: GateStatus
    direction_level: Optional[GateLevel] = None
    reason: str = ""
    evidence: str = ""
    error: str = ""
    model: str = ""
    prompt_version: str = PROMPT_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class MetricBands:
    likes_level: EngagementLevel
    collects_level: EngagementLevel
    comments_level: EngagementLevel
    overall_level: EngagementLevel
    likes_value: Optional[int]
    collects_value: Optional[int]
    comments_value: Optional[int]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class GateCandidate:
    """筛选输入：相关性评价 + 互动 + 候选顺序（由调用方给出）。"""

    note_id: str
    stage_a_order: int
    eval: MaterialGateEval
    engagement: MetricBands
    title: str = ""
    url: str = ""


@dataclass
class GateSelectResult:
    selected: List[GateCandidate] = field(default_factory=list)
    rejected: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "selected": [
                {
                    "note_id": c.note_id,
                    "stage_a_order": c.stage_a_order,
                    "title": c.title,
                    "url": c.url,
                    "direction_level": c.eval.direction_level,
                    "engagement_overall": c.engagement.overall_level,
                }
                for c in self.selected
            ],
            "rejected": list(self.rejected),
        }


# ── LLM ─────────────────────────────────────────────────────────────────────


def _build_llm(*, temperature: float = 0.1) -> ChatOpenAI:
    kwargs: Dict[str, Any] = {
        "model": settings.openai_model,
        "temperature": temperature,
        "api_key": settings.openai_api_key or "empty",
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)


def _brief_block(brief: ResearchBrief) -> Dict[str, str]:
    aliases = brief.aliases or []
    return {
        "task_goal": (brief.task_goal or "").strip() or "（空）",
        "creation_goal": (brief.creation_goal or "").strip() or "（空）",
        "content_angle": (brief.content_angle or "").strip() or "（空）",
        "subject": (brief.subject or "").strip() or "（空）",
        "aliases": "、".join(str(a) for a in aliases if str(a).strip()) or "（无）",
    }


def _insight_brief_block(brief: ResearchBrief) -> Dict[str, str]:
    """洞察路径的 prompt 变量（⚠️ 模块 C · P2 · 2.4）。

    ⚠️ **不含 `creation_goal`** —— 洞察没有创作目标。
    ⚠️ 对标物 = `task_goal`（研究问题）+ `subject`（主题范围）。
    """
    aliases = brief.aliases or []
    return {
        "task_goal": (brief.task_goal or "").strip() or "（空）",
        "subject": (brief.subject or "").strip() or "（空）",
        "aliases": "、".join(str(a) for a in aliases if str(a).strip()) or "（无）",
        "content_angle": (brief.content_angle or "").strip() or "（空）",
    }


def _clip_body(body: str, limit: int = BODY_LLM_MAX_CHARS) -> str:
    text = (body or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "\n…[truncated]"


def _is_blank(text: str) -> bool:
    """空白正文：**仅空白字符**视为无正文。

    注意（阶段六 A6-9 修正）：本函数**不**把纯标签（如 ``#龙珠 #卡卡罗特``）
    判为 blank —— 标签流笔记会**照常送 LLM 判断**，由模型决定 high/medium/low。
    这与 ``note_bundle_store.has_real_body`` 的语义一致（两处曾长期写错，
    导致「纯标签是否算无正文」被误读）。

    设计口径：**短但有内容 → 交模型；只有空白 → 短路 incomplete。**
    """
    stripped = "".join(ch for ch in (text or "") if not ch.isspace())
    return not stripped


def evaluate_note_llm(
    *,
    brief: ResearchBrief,
    note_id: str,
    title: str,
    raw_content: str,
    invoke_fn=None,
    research_path: Optional[str] = None,
) -> MaterialGateEval:
    """对单篇做 LLM 相关性判断。失败不填默认档。

    不做固定长度门槛：短正文但含明确具体内容应交由模型判断；
    只有空白/纯标签型正文才短路为 incomplete。

    ⚠️ 模块 C · P2 · 2.4：`research_path="insight"` ⇒ 换用**洞察筛选 prompt**
    （对标物 = 研究问题 + 主题范围，**不含创作目标**）。
    ⚠️ 创作路径（`research_path` 为空或 `creation`）⇒ **行为逐字节不变**。
    """
    nid = (note_id or "").strip()
    body = (raw_content or "").strip()
    model_name = str(settings.openai_model or "")
    is_insight = str(research_path or "").strip().lower() == "insight"

    if _is_blank(body):
        return MaterialGateEval(
            note_id=nid,
            status="incomplete",
            error="正文为空或仅含空白字符",
            model=model_name,
        )

    parser = PydanticOutputParser(pydantic_object=MaterialGateLLMOut)
    if is_insight:
        prompt = ChatPromptTemplate.from_template(
            INSIGHT_PROMPT_PATH.read_text(encoding="utf-8")
        )
        vars_ = {
            **_insight_brief_block(brief),
            "note_id": nid,
            "title": (title or "").strip() or "（无标题）",
            "body": _clip_body(body),
            "format_instructions": parser.get_format_instructions(),
        }
    else:
        prompt = ChatPromptTemplate.from_template(
            PROMPT_PATH.read_text(encoding="utf-8")
        )
        vars_ = {
            **_brief_block(brief),
            "note_id": nid,
            "title": (title or "").strip() or "（无标题）",
            "body": _clip_body(body),
            "format_instructions": parser.get_format_instructions(),
        }

    try:
        if invoke_fn is not None:
            raw = invoke_fn(vars_)
        else:
            chain = prompt | _build_llm() | parser
            raw = chain.invoke(vars_)
        if isinstance(raw, MaterialGateLLMOut):
            out = raw
        elif isinstance(raw, dict):
            out = MaterialGateLLMOut.model_validate(raw)
        else:
            out = MaterialGateLLMOut.model_validate(raw)

        if out.status != "ok":
            return MaterialGateEval(
                note_id=nid,
                status=out.status,
                reason=out.reason,
                evidence=out.evidence,
                error=out.reason or out.status,
                model=model_name,
            )
        return MaterialGateEval(
            note_id=nid,
            status="ok",
            direction_level=out.direction_level,
            reason=out.reason,
            evidence=out.evidence,
            model=model_name,
        )
    except Exception as e:
        logger.warning("material_gate LLM failed note_id=%s err=%s", nid, e)
        return MaterialGateEval(
            note_id=nid,
            status="failed",
            error=str(e),
            model=model_name,
        )


def evaluate_bundle_llm(
    brief: ResearchBrief,
    bundle: NoteBundle,
    *,
    invoke_fn=None,
    research_path: Optional[str] = None,
) -> MaterialGateEval:
    return evaluate_note_llm(
        brief=brief,
        note_id=bundle.note_id,
        title=bundle.title or "",
        raw_content=bundle.raw_content or "",
        invoke_fn=invoke_fn,
        research_path=research_path,
    )


# ── 互动分档 ─────────────────────────────────────────────────────────────────


def _band_unique_values(values: Sequence[int]) -> Dict[int, GateLevel]:
    """对唯一数值映射 high/medium/low；同值同档。

    边界规格：
    - n=0 → 空映射
    - n=1 → 唯一值判 medium（无对比对象，避免虚假极值）
    - n=2 → 低/高（中间档空缺，保证可区分）
    - n>=3 → 三等分位
    """
    uniq = sorted(set(int(v) for v in values))
    n = len(uniq)
    mapping: Dict[int, GateLevel] = {}
    if n == 0:
        return mapping
    if n == 1:
        mapping[uniq[0]] = "medium"
        return mapping
    if n == 2:
        mapping[uniq[0]] = "low"
        mapping[uniq[1]] = "high"
        return mapping
    low_cut = n // 3
    mid_cut = (2 * n) // 3
    for i, val in enumerate(uniq):
        if i < low_cut:
            mapping[val] = "low"
        elif i < mid_cut:
            mapping[val] = "medium"
        else:
            mapping[val] = "high"
    return mapping


def band_single_metric(values: Sequence[Optional[int]]) -> List[EngagementLevel]:
    """池内单指标分档；None → unknown；0 参与排序。"""
    present_vals = [int(v) for v in values if v is not None]
    mapping = _band_unique_values(present_vals)
    out: List[EngagementLevel] = []
    for v in values:
        if v is None:
            out.append("unknown")
        else:
            out.append(mapping[int(v)])
    return out


def overall_engagement(levels: Sequence[EngagementLevel]) -> EngagementLevel:
    present = [lv for lv in levels if lv != "unknown"]
    if len(present) < 2:
        return "unknown"
    high_n = sum(1 for lv in present if lv == "high")
    low_n = sum(1 for lv in present if lv == "low")
    if high_n >= 2:
        return "high"
    if low_n >= 2:
        return "low"
    return "medium"


def band_engagement_pool(
    rows: Sequence[Dict[str, Optional[int]]],
) -> List[MetricBands]:
    """rows: [{likes, collects, comments}, ...]；值为 Optional[int]。"""
    likes = [r.get("likes") for r in rows]
    collects = [r.get("collects") for r in rows]
    comments = [r.get("comments") for r in rows]
    like_lv = band_single_metric(likes)
    col_lv = band_single_metric(collects)
    cmt_lv = band_single_metric(comments)
    out: List[MetricBands] = []
    for i, r in enumerate(rows):
        triple = (like_lv[i], col_lv[i], cmt_lv[i])
        out.append(
            MetricBands(
                likes_level=triple[0],
                collects_level=triple[1],
                comments_level=triple[2],
                overall_level=overall_engagement(triple),
                likes_value=r.get("likes"),
                collects_value=r.get("collects"),
                comments_value=r.get("comments"),
            )
        )
    return out


def metrics_from_bundle(bundle: NoteBundle) -> Dict[str, Optional[int]]:
    """正式 Bundle：三项字段视为 present（含真实 0）。

    metrics_known 语义（见 NoteBundle.metrics_known）：
    - None  → 历史 Bundle，未标注：保持旧行为（按数值处理）
    - True  → 三项均有可信来源：按真实计数处理
    - False → 互动数据未知或不完整：三项均返回 None（unknown），不得当作真实 0

    注意：必须用 ``is False`` 判断，不能用 ``not ...``，
    否则历史 Bundle 的 None 会被误判为未知，改变已验证的旧行为。
    """
    if getattr(bundle, "metrics_known", None) is False:
        return {"likes": None, "collects": None, "comments": None}
    m = bundle.meta_metrics
    if m is None:
        return {"likes": None, "collects": None, "comments": None}
    return {
        "likes": int(m.likes),
        "collects": int(m.collects),
        "comments": int(m.comments),
    }


# ── 相关性过滤 + 互动排序 + 截断 ──────────────────────────────────────────────


def is_eligible(eval_result: MaterialGateEval) -> bool:
    """相关性合格：判定成功且方向为 high / medium。low 排除。"""
    if eval_result.status != "ok":
        return False
    return eval_result.direction_level in _ELIGIBLE_DIRECTION


def select_candidates(
    candidates: Sequence[GateCandidate],
    *,
    max_n: int = 20,
) -> GateSelectResult:
    """相关候选按互动排序后截断。

    排序键（升序，越小越优先）：
      1. 整体互动档（high < medium < low < unknown）
      2. 方向档（high < medium）
      3. 候选顺序（stage_a_order，越小越优先）

    即 medium+高互动 优先于 high+低互动：先保证相关，再优先表现好的素材。
    """
    accepted: List[Tuple[int, int, int, GateCandidate]] = []
    rejected: List[Dict[str, Any]] = []

    for c in candidates:
        ev = c.eval
        if ev.status != "ok":
            rejected.append(
                {
                    "note_id": c.note_id,
                    "reason": f"eval_{ev.status}",
                    "detail": ev.error or ev.status,
                    "stage_a_order": c.stage_a_order,
                }
            )
            continue
        if ev.direction_level == "low":
            rejected.append(
                {
                    "note_id": c.note_id,
                    "reason": "irrelevant",
                    "detail": "direction=low",
                    "stage_a_order": c.stage_a_order,
                }
            )
            continue
        if ev.direction_level not in _ELIGIBLE_DIRECTION:
            rejected.append(
                {
                    "note_id": c.note_id,
                    "reason": "semantic_not_selected",
                    "detail": f"direction={ev.direction_level}",
                    "stage_a_order": c.stage_a_order,
                }
            )
            continue
        eng_rank = _ENGAGEMENT_RANK.get(c.engagement.overall_level, 3)
        dir_rank = _DIRECTION_RANK.get(ev.direction_level, 2)
        accepted.append((eng_rank, dir_rank, int(c.stage_a_order), c))

    accepted.sort(key=lambda t: (t[0], t[1], t[2]))
    selected = [t[3] for t in accepted[: max(0, int(max_n))]]
    if len(accepted) > max_n:
        for t in accepted[max_n:]:
            c = t[3]
            rejected.append(
                {
                    "note_id": c.note_id,
                    "reason": "over_cap",
                    "detail": (
                        f"engagement={c.engagement.overall_level}, "
                        f"direction={c.eval.direction_level}"
                    ),
                    "stage_a_order": c.stage_a_order,
                }
            )
    return GateSelectResult(selected=selected, rejected=rejected)
