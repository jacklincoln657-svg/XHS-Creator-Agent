"""
评论区旁路分析（无状态观察者）

输入：note_title + 单篇笔记评论文本（调用方已按需截取）
输出：CommentAnalysisSnapshot（客观情报；不做创作决策）

设计约定：
- 独立模块，默认不挂主流程；可被后续「快照数组 → 策略层」组装调用
- 低 temperature，Structured Output（Pydantic）锁定字段
- 「有无有效信息」由 LLM + prompt 判断
- 仅评论列表为空时本地直接返回，不调 LLM

第二阶段增补（评论原话真实性）：
- golden_quotes 经**确定性原文校验**后才保留（comment_evidence.verify_quotes）：
  逐字完全一致才通过；截短冒充完整原话、原文不存在、定位歧义一律丢弃。
- 通过的引文记录 golden_quote_sources（原始评论列表下标）。
  采集层未保留真实评论 ID，这里是**位置索引**，不是真实 ID。
- 校验不依赖 LLM 自报，也不要求 LLM 编造索引。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import PydanticOutputParser
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from app.core.config import settings
from app.models.schemas import CommentAnalysisSnapshot
from app.services.comment.comment_consensus import apply_quantifier_guard, validate_claims
from app.services.comment.comment_evidence import verify_quotes

CommentInput = Union[str, dict]

_EMPTY = "无有效信息"


class _CommentLLMOut(BaseModel):
    """LLM 的输出结构。

    与 `CommentAnalysisSnapshot` 的区别：**不包含** `golden_quote_sources` 与
    `golden_quote_rejects` —— 这两个字段由程序在校验阶段写入，
    不让 LLM 参与（避免模型编造来源索引）。
    """

    discussion_topic: str = Field("", description="评论区讨论的核心事件")
    consensus: str = Field("", description="评论区共识；无则填「无有效信息」")
    controversy: str = Field("", description="主要分歧阵营；无则填「无有效信息」")
    audience_dislikes: str = Field("", description="受众雷点或反感点；无则填「无有效信息」")
    core_viewpoints: List[str] = Field(
        default_factory=list, description="用户贡献的 2-3 条补充经验或干货"
    )
    sentiment_trend: str = Field("", description="氛围与情绪倾向")
    golden_quotes: List[str] = Field(
        default_factory=list,
        description="最具网感的评论原话；必须是某条评论的逐字连续完整原文",
    )
    consensus_claims: List[Dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "可验证的共识判断。每项 {'text': str, 'source_indices': list[int]}，"
            "source_indices 为下方评论的编号（1 起）。条数与比例由程序计算。"
        ),
    )


def _load_prompt() -> str:
    path = Path("app/prompts/comment_analysis_prompt.txt")
    return path.read_text(encoding="utf-8")


def _normalize_comments(
    comments: Sequence[CommentInput],
    *,
    max_comments: int = 50,
) -> List[str]:
    """
    接受纯字符串，或 {"text"|"content"|"comment", "likes"|"like_count"}。
    若带点赞字段则按点赞降序截取；否则保持原序截取。
    """
    rows: List[tuple[str, int]] = []
    for item in comments:
        if isinstance(item, str):
            text = item.strip()
            likes = 0
        elif isinstance(item, dict):
            text = str(
                item.get("text")
                or item.get("content")
                or item.get("comment")
                or ""
            ).strip()
            likes_raw = item.get("likes", item.get("like_count", 0))
            try:
                likes = int(likes_raw or 0)
            except (TypeError, ValueError):
                likes = 0
        else:
            continue
        if text:
            rows.append((text, likes))

    if any(likes for _, likes in rows):
        rows.sort(key=lambda x: x[1], reverse=True)

    return [t for t, _ in rows[: max(1, min(int(max_comments), 50))]]


def _empty_snapshot(reason: str = _EMPTY) -> CommentAnalysisSnapshot:
    return CommentAnalysisSnapshot(
        discussion_topic=reason,
        consensus=reason,
        controversy=reason,
        audience_dislikes=reason,
        core_viewpoints=[reason],
        sentiment_trend=reason,
        golden_quotes=[],
    )


def build_comment_llm(
    *,
    temperature: float = 0.2,
    timeout: Optional[float] = None,
    max_retries: Optional[int] = None,
) -> ChatOpenAI:
    """构建评论分析用的模型客户端。

    ``timeout`` / ``max_retries`` 缺省不传 ⇒ 沿用 SDK 默认值，
    **创作路径行为不变**。洞察路径显式传入，避免单条无响应请求
    按默认 read=600s × 3 次重试长时间挂住。
    """
    kwargs = {
        "model": settings.openai_model,
        "temperature": temperature,
        "api_key": settings.openai_api_key,
    }
    if timeout is not None:
        kwargs["timeout"] = float(timeout)
    if max_retries is not None:
        kwargs["max_retries"] = int(max_retries)
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)


def analyze_comments(
    comments: Sequence[CommentInput],
    *,
    note_title: str = "",
    max_comments: int = 50,
    temperature: float = 0.2,
) -> CommentAnalysisSnapshot:
    """
    无状态：同输入应得到同结构输出；不读写全局会话。
    仅当评论列表为空时不调用 LLM；是否「无有效信息」交给模型按 prompt 判断。
    """
    texts = _normalize_comments(comments, max_comments=max_comments)
    if not texts:
        return _empty_snapshot("无有效信息（评论列表为空）")

    title = (note_title or "").strip() or "（未提供标题）"

    parser = PydanticOutputParser(pydantic_object=_CommentLLMOut)
    prompt = ChatPromptTemplate.from_template(_load_prompt())
    llm = build_comment_llm(temperature=temperature)
    chain = prompt | llm | parser

    # 评论带行号，便于模型在需要引用时指认具体第几条
    comments_block = "\n".join(f"[{i + 1}] {t}" for i, t in enumerate(texts))
    llm_out: _CommentLLMOut = chain.invoke(
        {
            "note_title": title,
            "comments_block": comments_block,
            "comments_count": len(texts),
            "format_instructions": parser.get_format_instructions(),
        }
    )

    snapshot = CommentAnalysisSnapshot(
        discussion_topic=llm_out.discussion_topic,
        consensus=llm_out.consensus,
        controversy=llm_out.controversy,
        audience_dislikes=llm_out.audience_dislikes,
        core_viewpoints=list(llm_out.core_viewpoints or []),
        sentiment_trend=llm_out.sentiment_trend,
        golden_quotes=list(llm_out.golden_quotes or []),
    )
    snapshot = _verify_snapshot_quotes(snapshot, texts)
    return _guard_consensus(snapshot, texts)


def _guard_consensus(
    snapshot: CommentAnalysisSnapshot,
    texts: Sequence[str],
) -> CommentAnalysisSnapshot:
    """对 `consensus` 执行群体量词的确定性降级。

    - LLM 提供的 `consensus_claims`（text + source_indices）经程序校验：
      越界下标剔除、按去重后的合法下标算真实条数与比例。
    - `consensus` 里没有可验证支撑的群体量词（多数/普遍/一致…）会被**降级**
      为弱表述（只换词，不新增内容、不丢信息）。
    - 有可验证支撑的量词**保留**（它的比例可以在原文里核对）。
    """
    # LLM 看到的是 **1 起**的评论编号（prompt 里写作 [1] [2] …），
    # 而程序内部一律用 **0 起**的下标。这里做一次显式转换。
    raw_claims = []
    for c in snapshot.consensus_claims or []:
        if not isinstance(c, dict):
            continue
        idx = []
        for i in (c.get("source_indices") or []):
            try:
                n = int(i)
            except (TypeError, ValueError):
                continue
            idx.append(n - 1 if n >= 1 else n)   # 1 起 → 0 起
        raw_claims.append({"text": c.get("text"), "source_indices": idx})

    claims = validate_claims(raw_claims, len(texts))
    snapshot.consensus_claims = [c.to_dict() for c in claims]

    guarded, violations = apply_quantifier_guard(snapshot.consensus, claims)
    snapshot.consensus = guarded
    snapshot.consensus_violations = violations
    return snapshot


def _verify_snapshot_quotes(
    snapshot: CommentAnalysisSnapshot,
    texts: Sequence[str],
) -> CommentAnalysisSnapshot:
    """逐条校验 golden_quotes 是否为**完整评论原文**，并记录来源下标。

    严格规则（本阶段）：
    - 逐字完全一致 → 保留，记录 source_index
    - 仅为原文的一部分（截短）→ 丢弃
    - 原文不存在（凭空生成）→ 丢弃
    - 定位歧义（多条评论都能匹配）→ 丢弃并计数

    校验是**确定性**的：不依赖 LLM 自报，也不要求 LLM 编造索引。
    """
    kept, kept_idx, rejects = verify_quotes(
        snapshot.golden_quotes or [], texts
    )
    snapshot.golden_quotes = kept
    snapshot.golden_quote_sources = kept_idx
    snapshot.golden_quote_rejects = dict(rejects)
    return snapshot
