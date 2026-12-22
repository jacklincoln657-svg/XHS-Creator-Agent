"""单篇语义分析（切片二）：作品内容结构 + 评论信号分类。

本模块负责「第一层：单篇作品理解」：

1. `analyze_content_structure()`：从**正文**归纳内容结构
   （主题 / 细分主题 / 内容类型 / 核心观点 / 切入 / 叙事 / 表达 / 素材 / 结尾）。
2. `analyze_comment_signals()`：把评论归入 7 类信号
   （共鸣 / 具体问题 / 未满足需求 / 反对质疑 / 补充纠正 / 内容请求 / 低价值）。

两条链路相互独立：正文没有就跳过结构分析，评论没有就跳过信号分类。
**没有数据时不调用 LLM**，也不产出空壳结论。

证据约束（与切片一一致，不放松）
--------------------------------
- 内容结构的每个判断都要有正文原文片段支撑，逐条走
  `verify_content_structure_evidence()`；片段对不上就丢弃。
- 每条评论信号必须绑定本篇真实评论原文，逐条走
  `verify_comment_signals()`；对不上、类型非法、摘录过短的直接拒收。
- 摘录少于 2 个字符无法作为证据（系统硬约束，prompt 已写明）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field

from app.models.module_b_analysis import (
    CommentSignal,
    WorkContentStructure,
)
from app.models.own_account import OwnWorkRecord
from app.services.module_b_evidence import (
    verify_comment_signals,
    verify_content_structure_evidence,
)
from app.services.module_b_llm import build_llm

_STRUCTURE_PROMPT = Path("app/prompts/module_b_content_structure_prompt.txt")
_SIGNAL_PROMPT = Path("app/prompts/module_b_comment_signal_prompt.txt")

# 正文送入 LLM 的最大长度（避免超长正文撑爆上下文）
_MAX_BODY_CHARS = 3000
# 参与信号分类的评论上限
_MAX_SIGNAL_COMMENTS = 40
# 单条信号摘录最大长度（与证据模型上限对齐）
_MAX_SIGNAL_EXCERPT = 180

_CONTENT_TYPES = (
    "recommendation",
    "review",
    "opinion",
    "experience",
    "discussion",
    "explanation",
    "list",
    "story",
    "other",
)

_SIGNAL_TYPES = (
    "agreement",
    "question",
    "unmet_need",
    "objection",
    "correction",
    "content_request",
    "low_value",
)


class _StructureLLMOut(BaseModel):
    topic: str = ""
    subtopic: str = ""
    content_type: str = "other"
    content_type_note: str = ""
    core_viewpoint: str = ""
    opening_approach: str = ""
    narrative_structure: str = ""
    expression_style: str = ""
    materials_used: str = ""
    closing_approach: str = ""
    uncertainties: List[str] = Field(default_factory=list)
    body_evidence: List[Dict[str, Any]] = Field(default_factory=list)
    notes: str = ""


class _BodyEvidenceIn(BaseModel):
    """正文证据输入项。

    LLM 常把原文片段放在 `text` 而不是 `excerpt`，
    两种都接受，避免因为字段名不统一而丢掉可核验的证据。
    """

    note_id: str = ""
    kind: str = "body"
    excerpt: str = ""
    text: str = ""


class _SignalLLMOut(BaseModel):
    signals: List[Dict[str, Any]] = Field(default_factory=list)


def _load_prompt(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _invoke_chain(prompt_path: Path, schema: Any, payload: Dict[str, Any]) -> Any:
    """执行 prompt | llm | parser 链。

    抽成独立函数是为了让单元测试可以替换它，
    而不必伪造 LangChain 的 Runnable 内部结构。
    """
    parser = PydanticOutputParser(pydantic_object=schema)
    prompt = ChatPromptTemplate.from_template(_load_prompt(prompt_path))
    chain = prompt | build_llm(temperature=0.1) | parser
    return chain.invoke(
        {**payload, "format_instructions": parser.get_format_instructions()}
    )


def _attributed_comments(work: OwnWorkRecord) -> List[Any]:
    return [
        c
        for c in (work.comments or [])
        if c.attribution_ok and (c.text or "").strip()
    ]


def analyze_content_structure(
    work: OwnWorkRecord, *, allowed_note_ids: Optional[Set[str]] = None
) -> Tuple[Optional[WorkContentStructure], List[str]]:
    """从正文归纳作品内容结构。

    返回 (结构结果, 拒收原因)。无正文时返回 (None, ["no_body"])。
    """
    body = (work.content or "").strip()
    if work.body_status != "success" or len(body) < 8:
        return None, ["no_body"]

    allowed = allowed_note_ids or {work.note_id}
    out: _StructureLLMOut = _invoke_chain(
        _STRUCTURE_PROMPT,
        _StructureLLMOut,
        {
            "note_id": work.note_id,
            "title": work.title or "",
            "body": body[:_MAX_BODY_CHARS],
        },
    )

    evidence, rejects = verify_content_structure_evidence(
        out.body_evidence, work=work, allowed_note_ids=allowed
    )
    # 无任何可核验正文证据 → 结构结论不可用（不得只凭 LLM 断言）
    if not evidence:
        return (
            WorkContentStructure(
                note_id=work.note_id,
                title=work.title,
                topic=out.topic or "",
                subtopic=out.subtopic or "",
                content_type="other",  # type: ignore[arg-type]
                content_type_note="正文证据不足，未接受内容类型判定。",
                uncertainties=list(out.uncertainties or [])
                + ["正文证据未通过校验，未接受结构结论。"],
                body_evidence=[],
                structure_valid=False,
                notes="（无可核验正文证据，整篇结构结论不予采纳）",
            ),
            rejects + ["no_verified_body_evidence"],
        )

    ctype = str(out.content_type or "other").strip().lower()
    if ctype not in _CONTENT_TYPES:
        ctype = "other"

    return (
        WorkContentStructure(
            note_id=work.note_id,
            title=work.title,
            topic=out.topic or "",
            subtopic=out.subtopic or "",
            content_type=ctype,  # type: ignore[arg-type]
            content_type_note=out.content_type_note or "",
            core_viewpoint=out.core_viewpoint or "",
            opening_approach=out.opening_approach or "",
            narrative_structure=out.narrative_structure or "",
            expression_style=out.expression_style or "",
            materials_used=out.materials_used or "",
            closing_approach=out.closing_approach or "",
            uncertainties=list(out.uncertainties or []),
            body_evidence=evidence,
            structure_valid=True,
            notes=out.notes or "",
        ),
        rejects,
    )


def analyze_comment_signals(
    work: OwnWorkRecord, *, allowed_note_ids: Optional[Set[str]] = None
) -> Tuple[List[CommentSignal], List[str]]:
    """把本篇评论归入信号类别。

    返回 (已核验信号, 拒收原因)。无可用评论时返回 ([], ["no_comments"])。
    """
    attributed = _attributed_comments(work)
    if work.comments_status != "success" or not attributed:
        return [], ["no_comments"]

    allowed = allowed_note_ids or {work.note_id}
    used = attributed[:_MAX_SIGNAL_COMMENTS]
    lines = []
    for i, c in enumerate(used):
        cid = c.comment_id or f"idx{i}"
        lines.append(f"[{cid}] {c.text}")
    comments_block = "\n".join(lines)

    out: _SignalLLMOut = _invoke_chain(
        _SIGNAL_PROMPT,
        _SignalLLMOut,
        {
            "note_id": work.note_id,
            "title": work.title or "",
            "comments_used": len(used),
            "comments_cap": 80,
            "truncated": len(attributed) > len(used),
            "comments_block": comments_block,
        },
    )

    signals, rejects = verify_comment_signals(
        out.signals, work=work, allowed_note_ids=allowed
    )
    # 摘录长度裁剪（与证据模型字段上限一致）
    for s in signals:
        if len(s.excerpt) > _MAX_SIGNAL_EXCERPT:
            s.excerpt = s.excerpt[:_MAX_SIGNAL_EXCERPT]
    return signals, rejects


def summarize_signal_counts(
    signals: Sequence[CommentSignal],
) -> Dict[str, int]:
    """按类型统计信号数量（供跨作品层做覆盖度核对）。"""
    counts: Dict[str, int] = {t: 0 for t in _SIGNAL_TYPES}
    for s in signals:
        counts[s.signal_type] = counts.get(s.signal_type, 0) + 1
    return counts


__all__ = [
    "analyze_comment_signals",
    "analyze_content_structure",
    "summarize_signal_counts",
]
