"""
写作素材包：将当前任务 NoteItem 关联 NoteBundle，压缩正文背景 + 受众评论信号，
供选题/正文 Prompt 使用。不参与采集；失败时安全降级。

相关性排序局限：
- AgentRunRequest 仅有 audience / tone / items，无独立「创作主题」字段；
- 主题分依赖可选 goal（上游未传时为 0），生产路径主要靠 audience 与标题/正文重叠；
- 不调用 LLM / Embedding，评分确定性、可解释。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

if TYPE_CHECKING:
    from app.models.external_facts import ExternalFactBlock

import jieba

from app.models.schemas import (
    CommentAnalysisSnapshot,
    NoteBodyAnalysis,
    NoteItem,
)
from app.services.analysis_service import STOPWORDS
from app.services.body_analysis_resolve import resolve_body_analysis
from app.services.note_bundle_store import (
    load_bundle,
    write_comment_snapshot,
)

# S8 批次 4.5 · 修复一·A：评论分析补跑上限的**单一真源**。
# ⚠️ `sample_cards` → `handoff_store` → `session_store`，与本模块无循环依赖。
from app.services.research.sample_cards import COMMENT_ANALYZE_MAX

# M9 §4.6.1：共用入口别名，保持 writing_ammo 既有调用点行为不变
_resolve_body_analysis = resolve_body_analysis

# 仅识别小红书笔记路径中的 id；失败返回空（不用 hash，避免误读其它 Bundle）
_NOTE_ID_IN_URL = re.compile(
    r"(?:explore|discovery/item|search_result)/([a-zA-Z0-9]{16,})",
    re.IGNORECASE,
)

# ── 硬上限（字符；中文按字计）──────────────────────────────────────────────
#
# ⚠️ **S8 批次 4.5 · 修复一**：`MAX_NOTES` 的**篇数截断职责已被取消**。
#
# **历史**：`MAX_NOTES = 3` 是 `prompt_block` 时代的遗留值，
# 原始目的是「省评论分析 LLM 调用」，**不是**限制素材量。
# 改用分块预算时只改了字符预算、没改篇数上限 ⇒ 遗留至今。
#
# **后果**（已查实）：用户在材料面板勾选 N 篇 → `analyze_notes` N 篇全进
# （筛选在「标题与选题」层真实有效）→ `build_writing_ammo` **只取 3 篇**
# ⇒ 正文素材层**筛选意图完全丢失**，且因 `creation_goal` 为空导致排序退化，
# 这 3 篇**不可控**。
#
# **现在**：`MAX_NOTES` 仅作为**默认值**保留（不再用于截断），
# 实际处理数量 = 上游传入的全部笔记（模块一 ≤20 / 模块二按用户实际选择）。
# **不改成 20、不设替代上限** —— 改成 20 仍是「下游再筛一道、只是把筛子放大」。
#
# **架构原则**（批次 4.5 修复一）：
# > 上游筛选负责控制成本；**下游接收负责完整性**；
# > 素材处理负责信息组织（字符预算 + 优先级 + 去重）。
# > 字符预算可限制**表达长度**，但**不得反过来限制接收数量**。
MAX_NOTES = 3
MAX_CONTENT_EXCERPT = 280
MAX_FIELD_ITEM_CHARS = 80
MAX_LIST_ITEMS = 3
MAX_PACK_CHARS = 1600

# 阶段六 A6-11：写作时按需补跑评论分析的上限。
#
# ⚠️ **S8 批次 4.5 · 修复一·A**：与「笔记接收数量」**彻底解耦**。
#
# **历史**：此前硬编码 3（恰好等于 MAX_NOTES），后改为跟随 MAX_NOTES ——
# 理由是「写作只用 max_notes 篇笔记，每篇最多补跑一次分析」。
# **该理由在取消篇数截断后已不成立** ⇒ 必须独立。
#
# **现在**：
# - 正文**全量接收**（不再有 max_notes 截断）；
# - 评论快照**优先复用**（`bundle.comment_snapshot is not None` ⇒ 零 LLM 调用）；
# - 缺快照的才按需补跑，**上限独立**；
# - ⚠️ **超预算只少该篇的评论信号，绝不因此丢弃该篇正文**（见 `build_writing_ammo`）。
#
# **取值**：沿用既有单一真源 `sample_cards.COMMENT_ANALYZE_MAX`（= 20），
# 与评论采集预算 / 入选硬上限同口径 —— **不新造数字**。
MAX_ON_DEMAND_ANALYZE = COMMENT_ANALYZE_MAX

# ── 新版材料分块预算（字符）────────────────────────────────────────────────
# 背景：MAX_PACK_CHARS=1600 是旧 prompt_block 的兼容上限。它把正文、评论信号
# 拼在一起统一截尾，实测导致正文材料段被挤满（真实 Writer Prompt 材料段恰为
# 1623 = 1600 + 23 头部）。新版改为**按类别分配独立预算** + **按重要性裁剪**，
# 不再依赖旧上限。
#
# 量级依据：目标模型为 deepseek-chat（64K 上下文，见 .env OPENAI_MODEL）。
# 改良后 Writer Prompt 总量约 8,000 chars ≈ 5.3K tokens，与现状
# （7,842 / 7,967 chars）同阶，距 64K 有两个数量级余量。
# 若 OPENAI_MODEL 变更，需重新评估这两个常量。
CONTENT_MATERIAL_BUDGET = 2400
AUDIENCE_INSIGHT_BUDGET = 1200
# 写法参考仅进 Strategy；短预算，避免挤占内容主槽
STYLE_REFERENCE_BUDGET = 800
MATERIAL_TOTAL_BUDGET = CONTENT_MATERIAL_BUDGET + AUDIENCE_INSIGHT_BUDGET

# 单条内容材料（claim）的最大展示长度
MAX_CLAIM_ITEM_CHARS = 160
# 单条证据片段的最大展示长度
MAX_EVIDENCE_ITEM_CHARS = 60

# 主题分权重高于受众分（有 goal 时）；同分保留输入序
_WEIGHT_GOAL = 2.0
_WEIGHT_AUDIENCE = 1.0

# 内容材料四类 claim 的**兜底**优先级（仅在四因素打分接近时作 tie-break）
# 真正的主排序依据是 `_claim_priority` 的多因素打分。
_CLAIM_TYPE_FALLBACK = {
    "content": 0,
    "opinion": 1,
    "experience": 2,
    "speculation": 3,
}

AnalyzeFn = Callable[..., CommentAnalysisSnapshot]


@dataclass
class NoteAmmo:
    note_id: str
    title: str
    source_label: str
    content_excerpt: str = ""
    audience_signals: List[str] = field(default_factory=list)
    disputes: List[str] = field(default_factory=list)
    dislikes: List[str] = field(default_factory=list)
    golden_quotes: List[str] = field(default_factory=list)
    sentiment: str = ""
    has_bundle: bool = False
    has_snapshot: bool = False
    analyzed_on_demand: bool = False
    skipped_reason: str = ""
    # 正文语义分析结果（第三方笔记）。有值即表示正文已被完整读取并结构化。
    body_analysis: Optional[NoteBodyAnalysis] = None
    # 经校验通过的评论原话及其来源下标（与 golden_quotes 同序）。
    # source_index 是**原始评论列表下标**，不是真实评论 ID（采集层未保留）。
    quote_sources: List[int] = field(default_factory=list)


@dataclass
class ResearchAssessmentSummary:
    """M3-A：Assessment 结构化摘要（进程内；不进 to_dict / 持久化）。"""

    decision: str = ""
    reason: str = ""
    evidence_gaps: List[str] = field(default_factory=list)
    research_targets: List[Any] = field(default_factory=list)
    content_directions: List[Any] = field(default_factory=list)
    ok: bool = True
    error: str = ""


@dataclass
class WritingAmmoPack:
    notes: List[NoteAmmo] = field(default_factory=list)
    prompt_block: str = ""
    # ── 新版分块材料（Writer 实际使用）────────────────────────────────
    content_material_block: str = ""
    audience_insight_block: str = ""
    # 写法参考：BodyStructure 组织摘要；仅 Strategy 合并使用
    style_reference_block: str = ""
    # 外部事实参考：公开来源核验结果；Writer 与 Critic 共用（同一份精简块）
    external_reference_block: str = ""
    # 预留：样本互动指标（尚未填充）
    sample_metrics_block: str = ""
    selected_note_ids: List[str] = field(default_factory=list)
    on_demand_analyze_count: int = 0
    degraded: List[str] = field(default_factory=list)
    # ── S8 批次 4.5 · 修复一·A：评论分析预算用尽而未补跑的笔记 ──────────
    # ⚠️ **这些笔记的正文仍然完整进入了素材处理** ——
    #    只是没拿到评论信号（受众洞察 / 分歧 / 雷点 / 金句）。
    # ⚠️ 这不是「丢篇」，是「少信号」—— 两者的区别必须在产物里可查。
    analyze_budget_exhausted_ids: List[str] = field(default_factory=list)
    # ── M3-A：结构化研究上下文（仅当前进程；禁止进入 to_dict）────────
    # ExternalFactBlock | None；外研关闭/失败且无复用时为 None
    # 类型用 TYPE_CHECKING 前向引用，避免顶层强依赖；运行时仍惰性 import。
    external_fact_block: Optional["ExternalFactBlock"] = field(default=None, repr=False)
    # ResearchAssessmentSummary | None；未跑 Assessment 时为 None
    research_assessment_summary: Optional[ResearchAssessmentSummary] = field(
        default=None, repr=False
    )

    def to_dict(self) -> Dict[str, Any]:
        """持久化/debug 契约：不含 external_fact_block / research_assessment_summary。"""
        return {
            "selected_note_ids": list(self.selected_note_ids),
            "on_demand_analyze_count": self.on_demand_analyze_count,
            "analyze_budget_exhausted_ids": list(self.analyze_budget_exhausted_ids),
            "degraded": list(self.degraded),
            "prompt_block": self.prompt_block,
            "prompt_block_chars": len(self.prompt_block),
            "content_material_block": self.content_material_block,
            "content_material_block_chars": len(self.content_material_block),
            "audience_insight_block": self.audience_insight_block,
            "audience_insight_block_chars": len(self.audience_insight_block),
            "style_reference_block": self.style_reference_block,
            "style_reference_block_chars": len(self.style_reference_block),
            "external_reference_block": self.external_reference_block,
            "external_reference_block_chars": len(self.external_reference_block),
            "notes": [asdict(n) for n in self.notes],
        }


def _clip(text: str, limit: int) -> str:
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)].rstrip() + "…"


def _is_empty_signal(text: str) -> bool:
    t = (text or "").strip()
    return (not t) or t.startswith("无有效信息")


def _signals_from_snapshot(snap: CommentAnalysisSnapshot) -> Dict[str, List]:
    audience: List[str] = []
    disputes: List[str] = []
    dislikes: List[str] = []
    quotes: List[str] = []
    quote_sources: List[int] = []

    if not _is_empty_signal(snap.discussion_topic):
        audience.append(_clip(f"讨论焦点：{snap.discussion_topic}", MAX_FIELD_ITEM_CHARS))
    if not _is_empty_signal(snap.consensus):
        audience.append(_clip(f"共鸣点：{snap.consensus}", MAX_FIELD_ITEM_CHARS))
    for v in snap.core_viewpoints or []:
        if not _is_empty_signal(v):
            audience.append(_clip(v, MAX_FIELD_ITEM_CHARS))
        if len(audience) >= MAX_LIST_ITEMS + 2:
            break

    if not _is_empty_signal(snap.controversy):
        disputes.append(_clip(snap.controversy, MAX_FIELD_ITEM_CHARS))
    if not _is_empty_signal(snap.audience_dislikes):
        dislikes.append(_clip(snap.audience_dislikes, MAX_FIELD_ITEM_CHARS))

    # 引文与来源下标同步保留（一一对应、同序）。
    # 仅保留经 comment_evidence 校验通过的引文；来源缺失时记 -1 表示"无来源"，
    # 不伪造下标，也不因来源缺失而丢弃已校验的引文。
    sources = list(snap.golden_quote_sources or [])
    for i, q in enumerate(snap.golden_quotes or []):
        if _is_empty_signal(q):
            continue
        quotes.append(_clip(q, MAX_FIELD_ITEM_CHARS))
        quote_sources.append(sources[i] if i < len(sources) else -1)
        if len(quotes) >= MAX_LIST_ITEMS:
            break

    return {
        "audience_signals": audience[: MAX_LIST_ITEMS + 2],
        "disputes": disputes[:MAX_LIST_ITEMS],
        "dislikes": dislikes[:MAX_LIST_ITEMS],
        "golden_quotes": quotes[:MAX_LIST_ITEMS],
        "quote_sources": quote_sources[:MAX_LIST_ITEMS],
        "sentiment": ""
        if _is_empty_signal(snap.sentiment_trend)
        else _clip(snap.sentiment_trend, MAX_FIELD_ITEM_CHARS),
    }


def _resolve_note_id(note: NoteItem) -> str:
    """仅用当前笔记 URL 解析；失败返回空，禁止 hash/猜测其它 id。"""
    raw = (note.url or "").strip()
    if not raw:
        return ""
    if re.fullmatch(r"[a-zA-Z0-9]{16,}", raw):
        return raw
    m = _NOTE_ID_IN_URL.search(raw)
    if m:
        return m.group(1)
    return ""


def _tokens(text: str) -> Set[str]:
    """复用 analysis_service 停用词 + jieba，确定性分词。"""
    out: Set[str] = set()
    for word in jieba.lcut(text or ""):
        cleaned = word.strip().lower()
        if (
            cleaned
            and cleaned not in STOPWORDS
            and len(cleaned) >= 2
            and not re.fullmatch(r"[\W_]+", cleaned)
        ):
            out.add(cleaned)
    return out


def _overlap_score(query: Set[str], doc: Set[str]) -> float:
    if not query or not doc:
        return 0.0
    inter = query & doc
    if not inter:
        return 0.0
    # 更长词略加权，避免单字噪声（已过滤 <2）
    return float(sum(1.0 + 0.25 * max(0, len(t) - 2) for t in inter))


def _substring_ngram_score(query: str, doc_text: str) -> float:
    """
    jieba 对领域词常切错（如「龙珠重制版」→「龙珠重/制版」）。
    用查询串上的 2/3 字中文窗口做子串命中，补足漏匹配；确定性、无词典依赖。
    """
    if not (query or "").strip() or not (doc_text or "").strip():
        return 0.0
    cjk = "".join(re.findall(r"[\u4e00-\u9fff]", query))
    if len(cjk) < 2:
        return 0.0
    hits = 0.0
    seen: Set[str] = set()
    for n, weight in ((3, 1.5), (2, 1.0)):
        if len(cjk) < n:
            continue
        for i in range(len(cjk) - n + 1):
            gram = cjk[i : i + n]
            if gram in seen:
                continue
            if gram in doc_text:
                seen.add(gram)
                hits += weight
    return hits


def _query_doc_score(query: str, doc_text: str, doc_tokens: Set[str]) -> float:
    if not (query or "").strip():
        return 0.0
    return _overlap_score(_tokens(query), doc_tokens) + _substring_ngram_score(
        query, doc_text
    )


def score_note_relevance(
    note: NoteItem,
    *,
    audience: str = "",
    goal: str = "",
) -> float:
    """
    可解释相关分 = 主题分*_WEIGHT_GOAL + 受众分*_WEIGHT_AUDIENCE。
    仅用 NoteItem 标题/正文，不读 Bundle、不调 LLM。
    goal 为空时主题分为 0（生产路径常见）。
    """
    doc_text = f"{note.title or ''} {note.content or ''}"
    doc_tok = _tokens(doc_text)
    goal_s = _query_doc_score(goal, doc_text, doc_tok)
    aud_s = _query_doc_score(audience, doc_text, doc_tok)
    return round(goal_s * _WEIGHT_GOAL + aud_s * _WEIGHT_AUDIENCE, 4)


def rank_notes_for_ammo(
    notes: Sequence[NoteItem],
    *,
    audience: str = "",
    goal: str = "",
) -> List[Tuple[int, NoteItem, float]]:
    """
    按相关分降序；同分按原输入下标升序（稳定）。
    返回 [(原下标, note, score), ...]。
    """
    ranked: List[Tuple[int, NoteItem, float]] = []
    for i, note in enumerate(notes):
        s = score_note_relevance(note, audience=audience, goal=goal)
        ranked.append((i, note, s))
    ranked.sort(key=lambda t: (-t[2], t[0]))
    return ranked


def _note_useful(note: NoteItem, ammo: NoteAmmo) -> bool:
    if (ammo.content_excerpt or "").strip():
        return True
    if ammo.audience_signals or ammo.disputes or ammo.dislikes or ammo.golden_quotes:
        return True
    if (note.content or "").strip() and len((note.content or "").strip()) > 20:
        return True
    return False


def _format_note_block(ammo: NoteAmmo) -> str:
    lines = [
        f"· 扫到的帖子（{ammo.source_label}）",
        f"  标题大概是：{ammo.title or '（无标题）'}",
    ]
    if ammo.content_excerpt:
        lines.append(f"  里头提到：{ammo.content_excerpt}")
    if ammo.audience_signals:
        lines.append("  底下有人在意：")
        lines.extend(f"  - {x}" for x in ammo.audience_signals)
    if ammo.disputes:
        lines.append("  有人意见不合（别写成「所有人都这样想」）：")
        lines.extend(f"  - {x}" for x in ammo.disputes)
    if ammo.dislikes:
        lines.append("  有人嫌弃/踩雷：")
        lines.extend(f"  - {x}" for x in ammo.dislikes)
    if ammo.golden_quotes:
        lines.append("  评论里原话味道（偷语气，别整句搬）：")
        lines.extend(f"  - 「{x}」" for x in ammo.golden_quotes)
    if ammo.sentiment:
        lines.append(f"  评论区气氛：{ammo.sentiment}")
    if ammo.skipped_reason:
        lines.append(f"  （备注：{ammo.skipped_reason}）")
    return "\n".join(lines)


def build_prompt_block(notes: Sequence[NoteAmmo], *, max_chars: Optional[int] = None) -> str:
    if not notes:
        return ""
    limit = MAX_PACK_CHARS if max_chars is None else max_chars
    header = (
        "【你刚才翻过的帖/评论线索——用来想清楚读者卡点，不要汇报引用】\n"
        "用法：挑一点最戳人的，消化成自己的判断、共情或建议；"
        "别写「根据评论/结合笔记」；别整段复制；别把个别吐槽写成全网共识；"
        "别人的经历不要改写成你自己的亲身故事；"
        "最后是一篇能发的分享，不是调研摘要。\n"
    )
    parts: List[str] = [header]
    used = len(header)
    for ammo in notes:
        block = _format_note_block(ammo) + "\n"
        if used + len(block) > limit:
            remain = limit - used - 20
            if remain > 80:
                parts.append(_clip(block, remain) + "\n")
            break
        parts.append(block)
        used += len(block)
    return "".join(parts).strip()


def _collect_notes_research_inputs(
    notes: Sequence[Any],
) -> Tuple[List[str], List[str], str]:
    """从笔记抽取 material_claims / comment_leads / 短摘要（供 Assessment）。"""
    material_claims: List[str] = []
    comment_leads: List[str] = []
    summary_bits: List[str] = []
    for n in list(notes or [])[:12]:
        title = str(getattr(n, "title", "") or "").strip()
        if title:
            summary_bits.append(title)
        for key in ("audience_signals", "disputes", "dislikes"):
            for item in list(getattr(n, key, []) or [])[:3]:
                text = str(item).strip()
                if text:
                    comment_leads.append(text)
        ba = getattr(n, "body_analysis", None)
        for c in list(getattr(ba, "claims", []) or [])[:6]:
            text = str(getattr(c, "text", "") or "").strip()
            if text:
                material_claims.append(text)
    summary = "；".join(summary_bits[:6])
    return material_claims, comment_leads, summary


def _assessment_summary_from_result(assessment: Any) -> ResearchAssessmentSummary:
    """从 Assessment 结果抽取 M3-A 摘要（保留对象引用，不二次调用 LLM）。"""
    return ResearchAssessmentSummary(
        decision=str(getattr(assessment, "decision", "") or ""),
        reason=str(getattr(assessment, "reason", "") or ""),
        evidence_gaps=[
            str(x) for x in (getattr(assessment, "evidence_gaps", None) or []) if str(x).strip()
        ],
        research_targets=list(getattr(assessment, "research_targets", None) or []),
        content_directions=list(getattr(assessment, "content_directions", None) or []),
        ok=bool(getattr(assessment, "ok", True)),
        error=str(getattr(assessment, "error", "") or ""),
    )


def _retain_fact_block(
    pack: WritingAmmoPack, block: Optional["ExternalFactBlock"]
) -> None:
    """挂载本轮结构化 FactBlock（进程内）；不改变文本渲染。"""
    if block is None:
        return
    pack.external_fact_block = block


def _attach_external_reference(
    pack: WritingAmmoPack,
    *,
    topic: str,
    angle: str,
    confirmed_direction: str = "",
    goal: str,
    task_goal: str,
    notes: Sequence[Any],
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """执行外部事实研究并把结果写入 pack.external_reference_block。

    阶段 1：选题对齐共用路径先走 ResearchNeedAssessment，再进入现有 ReAct。
    **失败绝不阻断创作**：研究异常时只在 degraded 里留痕，
    外部事实块留空，Writer 照常写稿。

    M3-A：同时在 pack 上保留 external_fact_block / research_assessment_summary
    （仅进程内；不进 to_dict）。
    """
    from app.models.external_facts import (
        DECISION_REQUIRED,
        DECISION_SKIP,
        DECISION_USEFUL,
        ExternalFactBlock,
    )
    from app.services.external_research_service import (
        detect_trigger,
        generate_claims,
        run_external_research,
    )
    from app.services.material_blocks import (
        DEFAULT_EXTERNAL_BLOCK_BUDGET,
        compose_external_reference_material,
    )
    from app.services.research_need_assessment import (
        assess_research_need,
        normalize_targets_to_claims,
        summarize_existing_facts,
    )

    material_claims, comment_leads, material_summary = _collect_notes_research_inputs(
        notes
    )
    effective_goal = task_goal or goal

    kwargs: Dict[str, Any] = dict(extra or {})
    # P1-1B 旁路观测：仅验收 Sidecar；pop 掉，绝不进入 LLM/工具 kwargs。
    sidecar = kwargs.pop("_p1_research_sidecar", None)
    _fp_block = None
    if sidecar is not None:
        from app.services.debug_direct_research_sidecar import fingerprint_fact_block as _fp_block
    # 未显式覆盖的预算参数取自 settings（可由 .env 调整）
    try:
        from app.core.config import settings

        kwargs.setdefault("timeout_sec", settings.external_research_timeout_sec)
        kwargs.setdefault("web_search_limit", settings.external_research_web_search_limit)
        kwargs.setdefault("web_fetch_limit", settings.external_research_web_fetch_limit)
        kwargs.setdefault("model_call_limit", settings.external_research_model_call_limit)
    except Exception:
        pass

    def _sc(fn_name: str, fn: Any) -> None:
        """观测旁路：失败只记入 Sidecar.observation_errors，不改 pack 业务字段。"""
        if sidecar is None:
            return
        try:
            fn()
        except Exception as e:
            try:
                sidecar.note_error(fn_name, e)
            except Exception:
                pass

    # 可选：调用方经 kwargs 传入已有 FactBlock（阶段 1 通常为空；不伪造）
    existing_block = kwargs.pop("existing_fact_block", None)
    if existing_block is not None and not isinstance(existing_block, ExternalFactBlock):
        existing_block = None
    existing_text, _resolved_hints, open_from_facts = summarize_existing_facts(
        existing_block
    )
    open_gaps = list(kwargs.pop("open_gaps", None) or []) + list(open_from_facts)
    assessment_llm = kwargs.pop("assessment_llm", None)
    claims_llm = kwargs.pop("llm", None)
    creation_goal = str(kwargs.pop("creation_goal", "") or "").strip()
    research_request = str(kwargs.pop("research_request", "") or "").strip()

    # 旧规则仅作诊断 hint，不再做最终闸门
    trigger_hits = detect_trigger(topic, angle, effective_goal)
    pack.degraded.append(
        "external_research_trigger_hint:"
        + (",".join(trigger_hits) if trigger_hits else "none")
    )

    assessment = assess_research_need(
        topic=topic,
        angle=angle,
        confirmed_direction=confirmed_direction,
        task_goal=effective_goal,
        creation_goal=creation_goal,
        research_request=research_request,
        material_summary=material_summary,
        material_claims=material_claims,
        comment_leads=comment_leads,
        existing_facts_text=existing_text,
        open_gaps=open_gaps,
        trigger_hint=trigger_hits,
        llm=assessment_llm,
    )
    # M3-A：Assessment 摘要始终保留（含失败）；不扩大调用
    pack.research_assessment_summary = _assessment_summary_from_result(assessment)
    _sc("record_assessment", lambda: sidecar.record_assessment(assessment))

    if not assessment.ok:
        pack.degraded.append("external_research:assessment_failed")
        if assessment.error:
            pack.degraded.append(f"assessment_error:{assessment.error}")
        _sc(
            "record_ext_assessment_failed",
            lambda: sidecar.record_external_research(
                branch="assessment_failed",
                called_run_external_research=False,
            ),
        )
        _sc(
            "record_ammo_assessment_failed",
            lambda: sidecar.record_ammo_render(
                external_reference_block=pack.external_reference_block or "",
                degraded=list(pack.degraded),
            ),
        )
        # 不退回 detect_trigger，不启动 ReAct
        return

    decision = (assessment.decision or "").upper()
    pack.degraded.append(f"external_research_decision:{decision}")
    if assessment.reason:
        pack.degraded.append(f"assessment_reason:{assessment.reason[:120]}")

    if decision == DECISION_SKIP:
        pack.degraded.append("external_research:skipped")
        # ── 已有材料的复用契约（P0-3）──────────────────────────────
        # 调用方已经拿到过外部材料（existing_fact_block）时，
        # SKIP **不等于**「把已有材料丢掉」——它只表示「这次不必再跑一轮研究」。
        # 因此这里直接渲染已有材料，而不是返回一个空块。
        reused = False
        if existing_block is not None:
            pack.external_reference_block = compose_external_reference_material(
                existing_block,
                for_writer=True,
                budget=DEFAULT_EXTERNAL_BLOCK_BUDGET,
            )
            _retain_fact_block(pack, existing_block)
            pack.degraded.append("external_research:reused_existing_fact_block")
            reused = True
        _sc(
            "record_ext_skip",
            lambda: sidecar.record_external_research(
                branch="skip_reused_existing" if reused else "skip_no_existing",
                called_run_external_research=False,
                reused_existing_fact_block=reused,
                fact_block=existing_block if reused else None,
            ),
        )
        _sc(
            "record_ammo_skip",
            lambda: sidecar.record_ammo_render(
                external_reference_block=pack.external_reference_block or "",
                degraded=list(pack.degraded),
                fact_block_fingerprint=(
                    _fp_block(existing_block) if (reused and _fp_block) else ""
                ),
            ),
        )
        return

    if decision not in (DECISION_REQUIRED, DECISION_USEFUL):
        pack.degraded.append("external_research:assessment_failed")
        pack.degraded.append(f"assessment_error:unexpected_decision:{decision}")
        _sc(
            "record_ext_unexpected_decision",
            lambda: sidecar.record_external_research(
                branch=f"unexpected_decision:{decision or 'empty'}",
                called_run_external_research=False,
            ),
        )
        _sc(
            "record_ammo_unexpected",
            lambda: sidecar.record_ammo_render(
                external_reference_block=pack.external_reference_block or "",
                degraded=list(pack.degraded),
            ),
        )
        return

    claims = normalize_targets_to_claims(assessment.research_targets)
    claims_source = "assessment"
    content_directions = list(getattr(assessment, "content_directions", None) or [])
    if content_directions:
        pack.degraded.append(
            f"external_research_content_directions:{len(content_directions)}:pending"
        )

    claims_fallback_used = False
    if not claims and not content_directions:
        # Assessment 已确认需要研究但两边都空 → 仅一次 generate_claims 兜底
        claims = generate_claims(
            topic=topic,
            angle=angle,
            task_goal=effective_goal,
            material_claims=material_claims,
            comment_leads=comment_leads,
            llm=claims_llm,
        )
        claims_source = "generate_claims_fallback"
        claims_fallback_used = True
        pack.degraded.append("external_research:claims_fallback")

    if not claims and not content_directions:
        pack.degraded.append("external_research:no_claims")
        _sc(
            "record_ext_no_claims",
            lambda: sidecar.record_external_research(
                branch="no_claims_after_fallback",
                called_run_external_research=False,
                claims_fallback_used=claims_fallback_used,
            ),
        )
        _sc(
            "record_ammo_no_claims",
            lambda: sidecar.record_ammo_render(
                external_reference_block=pack.external_reference_block or "",
                degraded=list(pack.degraded),
            ),
        )
        return

    if claims:
        pack.degraded.append(f"external_research_claims_source:{claims_source}")
    if content_directions and not claims:
        pack.degraded.append("external_research:content_directions_only")

    try:
        block = run_external_research(
            topic=topic,
            angle=angle,
            task_goal=effective_goal,
            material_claims=material_claims,
            comment_leads=comment_leads,
            precomputed_claims=claims or None,
            content_directions=content_directions or None,
            skip_trigger_gate=True,
            decision_source="research_need_assessment",
            assessment_decision=decision,
            llm=claims_llm,
            **kwargs,
        )
    except Exception as e:
        pack.degraded.append(f"external_research_fail:{type(e).__name__}")
        # ── 失败兜底（P0-3）──────────────────────────────────────
        # 新一轮研究失败/超时，**不能**把已有材料一并丢掉：
        # 退回渲染 existing_fact_block，让 Writer 至少还有上一轮的材料可用。
        reused = False
        if existing_block is not None:
            pack.external_reference_block = compose_external_reference_material(
                existing_block,
                for_writer=True,
                budget=DEFAULT_EXTERNAL_BLOCK_BUDGET,
            )
            _retain_fact_block(pack, existing_block)
            pack.degraded.append(
                "external_research:fallback_to_existing_fact_block"
            )
            reused = True
        _sc(
            "record_ext_exception",
            lambda: sidecar.record_external_research(
                branch="run_external_research_exception",
                called_run_external_research=True,
                reused_existing_fact_block=reused,
                fact_block=existing_block if reused else None,
                claims_fallback_used=claims_fallback_used,
                extra={"exception": type(e).__name__},
            ),
        )
        _sc(
            "record_ammo_exception",
            lambda: sidecar.record_ammo_render(
                external_reference_block=pack.external_reference_block or "",
                degraded=list(pack.degraded),
            ),
        )
        return

    pack.degraded.append(f"external_research:{block.status}")
    if block.status == "skipped":
        # 研究内部跳过：同样退回已有材料，而不是交出空块。
        reused = False
        if existing_block is not None:
            pack.external_reference_block = compose_external_reference_material(
                existing_block,
                for_writer=True,
                budget=DEFAULT_EXTERNAL_BLOCK_BUDGET,
            )
            _retain_fact_block(pack, existing_block)
            pack.degraded.append(
                "external_research:fallback_to_existing_fact_block"
            )
            reused = True
        else:
            # 无已有块可复用时仍保留本轮 skipped 结构化对象（状态原样）
            _retain_fact_block(pack, block)
        _sc(
            "record_ext_status_skipped",
            lambda: sidecar.record_external_research(
                branch="research_status_skipped",
                called_run_external_research=True,
                reused_existing_fact_block=reused,
                fact_block=existing_block if reused else block,
                claims_fallback_used=claims_fallback_used,
            ),
        )
        _sc(
            "record_ammo_status_skipped",
            lambda: sidecar.record_ammo_render(
                external_reference_block=pack.external_reference_block or "",
                degraded=list(pack.degraded),
            ),
        )
        return
    # ── 合并已有材料（P0-3）────────────────────────────────────
    # 新一轮结果**不能**静默覆盖已有条目/来源：
    # 同一条主张以**新结果为准**，但已有条目里新结果没覆盖到的部分要留下，
    # 避免「跑了一轮新的，之前核过的就没了」。
    merged_block = block
    if existing_block is not None:
        merged_block, merge_drifts = _merge_fact_blocks(existing_block, block)
        pack.degraded.append("external_research:merged_existing_fact_block")
        # 主张漂移留痕：同 ID 但主张实质变化时，来源没有并集，
        # 两条主张各自保留自己的证据。记进 degraded 以便事后可查。
        for d in merge_drifts or []:
            pack.degraded.append(
                "merge_claim_drift:{cid}:{old}->{new}(as {did})".format(
                    cid=d.get("claim_id", "?"),
                    old=str(d.get("old_claim", ""))[:40],
                    new=str(d.get("new_claim", ""))[:40],
                    did=d.get("derived_claim_id", "?"),
                )
            )
    pack.external_reference_block = compose_external_reference_material(
        merged_block,
        for_writer=True,
        budget=DEFAULT_EXTERNAL_BLOCK_BUDGET,
    )
    _retain_fact_block(pack, merged_block)
    # 省略留痕：渲染层因长度上限省略掉的条目，在 degraded 里也记一笔，
    # 便于事后区分「本来就没有」与「被预算挤掉了」。
    _omitted = _extract_omitted_note(pack.external_reference_block)
    if _omitted:
        pack.degraded.append(f"external_research_omitted:{_omitted}")
    _sc(
        "record_ext_ok",
        lambda: sidecar.record_external_research(
            branch="ran_external_research",
            called_run_external_research=True,
            reused_existing_fact_block=False,
            claims_fallback_used=claims_fallback_used,
            fact_block=merged_block,
            extra={"fresh_status": getattr(block, "status", None)},
        ),
    )
    _sc(
        "record_ammo_ok",
        lambda: sidecar.record_ammo_render(
            external_reference_block=pack.external_reference_block or "",
            degraded=list(pack.degraded),
            fact_block_fingerprint=(_fp_block(merged_block) if _fp_block else ""),
        ),
    )


def _extract_omitted_note(block_text: str) -> str:
    """从渲染块里读出「因长度上限省略」的那条说明（供 degraded 留痕）。"""
    if not block_text:
        return ""
    for line in block_text.split("\n"):
        s = line.strip()
        if s.startswith("（因长度上限省略"):
            return s.strip("（）")[:120]
        if s.startswith("（冲突或不可用条目本次未能展示"):
            return s.strip("（）")[:120]
    return ""


def _merge_fact_blocks(existing: Any, fresh: Any) -> Tuple[Any, List[Dict[str, Any]]]:
    """合并两个 ExternalFactBlock：新的补旧的，旧的保留新的没覆盖的。

    合并规则（保守、可预测，不引入新的分类体系）：
      · items：按 claim_id 归并。**同一主张**（归一化后文本相同）时，
        新条目为主，旧条目里新条目没有的**来源**会补进来（不丢出处）。
        **同一 claim_id 但主张实质变化**时，禁止来源并集 —— 保留为两条
        独立条目，各自保留自己的来源，新条目派生唯一 ID，并记录漂移留痕。
      · content_findings：按 direction_id 归并，同 id 时新条目为主，
        旧条目独有的来源补进来（**不做主张漂移守卫**，d* 与 c* 是两套
        独立命名空间，ContentFinding 也没有 claim 字段）。
      · 旧块独有、新块没有的条目：保留（标注复用）。

    返回：(合并后的块, 漂移记录列表)
    """
    try:
        from app.models.external_facts import ExternalFactBlock as _Block

        merged_items, item_drifts = _merge_items(
            list(getattr(existing, "items", None) or []),
            list(getattr(fresh, "items", None) or []),
            guard_claim_drift=True,
        )
        merged_findings, _finding_drifts = _merge_items(
            list(getattr(existing, "content_findings", None) or []),
            list(getattr(fresh, "content_findings", None) or []),
        )
        meta = dict(getattr(fresh, "research_meta", None) or {})
        if item_drifts:
            # 漂移留痕写入 research_meta：合并时 meta 只沿用 fresh 的，
            # 这里必须显式构造，否则记录会随合并一起丢失。
            meta["merge_claim_drift"] = item_drifts
        return (
            _Block(
                status=str(getattr(fresh, "status", "") or ""),
                items=merged_items,
                content_findings=merged_findings,
                research_advice=str(getattr(fresh, "research_advice", "") or ""),
                research_meta=meta,
                triggered_by=str(getattr(fresh, "triggered_by", "") or ""),
                budget_used=dict(getattr(fresh, "budget_used", None) or {}),
            ),
            item_drifts,
        )
    except Exception as e:
        # 合并失败不致命：用新块（原行为），但要留痕，避免静默降级
        print(f"[writing_ammo] fact block merge failed: {type(e).__name__}: {e}")
        return fresh, []


def _normalize_claim_text(text: str) -> str:
    """归一化主张文本：**只处理书写形式差异，不处理语义差异**。

    做：全角→半角、去空白、去标点、大小写折叠。
    不做：不判断语义等价 —— 「代表作归属」与「原唱归属」必须保留为差异。

    归一化过头会把本该合并的条目误判成漂移，让同一主张在正文出现两遍，
    所以这里只去「纯形式」噪声。
    """
    s = unicodedata.normalize("NFKC", str(text or ""))
    out: List[str] = []
    for ch in s:
        if ch.isspace():
            continue
        cat = unicodedata.category(ch)
        if cat.startswith("P") or cat.startswith("C"):
            # P*: 标点（《》「」、，。等）；C*: 控制/格式字符
            continue
        out.append(ch.lower())
    return "".join(out)


def _derive_unique_claim_id(base_id: str, taken: Set[str]) -> str:
    """为漂移后的新条目派生一个**全局唯一**的 claim_id。

    必须在整个合并结果内唯一：若 c1#2 已被占用则继续递增。
    派生 ID 是纯内部标识（渲染层不展示 claim_id），但必须真实唯一 ——
    否则下一轮合并会把这两条再次当成同一条，来源重新串线。
    """
    n = 2
    while True:
        cand = f"{base_id}#{n}"
        if cand not in taken:
            return cand
        n += 1


def _with_claim_id(item: Any, new_id: str) -> Any:
    """复制条目并替换 claim_id（保留其余全部字段）。"""
    if new_id == str(getattr(item, "claim_id", "") or ""):
        return item
    try:
        if hasattr(item, "model_copy"):
            return item.model_copy(update={"claim_id": new_id})
        if hasattr(item, "copy"):
            return item.copy(update={"claim_id": new_id})
    except Exception:
        pass
    try:
        data = dict(item)
        data["claim_id"] = new_id
        return type(item)(**data)
    except Exception:
        return item


def _merge_items(
    old_items: Sequence[Any],
    new_items: Sequence[Any],
    *,
    guard_claim_drift: bool = False,
) -> Tuple[List[Any], List[Dict[str, Any]]]:
    """按 claim_id/direction_id 归并两组条目，保留双方来源。

    guard_claim_drift=True 时（仅 items）：同一 ID 但主张实质变化的条目
    **不并集来源**，而是保留为两条独立记录 —— 旧条目保留原 ID 与自身来源，
    新条目派生唯一 ID 并保留自身来源，同时返回漂移记录。

    返回：(合并后的条目列表, 漂移记录列表)
    """
    out: List[Any] = []
    index: Dict[str, int] = {}
    # claim_id → (在 out 中的位置, 该 ID 归属的归一化主张)
    id_owner: Dict[str, Tuple[int, str]] = {}
    drifts: List[Dict[str, Any]] = []

    for item in list(old_items) + list(new_items):
        raw_id = str(
            getattr(item, "claim_id", "") or getattr(item, "direction_id", "") or ""
        ).strip()
        if not raw_id:
            out.append(item)
            continue

        norm = _normalize_claim_text(getattr(item, "claim", "") or "") if guard_claim_drift else ""
        # 组合键：同一 ID + 同一（归一化）主张 → 同一条目 → 可以并集来源
        # 空主张无法比较，退回按 ID 合并（保持旧行为）
        key = raw_id if not norm else f"{raw_id}\x00{norm}"

        if key in index:
            pos = index[key]
            out[pos] = _merge_one_item(out[pos], item)
            continue

        # 新条目：需要检查同 ID 是否已被别的主张占用
        new_id = raw_id
        owner = id_owner.get(raw_id)
        if owner is not None and norm:
            _owner_pos, owner_norm = owner
            if owner_norm and owner_norm != norm:
                # ── 主张漂移：禁止来源并集，保留两条独立记录 ──
                new_id = _derive_unique_claim_id(raw_id, set(id_owner.keys()))
                item = _with_claim_id(item, new_id)
                drifts.append(
                    {
                        "claim_id": raw_id,
                        "derived_claim_id": new_id,
                        "old_claim": _claim_of(out[owner[0]]),
                        "new_claim": _claim_of(item),
                    }
                )

        pos = len(out)
        out.append(item)
        index[key] = pos
        if guard_claim_drift:
            id_owner.setdefault(new_id, (pos, norm))
    return out, drifts


def _claim_of(item: Any) -> str:
    """取条目的主张文本（items 用 claim；findings 无此字段，返回空）。"""
    return str(getattr(item, "claim", "") or "")


def _merge_one_item(base: Any, other: Any) -> Any:
    """同一条目合并：来源取并集，其余字段以 other（更新的）为准。

    **调用前提**：两者是同一主张（同一 claim_id 且归一化后主张文本相同）。
    主张发生实质变化时不得走这里 —— 参见 `_merge_items` 的漂移分支。
    """
    old_sources = list(getattr(base, "sources", None) or [])
    new_sources = list(getattr(other, "sources", None) or [])
    seen = {
        (str(getattr(s, "url", "") or ""), str(getattr(s, "relevant_excerpt", "") or ""))
        for s in new_sources
    }
    merged_sources = list(new_sources)
    for s in old_sources:
        key = (
            str(getattr(s, "url", "") or ""),
            str(getattr(s, "relevant_excerpt", "") or ""),
        )
        if key not in seen:
            merged_sources.append(s)
            seen.add(key)
    try:
        # pydantic v2：直接用字段级复制，避免整体重建丢字段
        if hasattr(other, "model_copy"):
            return other.model_copy(update={"sources": merged_sources})
        if hasattr(other, "copy"):
            return other.copy(update={"sources": merged_sources})
    except Exception:
        pass
    # 兜底：能整体重建就重建，不能则保留新条目
    try:
        data = dict(other)
        data["sources"] = merged_sources
        return type(other)(**data)
    except Exception:
        return other


def _collect_material_claims(pack: WritingAmmoPack) -> List[str]:
    """从内容材料里抽取候选事实主张（供研究规划补充核验）。"""
    out: List[str] = []
    for ammo in pack.notes:
        analysis = getattr(ammo, "body_analysis", None)
        if analysis is None:
            continue
        for claim in getattr(analysis, "claims", None) or []:
            text = str(getattr(claim, "text", "") or "").strip()
            if text:
                out.append(text)
    return out


def _collect_comment_leads(pack: WritingAmmoPack) -> List[str]:
    """从评论信号里抽取风险线索（仅作为**待核验问题**，不作为事实依据）。"""
    out: List[str] = []
    for ammo in pack.notes:
        for key in ("disputes", "dislikes"):
            for item in getattr(ammo, key, None) or []:
                text = str(item).strip()
                if text:
                    out.append(text)
    return out


def build_writing_ammo(
    notes: Sequence[NoteItem],
    *,
    audience: str = "",
    goal: str = "",
    max_notes: int = MAX_NOTES,
    max_on_demand_analyze: int = MAX_ON_DEMAND_ANALYZE,
    analyze_fn: Optional[AnalyzeFn] = None,
    persist_snapshot: bool = True,
    allow_on_demand_analyze: bool = True,
    topic: str = "",
    angle: str = "",
    confirmed_direction: str = "",
    body_analyze_fn: Optional[Callable[..., NoteBodyAnalysis]] = None,
    allow_body_analyze: bool = True,
    enable_external_research: bool = False,
    task_goal: str = "",
    creation_goal: str = "",
    research_request: str = "",
    external_research_kwargs: Optional[Dict[str, Any]] = None,
) -> WritingAmmoPack:
    """
    处理传入的**全部**当前任务笔记（⚠️ S8 批次 4.5 修复一：不再有篇数截断）。

    ⚠️ **篇数截断已取消** —— 原 `MAX_NOTES = 3` 是 `prompt_block` 时代遗留值
    （原始目的是省评论分析调用，非限制素材量），导致用户在材料面板的圈选
    在正文素材层**完全失效**。
    ⇒ 现在**完整接收**上游传入的全部已选笔记；
      信息组织交给现有的字符预算 + 优先级打分 + 来源去重机制。

    ⚠️ **正文接收与评论分析彻底分离**（修复一·A）：
    - 正文（claim 提取）**全量接收**；
    - 评论快照**优先复用**（零 LLM 调用）；
    - 缺快照的按需补跑，**上限独立**（`max_on_demand_analyze`）；
    - **超预算只少该篇的评论信号，绝不因此丢弃该篇正文**（见 `analyze_budget_exhausted`）。

    选取前按 goal（主题，可选）与 audience（受众）对标题/正文做确定性相关排序；
    同分保持输入顺序。URL 无法解析为 note_id 时不读 Bundle（防误读）。

    本阶段新增：正文语义分析（body_analysis）与分块材料
    （content_material_block / audience_insight_block）。
    正文分析失败时**不回退**到 content_excerpt 冒充"正文已完整处理"，
    而是在内容材料块中显式写明失败原因。

    外部事实研究（enable_external_research）：
    - **默认关闭**。这是唯一物理接入点，Direct 与 Agent 两条路径共用本函数，
      一次改动两条路径同时获得能力。
    - 开启时先走 ResearchNeedAssessment（无工具），再按决策进入现有 ReAct。
    - 关闭时**不产生任何网络或 Assessment/研究 LLM 调用**（脚本与单测默认安全）。
    - Critic 兜底重建路径必须显式关闭，避免重复研究与判断。
    """
    pack = WritingAmmoPack()
    if not notes:
        pack.degraded.append("empty_notes")
        # 外部研究不依赖笔记：有选题也可能有外部事实缺口。
        # 早退分支在这里完成研究（notes 为空，_attach_external_reference 会跳过抽取）。
        if enable_external_research:
            _extra = dict(external_research_kwargs or {})
            if creation_goal and "creation_goal" not in _extra:
                _extra["creation_goal"] = creation_goal
            if research_request and "research_request" not in _extra:
                _extra["research_request"] = research_request
            _attach_external_reference(
                pack,
                topic=topic,
                angle=angle,
                confirmed_direction=confirmed_direction,
                goal=goal,
                task_goal=task_goal,
                notes=notes,
                extra=_extra,
            )
        return pack

    if analyze_fn is None and allow_on_demand_analyze:
        from app.services.comment.comment_analyzer import analyze_comments as _default_analyze

        analyze_fn = _default_analyze

    if body_analyze_fn is None and allow_body_analyze:
        from app.services.body_analysis_service import (
            analyze_bundle_body as _default_body_analyze,
        )

        body_analyze_fn = _default_body_analyze

    selected: List[NoteAmmo] = []
    on_demand = 0
    ordered = rank_notes_for_ammo(notes, audience=audience, goal=goal)

    # ⚠️ **S8 批次 4.5 · 修复一**：原 `if len(selected) >= max_notes: break` 已删除。
    # ⇒ 不再有「因数量截断而丢弃整篇笔记」的关卡。
    # ⇒ `max_notes` 参数**保留但不再用于截断**（向后兼容旧调用方签名）。
    # ⚠️ 修复一·A：评论分析预算**独立**计数，与笔记接收数量无关。
    analyze_budget_exhausted: List[str] = []

    for _orig_i, note, _score in ordered:
        nid = _resolve_note_id(note)
        title = (note.title or "").strip() or "（无标题）"
        ammo = NoteAmmo(
            note_id=nid or "unlinked",
            title=title,
            source_label=(nid[:12] + "…") if nid and len(nid) > 12 else (nid or "无关联ID"),
        )

        # 正文：优先 Bundle.raw_content，否则 NoteItem.content
        content = (note.content or "").strip()
        bundle = None
        if nid:
            bundle = load_bundle(nid)
            if bundle is None:
                pack.degraded.append(f"no_bundle:{nid}")
            else:
                ammo.has_bundle = True
                if (bundle.raw_content or "").strip():
                    content = bundle.raw_content.strip()
                if (bundle.title or "").strip():
                    ammo.title = bundle.title.strip()
        else:
            pack.degraded.append(f"unlinked_url:{(note.url or '')[:48]}")
            ammo.skipped_reason = "无法从 URL 可靠关联 NoteBundle"

        ammo.content_excerpt = _clip(content, MAX_CONTENT_EXCERPT)

        # 正文语义分析：读**完整**正文，不是 280 字符截断。
        # 优先复用已落盘且版本/指纹匹配的结果（零 LLM 调用）。
        if bundle is not None and body_analyze_fn is not None:
            analysis = _resolve_body_analysis(
                bundle,
                body_analyze_fn=body_analyze_fn,
                persist=persist_snapshot,
                degraded=pack.degraded,
            )
            ammo.body_analysis = analysis

        snap: Optional[CommentAnalysisSnapshot] = None
        if bundle and bundle.comment_snapshot is not None:
            snap = bundle.comment_snapshot
            ammo.has_snapshot = True
        elif (
            allow_on_demand_analyze
            and analyze_fn is not None
            and bundle
            and (bundle.comments_raw or [])
            and on_demand < max_on_demand_analyze
        ):
            try:
                snap = analyze_fn(
                    bundle.comments_raw,
                    note_title=ammo.title,
                )
                on_demand += 1
                ammo.analyzed_on_demand = True
                if persist_snapshot and snap is not None and nid:
                    try:
                        write_comment_snapshot(nid, snap)
                        ammo.has_snapshot = True
                    except Exception:
                        pack.degraded.append(f"persist_snap_fail:{nid}")
            except Exception as e:
                pack.degraded.append(f"analyze_fail:{nid}:{type(e).__name__}")
                ammo.skipped_reason = (ammo.skipped_reason + "; " if ammo.skipped_reason else "") + "评论分析失败已跳过"
                snap = None
        elif (
            bundle
            and (bundle.comments_raw or [])
            and not bundle.comment_snapshot
            and allow_on_demand_analyze
            and analyze_fn is not None
        ):
            # ⚠️ **S8 批次 4.5 · 修复一·A**：评论分析预算已用尽。
            #
            # **关键约束**：这只影响**评论信号**，**不影响正文**。
            # ⇒ 继续往下走（正文照常提取 claim），**不得** `continue` 丢弃本篇。
            #
            # ⚠️ 修复前此处会落到下面的 `elif bundle and not comments_raw` 分支之外的
            # 「静默无信号」状态 —— 用户无从得知这篇的评论为何缺失。
            # 现在明确留痕。
            analyze_budget_exhausted.append(nid or "unlinked")
            pack.degraded.append(f"analyze_budget_exhausted:{nid or 'unlinked'}")
        elif bundle and not (bundle.comments_raw or []) and not bundle.comment_snapshot:
            pack.degraded.append(f"no_comments:{nid}")

        if snap is not None:
            sig = _signals_from_snapshot(snap)
            ammo.audience_signals = sig["audience_signals"]
            ammo.disputes = sig["disputes"]
            ammo.dislikes = sig["dislikes"]
            ammo.golden_quotes = sig["golden_quotes"]
            ammo.quote_sources = sig["quote_sources"]
            ammo.sentiment = sig["sentiment"]

        if not _note_useful(note, ammo):
            # ⚠️ **质量过滤**（非数量限制）：正文空且无任何评论信号 ⇒ 本篇无处理价值。
            # ⚠️ 注意与「因数量上限被丢弃」区分 —— 见批次 4.5 审计报告「丢弃三类分档」。
            # ⚠️ 若本篇是**因评论分析预算用尽**而无信号，
            #    则它已被计入 `analyze_budget_exhausted` —— 但正文仍在此被质量过滤，
            #    因为它确实没有可用正文内容（`content_excerpt` 为空）。
            pack.degraded.append(f"skip_thin:{nid or 'unlinked'}")
            continue

        selected.append(ammo)

    pack.notes = selected
    pack.selected_note_ids = [n.note_id for n in selected if n.note_id != "unlinked"]
    pack.on_demand_analyze_count = on_demand
    # ⚠️ 精确语义：**已进入素材包、但因评论分析预算用尽而没有评论信号**的笔记。
    # （若某篇同时被质量过滤 `skip_thin` 排除，它不在 selected_note_ids 里
    #   ⇒ 不计入此处；但 `degraded` 里两个标记都在，可完整回溯。）
    _selected_id_set = set(pack.selected_note_ids)
    pack.analyze_budget_exhausted_ids = [
        nid for nid in analyze_budget_exhausted if nid in _selected_id_set
    ]
    pack.prompt_block = build_prompt_block(selected)
    if not pack.prompt_block:
        pack.degraded.append("empty_ammo_pack")

    # ── 新版分块材料（Writer 实际使用）────────────────────────────────
    # 内容材料与受众洞察**物理分区**：前者只收正文分析产物，
    # 后者只收评论信号。失败时不回退到 content_excerpt。
    from app.services.material_blocks import (
        build_audience_insight_block,
        build_content_material_block,
        build_style_reference_block,
    )

    analyses = [a.body_analysis for a in selected if a.body_analysis is not None]
    pack.content_material_block = build_content_material_block(
        analyses,
        goal=goal,
        topic=topic,
        angle=angle,
        budget=CONTENT_MATERIAL_BUDGET,
    )
    pack.audience_insight_block = build_audience_insight_block(
        selected,
        goal=goal,
        topic=topic,
        angle=angle,
        budget=AUDIENCE_INSIGHT_BUDGET,
    )
    pack.style_reference_block = build_style_reference_block(
        analyses,
        budget=STYLE_REFERENCE_BUDGET,
    )

    # ── 第三通道：外部事实参考（唯一物理接入点）──────────────────────
    # Direct 与 Agent 两条路径都经过本函数 → 一次改动两条路径同时获得能力。
    #
    # **默认关闭**：调用方须显式传 enable_external_research=True。
    # 原因：build_writing_ammo 还有 20 处非生产调用方（9 个脚本 + 11 个测试），
    # 默认开启会让它们意外联网并产生真实费用。
    #
    # 注意：上方（notes 为空时的早退分支之前）已经调用过一次，
    # 这里的调用只覆盖「有笔记」路径，两处都指向同一个 _attach_external_reference。
    if enable_external_research:
        _extra = dict(external_research_kwargs or {})
        if creation_goal and "creation_goal" not in _extra:
            _extra["creation_goal"] = creation_goal
        if research_request and "research_request" not in _extra:
            _extra["research_request"] = research_request
        _attach_external_reference(
            pack,
            topic=topic,
            angle=angle,
            confirmed_direction=confirmed_direction,
            goal=goal,
            task_goal=task_goal,
            notes=notes,
            extra=_extra,
        )
    return pack
