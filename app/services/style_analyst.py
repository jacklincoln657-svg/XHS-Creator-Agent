"""StyleAnalyst：样本 → CreatorReferenceProfile。不进入选题聊天，不改 Writer。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Sequence

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from app.core.config import settings
from app.models.schemas import (
    AntiCopyConstraints,
    CollectionEvidence,
    CreatorReferenceProfile,
    CreatorSampleRef,
    DiscussionSignals,
    NarrativePatterns,
    ResearchLensItem,
    RetrievalPreferences,
    ToneAndStyle,
)

_PROMPT_PATH = Path("app/prompts/style_analyst_prompt.txt")
_DEFAULT_LENSES = (
    ("信息差 / 机制解释", "default_primary"),
    ("对比 / 清单 / 决策辅助", "default_secondary"),
    ("无信息增量的纯情绪发泄", "default_avoid"),
)


class StyleAnalystDraft(BaseModel):
    domain: str = ""
    niche: str = ""
    audience: str = ""
    content_types: List[str] = Field(default_factory=list)
    recurring_topics: List[str] = Field(default_factory=list)
    research_lens: List[ResearchLensItem] = Field(default_factory=list)
    retrieval_preferences: RetrievalPreferences = Field(
        default_factory=RetrievalPreferences
    )
    narrative_patterns: NarrativePatterns = Field(default_factory=NarrativePatterns)
    tone_and_style: ToneAndStyle = Field(default_factory=ToneAndStyle)
    discussion_signals: DiscussionSignals = Field(default_factory=DiscussionSignals)
    overall_confidence: str = "unknown"
    overall_confidence_reason: str = ""
    unknowns: List[str] = Field(default_factory=list)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ensure_lenses(items: Sequence[ResearchLensItem]) -> List[ResearchLensItem]:
    by_pri = {str(x.priority): x for x in items if getattr(x, "priority", None)}
    out: List[ResearchLensItem] = []
    for lens, pri in _DEFAULT_LENSES:
        existing = by_pri.get(pri)
        if existing:
            out.append(existing)
        else:
            out.append(
                ResearchLensItem(
                    lens=lens,
                    priority=pri,
                    confidence="unknown",
                    unknown="样本不足，未形成稳定适用判断",
                )
            )
    return out


def _samples_block(samples: Sequence[CreatorSampleRef], bodies: dict) -> str:
    lines = []
    for i, s in enumerate(samples, 1):
        body = (bodies.get(s.note_id) or "")[:700]
        lines.append(
            f"[{i}] note_id={s.note_id} title={s.title or '（无标题）'} "
            f"author={s.author or '未知'} verified={s.author_verified} "
            f"source={s.source} body_ok={s.body_ok} comments_ok={s.comments_ok}\n"
            f"正文摘录：{body or '（无正文）'}"
        )
    return "\n\n".join(lines) if lines else "（无样本）"


def heuristic_draft(samples: Sequence[CreatorSampleRef]) -> StyleAnalystDraft:
    titles = [s.title.strip() for s in samples if (s.title or "").strip()]
    topics = titles[:8]
    body_n = sum(1 for s in samples if s.body_ok)
    conf = "low" if body_n >= 3 else "unknown"
    unknowns = []
    if body_n < 5:
        unknowns.append("正文样本偏少，风格与结构只能作弱假设")
    if not any(s.comments_ok for s in samples):
        unknowns.append("没有评论文本，讨论信号未知")
    lenses = [
        ResearchLensItem(
            lens=_DEFAULT_LENSES[0][0],
            priority="default_primary",
            applicability="仅根据标题/正文是否像解释类内容推测，未证实",
            confidence="unknown",
            unknown="需更多正文才能判断是否稳定使用该视角",
        ),
        ResearchLensItem(
            lens=_DEFAULT_LENSES[1][0],
            priority="default_secondary",
            confidence="unknown",
            unknown="样本不足",
        ),
        ResearchLensItem(
            lens=_DEFAULT_LENSES[2][0],
            priority="default_avoid",
            confidence="unknown",
            unknown="样本不足",
        ),
    ]
    return StyleAnalystDraft(
        recurring_topics=topics,
        content_types=["图文笔记"] if titles else [],
        research_lens=lenses,
        overall_confidence=conf,
        overall_confidence_reason="未调用模型或模型失败，仅用标题/覆盖做占位草稿",
        unknowns=unknowns,
        discussion_signals=DiscussionSignals(
            limitations="外部账号评论不得当作自有受众记忆"
        ),
    )


def _llm_draft(samples_block: str, coverage_block: str) -> StyleAnalystDraft:
    parser = PydanticOutputParser(pydantic_object=StyleAnalystDraft)
    prompt = ChatPromptTemplate.from_template(
        _PROMPT_PATH.read_text(encoding="utf-8")
    )
    kwargs = {
        "model": settings.openai_model,
        "temperature": 0.2,
        "api_key": settings.openai_api_key,
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    llm = ChatOpenAI(**kwargs)
    chain = prompt | llm | parser
    return chain.invoke(
        {
            "samples_block": samples_block,
            "coverage_block": coverage_block,
            "format_instructions": parser.get_format_instructions(),
        }
    )


def build_profile(
    *,
    profile_id: str,
    homepage_url: str,
    creator_id: Optional[str],
    creator_name: Optional[str],
    samples: Sequence[CreatorSampleRef],
    collection: CollectionEvidence,
    bodies: Optional[dict] = None,
    profile_name: str = "",
    use_llm: bool = True,
) -> CreatorReferenceProfile:
    bodies = bodies or {}
    coverage = (
        f"homepage_visit={collection.homepage_visit} list={collection.list_extract} "
        f"urls={collection.urls_extracted} body_ok={collection.body_ok} "
        f"body_fail={collection.body_fail} comments_ok={collection.comments_ok} "
        f"sample_source={collection.sample_source} "
        f"verified={collection.author_verified_count} "
        f"unverified={collection.author_unverified_count} "
        f"{collection.coverage_notes}"
    )
    draft: StyleAnalystDraft
    if use_llm and (settings.openai_api_key or "").strip():
        try:
            draft = _llm_draft(_samples_block(samples, bodies), coverage)
        except Exception as e:
            draft = heuristic_draft(samples)
            draft.unknowns = list(draft.unknowns) + [f"模型分析失败，已降级占位：{e}"]
    else:
        draft = heuristic_draft(samples)
        if not (settings.openai_api_key or "").strip():
            draft.unknowns = list(draft.unknowns) + ["未配置 LLM，档案为低置信占位"]

    conf = draft.overall_confidence
    if conf not in ("unknown", "low", "medium", "high"):
        conf = "unknown"
    now = _utc_now()
    name = (profile_name or "").strip() or (creator_name or "").strip() or "未命名参考卡"
    return CreatorReferenceProfile(
        profile_id=profile_id,
        version=1,
        status="draft",
        profile_name=name,
        creator_name=creator_name,
        homepage_url=homepage_url,
        creator_id=creator_id,
        collection=collection,
        samples=list(samples),
        domain=draft.domain,
        niche=draft.niche,
        audience=draft.audience,
        content_types=list(draft.content_types or []),
        recurring_topics=list(draft.recurring_topics or []),
        research_lens=_ensure_lenses(draft.research_lens or []),
        retrieval_preferences=draft.retrieval_preferences or RetrievalPreferences(),
        narrative_patterns=draft.narrative_patterns or NarrativePatterns(),
        tone_and_style=draft.tone_and_style or ToneAndStyle(),
        discussion_signals=draft.discussion_signals
        or DiscussionSignals(limitations="外部账号评论不得当作自有受众记忆"),
        anti_copy=AntiCopyConstraints(),
        overall_confidence=conf,
        overall_confidence_reason=draft.overall_confidence_reason,
        unknowns=list(draft.unknowns or []),
        created_at=now,
        updated_at=now,
    )
