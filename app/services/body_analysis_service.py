"""第三方笔记正文语义分析。

从**完整正文**（不是 280 字符截断）中分离出四类信息 + 独立结构层，
每条信息保留可定位的原文证据。

与 Module B 的关系
-----------------
- Module B 的 `analyze_content_structure` 处理**自有账号作品**（`OwnWorkRecord`），
  维度可复用，但入参与证据底座不同，**不搬迁**。
- 本模块处理**采集来的第三方笔记**（`NoteBundle`），单篇定位即可。

职责边界
---------
1. **只读正文**：本模块只接受 `NoteBundle.raw_content`，签名上不接收
   `comments_raw` / `comment_snapshot` —— 评论不得混入正文分析结果。
2. **不做语义验证**：`BodyEvidence.verified` 只表示"原文定位成功"；
   `BodyClaim.support_status` 恒为 `unassessed`（尚未评估）。
3. **第三方 ≠ 官方事实**：`BodyClaim.verification` 恒为 `third_party_unverified`。
4. **失败不静默**：LLM / 解析 / 证据核验失败时写 `degraded` 标记，
   **绝不退回 280 字符截断结果**冒充"正文已完整处理"。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field, model_validator

from app.core.config import settings
from app.models.schemas import (
    BodyClaim,
    BodyClaimType,
    BodyStructure,
    NoteBodyAnalysis,
)
from app.services.body_evidence import (
    compute_body_analysis_version,
    compute_body_fingerprint,
    verify_body_evidence,
)

logger = logging.getLogger(__name__)

# 正文送入 LLM 的最大长度（避免超长正文撑爆上下文）
BODY_LLM_MAX_CHARS = 3000

# 正文少于该长度视为无正文
_MIN_BODY_CHARS = 8

# 单条 claim 的最大长度
_MAX_CLAIM_TEXT = 200

_PROMPT_PATH = Path("app/prompts/body_analysis_prompt.txt")

_CLAIM_TYPES = ("content", "opinion", "experience", "speculation")


# ── LLM 输出结构 ────────────────────────────────────────────────────────────

class _ClaimOut(BaseModel):
    """单条内容信息。

    字段名宽容处理：LLM 常把归纳写在 `summary`/`content`/`claim`，
    把原文片段放在顶层 `excerpt`/`quote` 而非嵌套 `evidence`。
    这里统一归一，而不是因字段名不统一丢掉**证据内容**。
    """

    claim_type: str = "content"
    text: str = ""
    is_core_claim: bool = False
    evidence: List[Dict[str, Any]] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        if not str(d.get("text") or "").strip():
            for alt in ("summary", "content", "claim", "claim_text", "value"):
                if str(d.get(alt) or "").strip():
                    d["text"] = str(d[alt])
                    break
        ev = d.get("evidence")
        if not ev:
            # 顶层 excerpt/quote → 嵌套 evidence
            flat = d.get("excerpt") or d.get("quote") or d.get("text_evidence")
            if isinstance(flat, str) and flat.strip():
                d["evidence"] = [{"excerpt": flat}]
            elif isinstance(flat, list):
                d["evidence"] = flat
        elif isinstance(ev, dict):
            d["evidence"] = [ev]
        return d


class _StructureOut(BaseModel):
    opening_approach: str = ""
    narrative_structure: str = ""
    expression_style: str = ""
    closing_approach: str = ""
    content_type: str = "other"
    content_type_note: str = ""
    uncertainties: List[str] = Field(default_factory=list)
    structure_evidence: List[Dict[str, Any]] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        ev = d.get("structure_evidence")
        if not ev:
            flat = d.get("evidence") or d.get("excerpt")
            if isinstance(flat, str) and flat.strip():
                d["structure_evidence"] = [{"excerpt": flat}]
            elif isinstance(flat, list):
                d["structure_evidence"] = flat
        elif isinstance(ev, dict):
            d["structure_evidence"] = [ev]
        return d


class _BodyAnalysisLLMOut(BaseModel):
    claims: List[_ClaimOut] = Field(default_factory=list)
    structure: _StructureOut = Field(default_factory=_StructureOut)

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        d = dict(data)
        # 结构可能被模型放在顶层
        if not d.get("structure") and any(
            k in d
            for k in ("opening_approach", "narrative_structure", "expression_style")
        ):
            d["structure"] = {
                k: d.get(k)
                for k in (
                    "opening_approach",
                    "narrative_structure",
                    "expression_style",
                    "closing_approach",
                    "content_type",
                    "content_type_note",
                    "uncertainties",
                    "structure_evidence",
                )
                if d.get(k) is not None
            }
        return d


# ── LLM 构造 ────────────────────────────────────────────────────────────────

def _build_llm() -> ChatOpenAI:
    """构造 LLM。

    与 Module B `module_b_llm.build_llm` 同构，但独立实现以避免
    跨模块耦合（Module B 有 700 篇自有作品历史产物，不应被本模块牵连）。
    """
    kwargs: Dict[str, Any] = {
        "model": settings.openai_model,
        "temperature": 0.1,  # 归纳类任务用低温，分类可复现
        "api_key": settings.openai_api_key,
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)


def _invoke_chain(body: str, *, note_id: str, title: str, body_chars: int,
                  segment_note: str) -> _BodyAnalysisLLMOut:
    """执行 prompt | llm | parser 链。

    抽成独立函数是为了单元测试可以替换它，
    而不必伪造 LangChain 的 Runnable 内部结构。
    """
    parser = PydanticOutputParser(pydantic_object=_BodyAnalysisLLMOut)
    prompt = ChatPromptTemplate.from_template(
        _PROMPT_PATH.read_text(encoding="utf-8")
    )
    chain = prompt | _build_llm() | parser
    return chain.invoke(
        {
            "note_id": note_id,
            "title": title or "",
            "body": body,
            "body_chars": body_chars,
            "segment_note": segment_note,
            "format_instructions": parser.get_format_instructions(),
        }
    )


# ── 分段 ────────────────────────────────────────────────────────────────────

def _split_body(body: str, limit: int = BODY_LLM_MAX_CHARS) -> List[str]:
    """把超长正文按段落边界切成多段。

    优先在空行/换行/句号处断开；找不到断点时按字符硬切。

    **不丢字符**：各段首尾相接覆盖全文，拼接长度 == 原文长度。
    （早期实现用 rstrip/lstrip 丢弃了段间分隔符，导致
    `analyzed_chars < total_chars` 被误判为"正文被截断"。）
    """
    if len(body) <= limit:
        return [body]

    segments: List[str] = []
    start = 0
    n = len(body)
    while start < n:
        remaining = body[start:]
        if len(remaining) <= limit:
            segments.append(remaining)
            break
        window = remaining[:limit]
        # 在窗口后半段找段落边界，避免切在句子中间
        cut = window.rfind("\n\n")
        if cut < limit // 2:
            cut = window.rfind("\n")
        if cut < limit // 2:
            cut = window.rfind("。")
        if cut < limit // 2:
            cut = limit
        segments.append(remaining[:cut])
        start += cut
    return [s for s in segments if s]


# ── 主流程 ──────────────────────────────────────────────────────────────────

def _normalize_claim_type(raw: str) -> BodyClaimType:
    t = str(raw or "").strip().lower()
    return t if t in _CLAIM_TYPES else "content"  # type: ignore[return-value]


def _build_claims(
    raw_claims: Sequence[Any],
    *,
    body: str,
) -> Tuple[List[BodyClaim], int]:
    """把 LLM 输出转成 BodyClaim 列表，逐条做原文定位核验。

    返回 (已核验 claim, 被丢弃数量)。
    定位失败的 claim 直接丢弃，其余保留（不因部分失败整体丢弃）。
    """
    claims: List[BodyClaim] = []
    dropped = 0

    for raw in raw_claims or []:
        # 兼容 dict 与已归一的 _ClaimOut
        if isinstance(raw, _ClaimOut):
            text = (raw.text or "").strip()
            claim_type = raw.claim_type
            raw_evidence = raw.evidence
            is_core = bool(raw.is_core_claim)
        elif isinstance(raw, dict):
            text = str(
                raw.get("text")
                or raw.get("summary")
                or raw.get("content")
                or raw.get("claim")
                or ""
            ).strip()
            claim_type = raw.get("claim_type")
            raw_evidence = raw.get("evidence")
            is_core = bool(raw.get("is_core_claim"))
        else:
            dropped += 1
            continue

        if not text:
            dropped += 1
            continue
        if len(text) > _MAX_CLAIM_TEXT:
            text = text[:_MAX_CLAIM_TEXT]

        # 顶层 excerpt 兜底（LLM 常把片段放在顶层而非嵌套 evidence）
        if not raw_evidence:
            if isinstance(raw, dict):
                flat = raw.get("excerpt") or raw.get("quote")
            else:
                flat = None
            if isinstance(flat, str) and flat.strip():
                raw_evidence = [{"excerpt": flat}]
            elif isinstance(flat, list):
                raw_evidence = flat

        evidence, _rejects = verify_body_evidence(raw_evidence or [], body=body)
        # 无可定位证据 → 该条作废（无证据不进入材料块）
        if not evidence:
            dropped += 1
            continue

        claims.append(
            BodyClaim(
                claim_type=_normalize_claim_type(claim_type),
                text=text,
                evidence=evidence,
                verification="third_party_unverified",
                support_status="unassessed",
                is_core_claim=is_core,
            )
        )
    return claims, dropped


def _build_structure(
    raw_structure: Any,
    *,
    note_id: str,
    title: str,
    body: str,
) -> BodyStructure:
    """构建结构层；结构证据同样需通过原文定位核验。"""
    if isinstance(raw_structure, _StructureOut):
        data: Dict[str, Any] = raw_structure.model_dump()
    elif isinstance(raw_structure, dict):
        data = dict(raw_structure)
    else:
        data = {}

    raw_ev = data.get("structure_evidence")
    if not raw_ev:
        flat = data.get("evidence") or data.get("excerpt")
        if isinstance(flat, str) and flat.strip():
            raw_ev = [{"excerpt": flat}]
        elif isinstance(flat, list):
            raw_ev = flat

    evidence, _rejects = verify_body_evidence(raw_ev or [], body=body)

    ctype = str(data.get("content_type") or "other").strip().lower()
    if ctype not in (
        "recommendation",
        "review",
        "opinion",
        "experience",
        "discussion",
        "explanation",
        "list",
        "story",
        "other",
    ):
        ctype = "other"

    return BodyStructure(
        note_id=note_id,
        opening_approach=str(data.get("opening_approach") or "").strip(),
        narrative_structure=str(data.get("narrative_structure") or "").strip(),
        expression_style=str(data.get("expression_style") or "").strip(),
        closing_approach=str(data.get("closing_approach") or "").strip(),
        content_type=ctype,
        content_type_note=str(data.get("content_type_note") or "").strip(),
        structure_evidence=evidence,
        structure_valid=bool(evidence),
        uncertainties=[str(u) for u in (data.get("uncertainties") or []) if str(u).strip()],
    )


def analyze_body_text(
    *,
    note_id: str,
    title: str,
    body: str,
) -> NoteBodyAnalysis:
    """分析一篇第三方笔记的正文。

    **只读正文**，不接触评论与互动数据。

    返回的 `NoteBodyAnalysis.degraded` 非空表示本次分析有缺失；
    调用方**不得**在失败时回退到截断正文冒充"已完整处理"。
    """
    version = compute_body_analysis_version()
    fingerprint = compute_body_fingerprint(body)
    text = (body or "").strip()
    # 覆盖口径以**去空白后**的正文为准：与实际送入分析的长度同源，
    # 否则首尾空白会让 body_chars < body_total_chars 被误判为"正文被截断"。
    total_chars = len(text)

    result = NoteBodyAnalysis(
        note_id=note_id,
        title=title or "",
        body_chars=0,
        body_total_chars=total_chars,
        analysis_version=version,
        content_fingerprint=fingerprint,
    )

    text = (body or "").strip()
    if not text or len(text) < _MIN_BODY_CHARS:
        result.degraded.append("no_body")
        result.notes = "正文为空或过短，未做语义分析。"
        return result

    segments = _split_body(text)
    result.body_segmented = len(segments) > 1
    segment_note = (
        "这是完整正文（本次已全部分段处理，合并后覆盖全文）"
        if result.body_segmented
        else "这是完整正文"
    )

    all_claims: List[BodyClaim] = []
    structure: Optional[BodyStructure] = None
    analyzed_chars = 0
    failed_segments = 0
    dropped_total = 0

    for idx, seg in enumerate(segments):
        try:
            out = _invoke_chain(
                seg,
                note_id=note_id,
                title=title,
                body_chars=len(seg),
                segment_note=segment_note,
            )
        except Exception as e:  # noqa: BLE001 —— 单段失败不放弃其它段
            failed_segments += 1
            logger.warning(
                "body_analysis segment %d/%d failed for %s: %s",
                idx + 1,
                len(segments),
                note_id,
                e,
            )
            continue

        analyzed_chars += len(seg)
        seg_claims, seg_dropped = _build_claims(out.claims, body=seg)
        all_claims.extend(seg_claims)
        dropped_total += seg_dropped

        # 结构只取第一段的结果（结构是整篇属性）
        if structure is None:
            structure = _build_structure(
                out.structure, note_id=note_id, title=title, body=seg
            )

    result.body_chars = analyzed_chars

    if failed_segments:
        result.degraded.append(f"body_segmented_partial_fail:{failed_segments}")
    if dropped_total:
        result.degraded.append(f"dropped_unverified_claims:{dropped_total}")

    result.claims = all_claims
    result.structure = structure or BodyStructure(note_id=note_id)

    # 确有正文未进入分析 → truncated
    result.body_truncated = analyzed_chars < total_chars

    if not all_claims:
        if "no_verified_evidence" not in result.degraded:
            result.degraded.append("no_verified_evidence")
        result.notes = (
            "正文已读，但没有可定位的原文证据，所有内容信息均未采纳。"
        )
    elif dropped_total:
        result.notes = (
            f"已采纳 {len(all_claims)} 条内容信息；"
            f"{dropped_total} 条因原文片段无法定位被丢弃。"
        )
    else:
        result.notes = f"已采纳 {len(all_claims)} 条内容信息。"

    return result


def analyze_bundle_body(bundle: Any) -> NoteBodyAnalysis:
    """分析 `NoteBundle` 的正文。

    显式只取 `raw_content` —— 从签名上就杜绝评论混入。
    """
    return analyze_body_text(
        note_id=str(getattr(bundle, "note_id", "") or ""),
        title=str(getattr(bundle, "title", "") or ""),
        body=str(getattr(bundle, "raw_content", "") or ""),
    )


__all__ = [
    "BODY_LLM_MAX_CHARS",
    "analyze_body_text",
    "analyze_bundle_body",
]
