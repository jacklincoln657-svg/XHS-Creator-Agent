"""
跨笔记内容机会判断（实验模块）。

从多篇 NoteBundle 的正文摘录、comment_snapshot、comments_raw 中归纳
受众需求/争议/内容缺口，供选题 Prompt 使用。

不改 writing_ammo 排序；失败时安全降级为空块。
互动量仅作参考，不写因果断言。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from copy import deepcopy
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI

from app.core.config import settings
from app.models.schemas import NoteBodyAnalysis, NoteItem
from app.services.body_analysis_resolve import resolve_body_analysis
from app.services.intent_analyzer import format_account_profile_block
from app.services.note_bundle_store import extract_note_id, load_bundle
from app.services.writing_ammo import _resolve_note_id

MAX_NOTES = 20
MAX_COMMENTS_PER_NOTE = 8
MAX_OPPORTUNITIES = 3
MAX_EVIDENCE_CHARS = 4500  # 历史全局上限；不得因 O2 全局扩容
EVIDENCE_INPUT_BUDGET = 14000  # 仅用于选题 LLM 的 evidence_json
_CLAIM_EXCERPT_MAX = 60


@dataclass
class EvidenceRef:
    note_id: str
    note_title: str
    kind: str  # snapshot | comment | body
    text: str
    # M11：本次调用内临时 ID（E1/E2…）；不持久化、不加 Schema
    evidence_id: str = ""


@dataclass
class ContentOpportunity:
    title: str
    audience_need: str
    evidence: List[EvidenceRef] = field(default_factory=list)
    novelty: str = ""
    limitations: str = ""
    claim_type: str = "interpretation"  # observed_fact | interpretation | hypothesis
    evidence_strength: str = "medium"  # strong | medium | weak


@dataclass
class OpportunityPack:
    opportunities: List[ContentOpportunity] = field(default_factory=list)
    observed_facts: List[str] = field(default_factory=list)
    limitations: List[str] = field(default_factory=list)
    note_ids_used: List[str] = field(default_factory=list)
    degraded: List[str] = field(default_factory=list)
    prompt_block: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "opportunities": [
                {
                    **{k: v for k, v in asdict(o).items() if k != "evidence"},
                    "evidence": [asdict(e) for e in o.evidence],
                }
                for o in self.opportunities
            ],
            "observed_facts": list(self.observed_facts),
            "limitations": list(self.limitations),
            "note_ids_used": list(self.note_ids_used),
            "degraded": list(self.degraded),
            "prompt_block": self.prompt_block,
            "prompt_block_chars": len(self.prompt_block),
        }


_UNIVERSAL_CLAIM_RE = re.compile(
    r"(多数人|大多数人|普遍认为|普遍认同|大家都|网友都|粉圈普遍|评论区都|"
    r"读者普遍|所有人都|一致认为|吵翻了|都在说)"
)
_FEEDBACK_STRICT_TOPICAL_RE = re.compile(
    r"(偶然提及|附带提及|不要把.{0,12}当成|别把.{0,12}当|"
    r"证据不足|不要硬凑|禁止.{0,10}普遍|不要虚构|少写清单|"
    r"不要.*专题|勿.*专题|不足以)"
)
# 从意图中抽取专题词时忽略的过短/虚词片段
_FOCUS_SKIP = {
    "补充",
    "相关",
    "讨论",
    "重点",
    "基于",
    "真实",
    "用户",
    "内容",
    "角度",
    "研究",
    "主题",
    "目标",
    "少写",
    "清单",
    "设定",
    "变化",
    "角色",
    "关于",
    "以及",
    "或者",
    "一个",
    "我们",
    "他们",
    "什么",
    "怎么",
    "是否",
    "可以",
    "需要",
    "进行",
    "通过",
}


_FOCUS_INSTR_RE = re.compile(
    r"^(不要|别把|勿|禁止|少写|证据|未能|无法|只要|必须|应当)"
)
# 嵌在长短语里时仍应丢掉的过泛短词（避免「蓝色」误伤）；专名短词如「超蓝」要保留
_FOCUS_GENERIC_SHORT = {
    "蓝色",
    "形态",
    "讨论",
    "相关",
    "补充",
    "设定",
    "角色",
    "变化",
    "清单",
    "粉丝",
    "争议",
    "共鸣",
    "表现",
    "角度",
    "内容",
    "成长",
    "去留",
}


def _extract_focus_terms(*texts: str) -> List[str]:
    """
    从研究意图（主题/目标/角度）抽取专题词。
    不把用户反馈指令句当专题词来源（反馈只走 strict_topical 检测）。

    去重时保留 2–4 字专名锚点：否则「补充超蓝相关讨论」会吞掉「超蓝」，
    导致标题命中失败、附带提及丢弃闸门不触发。
    """
    blob = " ".join(t for t in texts if (t or "").strip())
    if not blob:
        return []
    terms: List[str] = []
    # 拉丁缩写 / 专名
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9\- ]{1,24}", blob):
        t = m.group(0).strip()
        if len(t) >= 2 and t.lower() not in {"vs", "or", "and", "the"}:
            terms.append(t)
    # 连续汉字 2–8 字
    for m in re.finditer(r"[\u4e00-\u9fff]{2,8}", blob):
        t = m.group(0)
        if t in _FOCUS_SKIP or t in _FOCUS_GENERIC_SHORT:
            continue
        if _FOCUS_INSTR_RE.search(t):
            continue
        if any(ch in t for ch in "的了吗呢啊吧么"):
            continue
        terms.append(t)
    long_first = sorted(set(terms), key=lambda x: (-len(x), x))
    uniq: List[str] = []
    for t in long_first:
        if any(t != u and t in u for u in uniq):
            continue
        uniq.append(t)
    # 滑动窗口抽出嵌在长短语中的 2–4 字专名；要求在意图全文中出现 ≥2 次，
    # 避免「充超/蓝相」一类切分噪声，同时保住跨字段重复的「超蓝」。
    win_freq: Counter = Counter()
    blob_chars = "".join(ch for ch in blob if "\u4e00" <= ch <= "\u9fff")
    for i in range(len(blob_chars)):
        for length in (2, 3, 4):
            if i + length > len(blob_chars):
                break
            win_freq[blob_chars[i : i + length]] += 1
    anchors: List[str] = []
    for u in list(uniq):
        chars = [ch for ch in u if "\u4e00" <= ch <= "\u9fff"]
        if len(chars) < 2:
            continue
        s = "".join(chars)
        for i in range(len(s)):
            for length in (2, 3, 4):
                if i + length > len(s):
                    break
                t = s[i : i + length]
                if (
                    win_freq.get(t, 0) < 2
                    or t in _FOCUS_SKIP
                    or t in _FOCUS_GENERIC_SHORT
                    or _FOCUS_INSTR_RE.search(t)
                    or t in uniq
                    or t in anchors
                ):
                    continue
                anchors.append(t)
    for t in anchors:
        uniq.append(t)
    return uniq[:16]


def _has_universal_claim(*texts: str) -> bool:
    blob = " ".join(t or "" for t in texts)
    return bool(_UNIVERSAL_CLAIM_RE.search(blob))


def _feedback_wants_strict_topical(feedback: str) -> bool:
    return bool(_FEEDBACK_STRICT_TOPICAL_RE.search(feedback or ""))


def _mentions(text: str, term: str) -> bool:
    if not text or not term:
        return False
    if term.isascii():
        return term.lower() in text.lower()
    return term in text


def _is_raw_evidence_kind(kind: str) -> bool:
    """comment/body 为原始材料；snapshot 为派生摘要，不是独立来源。"""
    return (kind or "").strip().lower() in ("comment", "body")


def _evidence_directness(ev: EvidenceRef, focus_terms: Sequence[str]) -> str:
    """
    相对专题词：direct | incidental | none。
    focus_terms 为空时不做专题压制（返回 direct，避免误伤无明确专题词的职场/阅读案例）。

    snapshot 是派生摘要：在专题压力下最多 incidental，不能因文中出现
    「争议/分歧/普遍」等词自行升为 direct。

    原始 comment/body：
    1) 极短一句带过 → incidental（若笔记标题本身已在讨论该专题则可 direct）；
    2) 「和/、/与/跟」并列点名（如「桃红和超蓝有多帅」）→ incidental；
    3) 其余命中 → direct。
    """
    if not focus_terms:
        return "direct"
    text = (ev.text or "").strip()
    if not text:
        return "none"
    hits = [t for t in focus_terms if _mentions(text, t)]
    if not hits:
        return "none"

    # 派生摘要：不得凭概括措辞升为独立直接证据
    if not _is_raw_evidence_kind(ev.kind or ""):
        return "incidental"

    note_on_topic = any(
        _mentions(ev.note_title or "", t) for t in focus_terms
    )
    # 极短附带提问/提及；笔记标题已对准专题时，短评可算 direct
    if len(text) <= 28:
        return "direct" if note_on_topic else "incidental"

    primary = max(hits, key=len)
    # 并列枚举中的顺带点名（…和超蓝…），不算正文在讨论该专题
    if text.count(primary) <= 1:
        idx = text.find(primary)
        if idx > 8:
            prev = text[idx - 1]
            if prev in ("和", "、", "与", "跟", "及"):
                return "incidental"
    return "direct"


def _partition_topical_evidence(
    evs: Sequence[EvidenceRef],
    focus_terms: Sequence[str],
) -> Tuple[List[EvidenceRef], List[EvidenceRef]]:
    """
    拆成 raw_direct（仅 comment/body）与 incidental（含 snapshot 派生命中）。
    同一 note_id 上 snapshot 不与 raw 叠加成多个独立 direct 来源。
    """
    raw_direct: List[EvidenceRef] = []
    incidental: List[EvidenceRef] = []
    for e in evs:
        d = _evidence_directness(e, focus_terms)
        if _is_raw_evidence_kind(e.kind or ""):
            if d == "direct":
                raw_direct.append(e)
            elif d == "incidental":
                incidental.append(e)
        elif d != "none":
            # snapshot 等派生：计入附带，永不进 raw_direct
            incidental.append(e)
    return raw_direct, incidental


def score_evidence_strength(
    opp: ContentOpportunity,
    *,
    focus_terms: Optional[Sequence[str]] = None,
) -> str:
    """
    按证据对「机会标题所主张范围」的实际支撑能力分级。
    - strong：至少 2 个独立 note_id 上的 raw 直接证据，且非泛化断言。
    - 单条 raw 直接证据可支持有限陈述（medium），不能自动 strong。
    - snapshot 不单独抬升强度；同帖 comment+snapshot 不重复计来源。
    - 标题专题化但仅有附带/派生证据 → weak。
    - 「多数人/普遍认为」类措辞 → 不得 strong。
    """
    evs = [e for e in (opp.evidence or []) if (e.text or "").strip()]
    if not evs:
        return "weak"

    focus = list(focus_terms or [])
    title_focus = [t for t in focus if _mentions(opp.title or "", t)]
    terms = title_focus or focus

    raw_direct, incidental = _partition_topical_evidence(evs, terms)

    # 标题在推专题，但没有任何原始直接证据
    if title_focus and not raw_direct:
        return "weak"

    # 独立来源：按 note_id 去重（同帖多条 raw 仍算 1 源）
    direct_note_ids = {e.note_id for e in raw_direct if (e.note_id or "").strip()}
    n_direct = len(raw_direct)
    n_direct_notes = len(direct_note_ids)

    blob_claim = f"{opp.title or ''} {opp.audience_need or ''} {opp.novelty or ''}"
    if _has_universal_claim(blob_claim):
        # 概括性结论需要多笔记直接证据，且仍不得标 strong
        if n_direct_notes >= 2 and n_direct >= 2:
            return "medium"
        return "weak"

    # strong：多笔记 + 多条 raw 直接证据
    if n_direct_notes >= 2 and n_direct >= 2:
        return "strong"

    if n_direct >= 1:
        # 单来源明确陈述 → medium（有限范围）；极短单句 → weak
        longest = max(len(e.text or "") for e in raw_direct)
        return "medium" if longest >= 36 or n_direct >= 2 else "weak"

    if incidental:
        return "weak"

    # 无专题词压力：按覆盖度给 medium；同帖多 kind 仍按 1 个 note 计
    note_ids = {e.note_id for e in evs if (e.note_id or "").strip()}
    raw_n = sum(1 for e in evs if _is_raw_evidence_kind(e.kind or ""))
    if len(note_ids) >= 2 and raw_n >= 2:
        return "medium"
    if raw_n >= 1 and len(evs) >= 1:
        longest = max(len(e.text or "") for e in evs if _is_raw_evidence_kind(e.kind or ""))
        return "medium" if longest >= 36 else "weak"
    return "weak"


def opportunity_to_public_dict(opp: ContentOpportunity, *, index: int) -> Dict[str, Any]:
    return {
        "index": index,
        "title": opp.title,
        "audience_need": opp.audience_need,
        "novelty": opp.novelty,
        "limitations": opp.limitations,
        "claim_type": opp.claim_type,
        "evidence_strength": opp.evidence_strength,
        "evidence": [asdict(e) for e in opp.evidence],
    }


def format_selected_opportunity_block(opp: Union[Dict[str, Any], ContentOpportunity]) -> str:
    """仅格式化用户选中的一条机会，供 task_context 注入。"""
    if isinstance(opp, ContentOpportunity):
        data = opportunity_to_public_dict(opp, index=0)
    else:
        data = dict(opp or {})
    title = str(data.get("title") or "").strip()
    if not title:
        return ""
    claim = str(data.get("claim_type") or "interpretation")
    strength = str(data.get("evidence_strength") or "medium")
    lines = [
        "【用户选中的内容机会】",
        f"机会（{claim}，证据强度={strength}）：{title[:100]}",
    ]
    need = str(data.get("audience_need") or "").strip()
    if need:
        lines.append(f"受众需求：{need[:160]}")
    novelty = str(data.get("novelty") or "").strip()
    if novelty:
        lines.append(f"相对已有内容的新增价值：{novelty[:140]}")
    lim = str(data.get("limitations") or "").strip()
    if lim:
        lines.append(f"证据局限：{lim[:140]}")
    lines.append(
        "说明：仅本条为用户确认的切入角度；勿混入其它未选项。"
        " claim_type=observed_fact 才可当直接观察；interpretation/hypothesis 须留有余地。"
        " 互动量不作因果依据。"
    )
    evidence = data.get("evidence") or []
    if evidence:
        lines.append("可回溯证据：")
        for e in evidence[:4]:
            if not isinstance(e, dict):
                continue
            text = str(e.get("text") or "").strip()
            if not text:
                continue
            nt = str(e.get("note_title") or e.get("note_id") or "")[:18]
            kind = str(e.get("kind") or "comment")
            lines.append(f"- [{nt}|{kind}] {text[:120]}")
    return "\n".join(lines)


# ── S7：研究发现上下文块 ────────────────────────────────────────────────
#
# ⚠️ 与 `format_selected_opportunity_block()` **并列**、互不覆盖：
#   · 机会块 = 用户确认的**创作方向**（写什么角度）
#   · 本块   = 用户确认采用的**研究结论与证据依据**（凭什么这么说）
#
# 上下文预算（与既有机会块同基准）：
#   · 每个 Finding 证据总数最多 4 条
#   · 有反例时：支持 ≤3 条 + 反例 ≤1 条（**反例必须保位**）
#   · 无反例时：支持 ≤4 条
#   · 单条摘录最多 120 字
#
# ⚠️ 保存阶段（Handoff）**不截断**；截断只发生在这里。

#: 单条证据摘录进入 Writer 上下文的最大字数
RESEARCH_EVIDENCE_EXCERPT_LIMIT = 120
#: 每个 Finding 进入 Writer 上下文的证据总数上限
RESEARCH_EVIDENCE_TOTAL_LIMIT = 4
#: 有反例时，支持证据的条数上限（**给反例留出位置**）
RESEARCH_SUPPORTING_LIMIT_WITH_COUNTER = 3
#: 反例的条数上限
RESEARCH_COUNTER_LIMIT = 1

#: `kind` 的中文语义说明 —— 防止把解释性发现写成已证实事实
_RESEARCH_KIND_LABELS = {
    "fact": "可核验事实",
    "observation": "观察",
    "hypothesis": "假设",
}

#: `evidence_strength` 的中文语义说明
_RESEARCH_STRENGTH_LABELS = {
    "strong": "强",
    "medium": "中",
    "weak": "弱",
}


def _research_evidence_lines(
    evidences: Sequence[Any],
    limit: int,
) -> List[str]:
    """把证据列表格式化为若干行（最多 `limit` 条，每条 120 字）。"""
    out: List[str] = []
    for e in list(evidences or [])[: max(0, limit)]:
        if isinstance(e, dict):
            data = e
        else:
            model_dump = getattr(e, "model_dump", None)
            if not callable(model_dump):
                continue
            data = model_dump(mode="json")
        excerpt = str(data.get("excerpt") or "").strip()
        if not excerpt:
            continue
        # ⚠️ `note_title` **不存在**于 ResearchEvidenceRef —— 只用 note_id
        note_id = str(data.get("note_id") or "")[:8]
        kind = str(data.get("kind") or "")
        out.append(f"- [{note_id}|{kind}] {excerpt[:RESEARCH_EVIDENCE_EXCERPT_LIMIT]}")
    return out


def format_research_findings_block(snapshot: Any) -> str:
    """把用户选定的研究发现格式化为 Writer 上下文块。

    ## 与机会块的关系
    本块**不替代** `format_selected_opportunity_block()` ——
    两者分别表达「创作方向」与「研究依据」，在 `task_context` 中并列存在。

    ## 预算
    每个 Finding 最多 4 条证据；有反例时支持 ≤3 + 反例 ≤1（反例必须保位）；
    单条摘录最多 120 字。**反例不能被支持证据挤掉。**

    ## 追溯字段
    `evidence_id` / `verified` / `source` / `comment_id` **不暴露给模型**
    （只保存在 Handoff 里供追溯）。

    ## 空输入
    返回空串 ⇒ `merge_writing_context_blocks()` 自动跳过 ⇒ 行为与改动前一致。
    """
    if snapshot is None:
        return ""
    model_dump = getattr(snapshot, "model_dump", None)
    if callable(model_dump):
        data = model_dump(mode="json")
    elif isinstance(snapshot, dict):
        data = dict(snapshot)
    else:
        return ""

    findings = data.get("findings") or []
    if not findings:
        return ""

    notes = data.get("selection_notes") or {}
    if not isinstance(notes, dict):
        notes = {}

    lines = [
        "【用户选定的研究发现】",
        "以下是你已确认采用的研究结论与证据依据。请在正文中准确体现这些结论，"
        "不得超出证据范围；若有反例/不同观点，须在文中体现应有的余地。",
    ]
    for idx, f in enumerate(findings):
        if not isinstance(f, dict):
            continue
        title = str(f.get("title") or "").strip()
        finding_text = str(f.get("finding") or "").strip()
        if not (title or finding_text):
            continue

        lines.append("")
        lines.append(f"发现 {idx + 1}：{title}" if title else f"发现 {idx + 1}：")
        if finding_text:
            lines.append(f"结论：{finding_text}")
        why = str(f.get("why") or "").strip()
        if why:
            lines.append(f"依据：{why}")

        # ⚠️ 研究语义字段 —— 防止把解释性发现写成已证实客观事实
        kind = str(f.get("kind") or "").strip()
        if kind:
            lines.append(
                f"性质：{_RESEARCH_KIND_LABELS.get(kind, kind)}"
            )
        strength = str(f.get("evidence_strength") or "").strip()
        if strength:
            lines.append(
                f"证据强度：{_RESEARCH_STRENGTH_LABELS.get(strength, strength)}"
            )
        confidence = str(f.get("confidence_phrase") or "").strip()
        if confidence:
            lines.append(f"置信表述：{confidence}")

        supporting = f.get("supporting_evidence") or []
        counter = f.get("counter_evidence") or []
        # ⚠️ 有反例时给反例留位置（支持 ≤3 + 反例 ≤1）；无反例时支持 ≤4
        support_limit = (
            RESEARCH_SUPPORTING_LIMIT_WITH_COUNTER
            if counter
            else RESEARCH_EVIDENCE_TOTAL_LIMIT
        )
        support_lines = _research_evidence_lines(supporting, support_limit)
        if support_lines:
            lines.append("支持证据：")
            lines.extend(support_lines)
        counter_lines = _research_evidence_lines(counter, RESEARCH_COUNTER_LIMIT)
        if counter_lines:
            lines.append("不同观点 / 反例：")
            lines.extend(counter_lines)

        limitations = str(f.get("limitations") or "").strip()
        if limitations:
            lines.append(f"研究局限：{limitations}")
        scope_hint = str(f.get("scope_hint") or "").strip()
        if scope_hint:
            lines.append(f"研究范围：{scope_hint}")

        note = str(notes.get(str(f.get("finding_id") or "")) or "").strip()
        if note:
            lines.append(f"用户补充说明：{note}")

    if len(lines) <= 3:
        # 只有头部说明、没有实际发现 ⇒ 不注入
        return ""
    return "\n".join(lines)


def _apply_evidence_value_filter(
    opps: List[ContentOpportunity],
    *,
    pack: OpportunityPack,
    value_by_id: Dict[str, str],
    unrated: int = 0,
) -> List[ContentOpportunity]:
    """M11：按 evidence_id→value 裁剪片段；全 none 的笔记自然无剩余摘录。

    - none → 移除该条
    - supporting / direct → 保留
    - 未回传 ID → 默认 direct（不擅自删）
    - supporting 不改写单条性质；但「仅 supporting」的候选不得标 observed_fact
    """
    if unrated > 0:
        pack.limitations.append(f"有 {unrated} 条证据未获得价值判断（按 direct 保留）")

    out: List[ContentOpportunity] = []
    removed_frags = 0
    dropped_empty = 0
    for o in opps:
        kept_ev: List[EvidenceRef] = []
        values: List[str] = []
        for e in o.evidence:
            eid = (e.evidence_id or "").strip()
            if eid and eid in value_by_id:
                val = value_by_id[eid]
            else:
                val = "direct"
            if val == "none":
                removed_frags += 1
                continue
            if val not in ("direct", "supporting"):
                val = "direct"
            values.append(val)
            kept_ev.append(e)
        o.evidence = kept_ev
        if not kept_ev:
            dropped_empty += 1
            continue
        # 仅 supporting：不得把候选升格为 observed_fact（与 claim_type 独立，只约束候选整体）
        if o.claim_type == "observed_fact" and values and all(v == "supporting" for v in values):
            o.claim_type = "interpretation"
            lim_extra = "证据均为辅助支撑，未升格为 observed_fact"
            if lim_extra not in (o.limitations or ""):
                o.limitations = ((o.limitations or "") + "；" + lim_extra).strip("；")[:160]
        out.append(o)

    if removed_frags:
        pack.degraded.append(f"m11_removed_none_evidence:{removed_frags}")
    if dropped_empty:
        pack.degraded.append(f"m11_dropped_empty_after_value:{dropped_empty}")
        pack.limitations.append(
            f"已按任务相关性移除 {dropped_empty} 个无剩余有效证据的候选"
        )
    return out


def _finalize_opportunities(
    opps: List[ContentOpportunity],
    *,
    pack: OpportunityPack,
    focus_terms: Optional[Sequence[str]] = None,
    user_feedback: str = "",
    evidence_value_by_id: Optional[Dict[str, str]] = None,
    evidence_value_unrated: int = 0,
) -> List[ContentOpportunity]:
    """
    过滤无证据项；校准 evidence_strength / claim_type；
    对「附带提及撑专题」与泛化断言做降级；严格反馈下可丢弃过度专题化候选。
    M11：先按 evidence_value 裁剪片段，再走既有强度/专题规则。
    """
    if evidence_value_by_id is not None:
        opps = _apply_evidence_value_filter(
            opps,
            pack=pack,
            value_by_id=evidence_value_by_id,
            unrated=evidence_value_unrated,
        )

    kept: List[ContentOpportunity] = []
    dropped = 0
    dropped_over_topic = 0
    focus = list(focus_terms or [])
    strict_fb = _feedback_wants_strict_topical(user_feedback)

    for o in opps:
        o.evidence = [e for e in o.evidence if (e.text or "").strip()]
        if not o.evidence or not (o.title or "").strip():
            dropped += 1
            continue

        title_focus = [t for t in focus if _mentions(o.title or "", t)]
        raw_direct, incidental = _partition_topical_evidence(
            o.evidence, title_focus or focus
        )
        direct_n = len(raw_direct)
        incidental_n = len(incidental)

        # 反馈要求勿把偶然提及当专题：标题推专题但无 raw 直接证据
        # （仅有附带评论 / 仅有 snapshot 派生摘要）→ 丢弃，不只改免责声明
        if strict_fb and title_focus and direct_n == 0 and incidental_n > 0:
            dropped_over_topic += 1
            dropped += 1
            continue

        strength = score_evidence_strength(o, focus_terms=focus)
        o.evidence_strength = strength

        claim_blob = f"{o.title} {o.audience_need} {o.novelty}"
        if _has_universal_claim(claim_blob):
            if o.claim_type == "observed_fact":
                o.claim_type = "hypothesis"
            if strength == "strong":
                strength = "medium"
                o.evidence_strength = strength
            lim_extra = "存在概括性措辞，已限制结论范围"
            if lim_extra not in (o.limitations or ""):
                o.limitations = ((o.limitations or "") + "；" + lim_extra).strip("；")[
                    :160
                ]

        # 标题专题化但仅有附带/派生证据：强制 hypothesis + 写明不足
        if title_focus and direct_n == 0:
            o.claim_type = "hypothesis"
            o.evidence_strength = "weak"
            strength = "weak"
            lim_extra = "现有材料对专题仅为附带提及，不足以支撑充分验证"
            if lim_extra not in (o.limitations or ""):
                o.limitations = ((o.limitations or "") + "；" + lim_extra).strip("；")[
                    :160
                ]

        if strength == "weak" and o.claim_type == "observed_fact":
            o.claim_type = "hypothesis"
            lim_extra = "证据偏少，已降为 hypothesis"
            if lim_extra not in (o.limitations or ""):
                o.limitations = ((o.limitations or "") + "；" + lim_extra).strip("；")[
                    :160
                ]

        # limitations 已承认不足时，禁止仍标 strong
        if strength == "strong" and any(
            k in (o.limitations or "")
            for k in ("无法支持", "不足以", "极少", "仅一句", "仅一条", "样本小", "附带")
        ):
            o.evidence_strength = "medium"
            strength = "medium"
            pack.degraded.append("capped_strong_vs_limitations")

        if strength == "weak" and len(o.evidence) < 1:
            dropped += 1
            continue
        kept.append(o)

    if dropped_over_topic:
        pack.degraded.append(f"dropped_incidental_topical:{dropped_over_topic}")
        pack.limitations.append(
            "已按反馈丢弃「仅凭附带提及支撑专题」的候选；现有材料不足以开该专题充分验证"
        )
    if dropped:
        pack.degraded.append(f"dropped_weak_or_empty:{dropped}")
    return kept[:MAX_OPPORTUNITIES]


def _comment_texts(raw: Sequence[Any]) -> List[str]:
    out: List[str] = []
    for c in raw or []:
        if isinstance(c, str):
            t = c.strip()
        elif isinstance(c, dict):
            t = str(c.get("text") or c.get("content") or "").strip()
        else:
            t = str(c).strip()
        if t:
            out.append(t)
    return out


def _claims_from_analysis(analysis: Optional[NoteBodyAnalysis]) -> List[Dict[str, Any]]:
    if analysis is None:
        return []
    out: List[Dict[str, Any]] = []
    for c in analysis.claims or []:
        excerpt = ""
        for e in c.evidence or []:
            if getattr(e, "excerpt", None):
                excerpt = str(e.excerpt)
                break
        out.append(
            {
                "claim_type": c.claim_type,
                "text": c.text,
                "excerpt": excerpt,
                "verification": c.verification,
                "is_core_claim": bool(c.is_core_claim),
            }
        )
    return out


def gather_note_evidence(
    notes: Sequence[NoteItem],
    *,
    max_notes: int = MAX_NOTES,
    body_analyze_fn: Optional[Callable[..., NoteBodyAnalysis]] = None,
    persist: bool = False,
) -> Dict[str, Any]:
    """收集跨笔记证据；可选触发正文分析（M9，共用 resolve_body_analysis 缓存）。"""
    rows: List[Dict[str, Any]] = []
    facts: List[str] = []
    limitations: List[str] = []
    used: List[str] = []
    degraded: List[str] = []
    analysis_tasks = 0

    for note in list(notes)[:max_notes]:
        nid = _resolve_note_id(note) or extract_note_id(note.url or "", fallback="")
        title = (note.title or "").strip() or "（无标题）"
        body = (note.content or "").strip()
        snap = None
        comments: List[str] = []
        metrics: Dict[str, Any] = {
            "likes": note.likes,
            "favorites": note.favorites,
            "comments": note.comments,
        }
        analysis: Optional[NoteBodyAnalysis] = None
        bundle = None
        if nid and nid != "unknown":
            bundle = load_bundle(nid)
            if bundle:
                used.append(nid)
                title = (bundle.title or title).strip() or title
                if (bundle.raw_content or "").strip():
                    body = bundle.raw_content.strip()
                snap = bundle.comment_snapshot
                comments = _comment_texts(bundle.comments_raw)[:MAX_COMMENTS_PER_NOTE]
                if bundle.meta_metrics:
                    metrics = {
                        "likes": bundle.meta_metrics.likes,
                        "favorites": bundle.meta_metrics.collects,
                        "comments": bundle.meta_metrics.comments,
                    }
                if body_analyze_fn is not None:
                    analysis_tasks += 1
                    analysis = resolve_body_analysis(
                        bundle,
                        body_analyze_fn=body_analyze_fn,
                        persist=persist,
                        degraded=degraded,
                    )
                    if analysis is not None:
                        hard = [
                            d
                            for d in (analysis.degraded or [])
                            if d
                            in (
                                "no_body",
                                "llm_fail",
                                "no_verified_evidence",
                                "body_segmented_partial_fail",
                            )
                        ]
                        if hard:
                            limitations.append(
                                f"该篇正文分析失败：{title[:16]}（{','.join(hard)}）"
                            )
                        elif not (analysis.claims or []):
                            limitations.append(f"该篇无可定位原文证据：{title[:16]}")
                        soft_drop = [
                            d
                            for d in (analysis.degraded or [])
                            if d == "dropped_unverified_claims"
                        ]
                        if soft_drop:
                            limitations.append(
                                f"{title[:16]} 丢弃了未验证 claim（保留其余）"
                            )
            else:
                limitations.append(f"无 Bundle：{nid}")
        else:
            limitations.append(f"无法解析 note_id：{title[:20]}")

        snap_d: Dict[str, Any] = {}
        if snap is not None:
            snap_d = {
                "discussion_topic": snap.discussion_topic,
                "consensus": snap.consensus,
                "controversy": snap.controversy,
                "audience_dislikes": snap.audience_dislikes,
                "core_viewpoints": list(snap.core_viewpoints or [])[:4],
                "golden_quotes": list(snap.golden_quotes or [])[:3],
            }
            if snap.discussion_topic:
                facts.append(f"[{title[:16]}] 讨论焦点：{snap.discussion_topic[:80]}")
            if snap.controversy:
                facts.append(f"[{title[:16]}] 争议：{snap.controversy[:80]}")
        elif comments:
            facts.append(f"[{title[:16]}] 有 {len(comments)} 条原始评论（无 snapshot）")
            limitations.append(f"{title[:16]} 无 comment_snapshot，仅用原始评论摘录")

        claims = _claims_from_analysis(analysis)
        rows.append(
            {
                "note_id": nid or "unlinked",
                "title": title,
                "body_excerpt": body[:220],
                "claims": claims,
                "metrics": metrics,
                "snapshot": snap_d,
                "comment_samples": comments[:MAX_COMMENTS_PER_NOTE],
            }
        )

    if len(rows) < 2:
        limitations.append("可用笔记少于 2 条，跨笔记归纳证据偏弱")
    return {
        "notes": rows,
        "observed_facts": facts[:12],
        "limitations": limitations,
        "note_ids_used": used,
        "degraded": degraded,
        "analysis_tasks": analysis_tasks,
    }


def _evidence_json_len(evidence: Dict[str, Any]) -> int:
    return len(json.dumps(evidence, ensure_ascii=False))


def _build_evidence_catalog(evidence: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """从 notes 行抽出候选摘录，分配本次调用内临时 evidence_id（E1…）。

    返回 id→条目 映射；同时写入 evidence["evidence_catalog"] 供 Prompt 引用。
    """
    catalog: List[Dict[str, Any]] = []
    by_id: Dict[str, Dict[str, Any]] = {}
    idx = 0
    for row in evidence.get("notes") or []:
        if not isinstance(row, dict):
            continue
        nid = str(row.get("note_id") or "")
        title = str(row.get("title") or "")
        # claims
        for c in row.get("claims") or []:
            if not isinstance(c, dict):
                continue
            text = str(c.get("text") or c.get("excerpt") or "").strip()
            if not text:
                continue
            idx += 1
            eid = f"E{idx}"
            item = {
                "evidence_id": eid,
                "note_id": nid,
                "note_title": title,
                "kind": "body",
                "text": text[:160],
            }
            catalog.append(item)
            by_id[eid] = item
        # body_excerpt（无 claims 时仍可作候选）
        body_ex = str(row.get("body_excerpt") or "").strip()
        if body_ex and not (row.get("claims") or []):
            idx += 1
            eid = f"E{idx}"
            item = {
                "evidence_id": eid,
                "note_id": nid,
                "note_title": title,
                "kind": "body",
                "text": body_ex[:160],
            }
            catalog.append(item)
            by_id[eid] = item
        # comments
        for sample in row.get("comment_samples") or []:
            text = str(sample or "").strip()
            if not text:
                continue
            idx += 1
            eid = f"E{idx}"
            item = {
                "evidence_id": eid,
                "note_id": nid,
                "note_title": title,
                "kind": "comment",
                "text": text[:160],
            }
            catalog.append(item)
            by_id[eid] = item
        # snapshot golden_quotes / controversy
        snap = row.get("snapshot") or {}
        if isinstance(snap, dict):
            for gq in snap.get("golden_quotes") or []:
                text = str(gq or "").strip()
                if not text:
                    continue
                idx += 1
                eid = f"E{idx}"
                item = {
                    "evidence_id": eid,
                    "note_id": nid,
                    "note_title": title,
                    "kind": "snapshot",
                    "text": text[:160],
                }
                catalog.append(item)
                by_id[eid] = item
            for key, kind in (("controversy", "snapshot"), ("discussion_topic", "snapshot")):
                text = str(snap.get(key) or "").strip()
                if not text:
                    continue
                idx += 1
                eid = f"E{idx}"
                item = {
                    "evidence_id": eid,
                    "note_id": nid,
                    "note_title": title,
                    "kind": kind,
                    "text": text[:160],
                }
                catalog.append(item)
                by_id[eid] = item

    evidence["evidence_catalog"] = catalog
    return by_id


def _parse_evidence_value_map(
    parsed: Optional[Dict[str, Any]],
    *,
    known_ids: Sequence[str],
) -> Tuple[Dict[str, str], int]:
    """解析 LLM 的 evidence_value[] → id→value；返回 (map, unrated_count)。"""
    known = set(known_ids)
    by_id: Dict[str, str] = {}
    if parsed and isinstance(parsed.get("evidence_value"), list):
        for row in parsed["evidence_value"]:
            if not isinstance(row, dict):
                continue
            eid = str(row.get("evidence_id") or "").strip()
            val = str(row.get("value") or "").strip().lower()
            if not eid or eid not in known:
                continue
            if val not in ("direct", "supporting", "none"):
                continue
            by_id[eid] = val
    unrated = len([i for i in known if i not in by_id])
    return by_id, unrated


def _fit_evidence_budget(
    evidence: Dict[str, Any],
    *,
    budget: int = EVIDENCE_INPUT_BUDGET,
) -> Dict[str, Any]:
    """结构化裁剪证据到预算内；保证 JSON 合法；显式记录省略内容。

    预算只作用于选题材料输入（EVIDENCE_INPUT_BUDGET），不改动全局
    MAX_EVIDENCE_CHARS。裁剪阶梯见方案 §4.3.3。
    """
    ev = deepcopy(evidence)
    omitted = {
        "reason": "evidence_budget_exhausted",
        "dropped_claims": 0,
        "dropped_notes": 0,
        "excerpt_truncated": 0,
        "note": "以下材料因预算上限未进入本次选题输入",
    }
    notes: List[Dict[str, Any]] = list(ev.get("notes") or [])

    def _len() -> int:
        return _evidence_json_len(ev)

    if _len() <= budget:
        return ev

    # 1) claim.excerpt ≤ 60
    for row in notes:
        for c in row.get("claims") or []:
            ex = str(c.get("excerpt") or "")
            if len(ex) > _CLAIM_EXCERPT_MAX:
                c["excerpt"] = ex[:_CLAIM_EXCERPT_MAX]
                c["excerpt_truncated"] = True
                omitted["excerpt_truncated"] += 1
    if _len() <= budget:
        if omitted["excerpt_truncated"]:
            ev["_omitted"] = omitted
            lim = list(ev.get("limitations") or [])
            lim.append("evidence 预算裁剪：已截短部分 claim.excerpt")
            ev["limitations"] = lim
        return ev

    # 2) 有 claims 的笔记 → body_excerpt 置空
    for row in notes:
        if row.get("claims"):
            row["body_excerpt"] = ""
    if _len() <= budget:
        ev["_omitted"] = omitted
        lim = list(ev.get("limitations") or [])
        lim.append("evidence 预算裁剪：有 claims 的笔记已省略 body_excerpt")
        ev["limitations"] = lim
        return ev

    # 3) comment_samples 8 → 3
    for row in notes:
        samples = list(row.get("comment_samples") or [])
        if len(samples) > 3:
            row["comment_samples"] = samples[:3]
    if _len() <= budget:
        ev["_omitted"] = omitted
        lim = list(ev.get("limitations") or [])
        lim.append("evidence 预算裁剪：评论样本已减至每篇 3 条")
        ev["limitations"] = lim
        return ev

    # 4) snapshot 只保留 golden_quotes
    for row in notes:
        snap = row.get("snapshot") or {}
        if isinstance(snap, dict) and snap:
            gq = list(snap.get("golden_quotes") or [])[:3]
            row["snapshot"] = {"golden_quotes": gq} if gq else {}
    if _len() <= budget:
        ev["_omitted"] = omitted
        lim = list(ev.get("limitations") or [])
        lim.append("evidence 预算裁剪：snapshot 仅保留 golden_quotes")
        ev["limitations"] = lim
        return ev

    # 5) 去掉 verification 冗余；再从尾部丢非 core claim
    for row in notes:
        for c in row.get("claims") or []:
            c.pop("verification", None)
    if _len() <= budget:
        ev["_omitted"] = omitted
        return ev

    changed = True
    while _len() > budget and changed:
        changed = False
        for row in reversed(notes):
            claims = list(row.get("claims") or [])
            # 先丢非 core
            for i in range(len(claims) - 1, -1, -1):
                if not claims[i].get("is_core_claim"):
                    claims.pop(i)
                    omitted["dropped_claims"] += 1
                    row["claims"] = claims
                    changed = True
                    break
            if changed:
                break
            if claims:
                claims.pop()
                omitted["dropped_claims"] += 1
                row["claims"] = claims
                changed = True
                break

    if _len() <= budget:
        ev["_omitted"] = omitted
        lim = list(ev.get("limitations") or [])
        lim.append(
            f"evidence 预算裁剪：移除 {omitted['dropped_claims']} 条 claim"
        )
        ev["limitations"] = lim
        return ev

    # 6) 整篇移除（显式，非静默）—— 从尾部开始
    while _len() > budget and notes:
        dropped = notes.pop()
        omitted["dropped_notes"] += 1
        ev["notes"] = notes
        title = str((dropped or {}).get("title") or "")[:16]
        lim = list(ev.get("limitations") or [])
        lim.append(f"因证据预算省略整篇：{title or dropped.get('note_id')}")
        ev["limitations"] = lim

    ev["_omitted"] = omitted
    return ev


def _load_opp_prompt() -> str:
    return Path("app/prompts/content_opportunity_prompt.txt").read_text(encoding="utf-8")


def _build_llm() -> ChatOpenAI:
    kwargs = {
        "model": settings.openai_model,
        "temperature": 0.55,
        "api_key": settings.openai_api_key,
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)


def _parse_opp_json(text: str) -> Dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    return json.loads(raw)


def _deterministic_fallback(evidence: Dict[str, Any]) -> List[ContentOpportunity]:
    """
    旧 Preview/机会卡硬编码兜底已下线。
    保留函数签名供历史调用兼容；始终返回空列表，不编造无产品依据的选题卡。
    Direct insights 对空 opportunities 已有 gaps 文案处理。
    """
    _ = evidence
    return []


def format_opportunities_block(pack: OpportunityPack) -> str:
    if not pack.opportunities and not pack.observed_facts:
        return ""
    lines = ["【跨笔记内容机会（实验）】"]
    lines.append(
        "说明：下列机会供选题参考；observed_fact=直接观察，interpretation=解释，"
        "hypothesis=待验证。互动量不作因果依据。"
    )
    if pack.observed_facts:
        lines.append("直接观察：")
        for f in pack.observed_facts[:6]:
            lines.append(f"- {f}")
    for i, o in enumerate(pack.opportunities[:MAX_OPPORTUNITIES], 1):
        lines.append(f"{i}. 机会（{o.claim_type}）：{o.title}")
        lines.append(f"   受众需求：{o.audience_need}")
        if o.novelty:
            lines.append(f"   新增价值：{o.novelty}")
        if o.limitations:
            lines.append(f"   局限：{o.limitations}")
        if o.evidence:
            lines.append("   证据：")
            for e in o.evidence[:3]:
                lines.append(f"   - [{e.note_title[:18]}|{e.kind}] {e.text[:100]}")
    if pack.limitations:
        lines.append("整体局限：")
        for x in pack.limitations[:4]:
            lines.append(f"- {x}")
    return "\n".join(lines)


def build_content_opportunities(
    notes: Sequence[NoteItem],
    *,
    account_profile: Optional[Dict[str, Any]] = None,
    research_subject: str = "",
    task_goal: str = "",
    content_angle: str = "",
    creation_goal: str = "",
    research_request: str = "",
    user_feedback: str = "",
    history_feedback_block: str = "",
    conversation_context: str = "",
    allow_fictional_experience: bool = True,
    use_llm: bool = True,
    max_opportunities: int = MAX_OPPORTUNITIES,
    body_analyze_fn: Optional[Callable[..., NoteBodyAnalysis]] = None,
    persist: bool = False,
) -> OpportunityPack:
    pack = OpportunityPack()
    if not notes:
        pack.degraded.append("empty_notes")
        return pack

    evidence = gather_note_evidence(
        notes,
        body_analyze_fn=body_analyze_fn,
        persist=persist,
    )
    pack.observed_facts = list(evidence.get("observed_facts") or [])
    pack.limitations = list(evidence.get("limitations") or [])
    pack.note_ids_used = list(evidence.get("note_ids_used") or [])
    pack.degraded.extend(list(evidence.get("degraded") or []))

    feedback = (user_feedback or "").strip()
    if feedback:
        # 明确标记：反馈不是证据来源
        pack.limitations.append(
            "含用户研究反馈（调整请求）；反馈本身不是采集到的笔记/评论事实"
        )
    hist = (history_feedback_block or "").strip()
    if hist:
        pack.limitations.append(
            "含历史人工反馈（跨任务用户判断）；不是新采集事实，也不是自动学习结论"
        )

    # M9：结构化裁剪（保证 JSON 合法）；预算仅作用于选题材料输入
    evidence = _fit_evidence_budget(evidence, budget=EVIDENCE_INPUT_BUDGET)
    if evidence.get("_omitted"):
        omitted = evidence["_omitted"]
        if omitted.get("dropped_notes"):
            pack.limitations.append(
                f"证据预算省略整篇 {omitted['dropped_notes']} 篇"
                "（不得声称全部笔记都参与了完整语义判断）"
            )
    # M11：临时 evidence_id 目录（本次调用内有效）
    catalog_by_id = _build_evidence_catalog(evidence)
    # 目录也可能推高体积；超预算时再裁一次（保留 notes，优先保住 catalog 前部）
    if _evidence_json_len(evidence) > EVIDENCE_INPUT_BUDGET:
        cat = list(evidence.get("evidence_catalog") or [])
        while cat and _evidence_json_len(evidence) > EVIDENCE_INPUT_BUDGET:
            cat.pop()
            evidence["evidence_catalog"] = cat
            catalog_by_id = {c["evidence_id"]: c for c in cat if c.get("evidence_id")}
    ev_json = json.dumps(evidence, ensure_ascii=False)

    # M11-0b：意图块必须带**真正的创作目标（交付承诺）**与**研究请求**。
    # B2.1 纪律（与 writing_intent.format_task_context 一致）：
    #   - creation_goal 非空 → 才是「创作目标（交付承诺）」；
    #   - creation_goal 为空 → task_goal **不得**顶替创作目标，只作「任务背景」；
    #   - research_request 是「需核实」的部分，不自动成为卖点。
    c_goal = (creation_goal or "").strip()
    r_req = (research_request or "").strip()
    goal_bg = (task_goal or "").strip()
    angle_txt = (content_angle or "").strip()
    subject_txt = (research_subject or "").strip()

    intent_lines: List[str] = []
    if subject_txt:
        intent_lines.append(f"研究主题：{subject_txt}")
    if c_goal:
        intent_lines.append(f"创作目标（交付承诺）：{c_goal}")
        # 旧总线保留可见（不丢研究/纪律原文），但不标成创作目标
        if goal_bg and goal_bg != c_goal:
            intent_lines.append(f"任务背景（旧 task_goal，非创作承诺）：{goal_bg}")
    elif goal_bg:
        intent_lines.append(f"任务背景（非自动创作承诺）：{goal_bg}")
    if r_req:
        intent_lines.append(f"研究请求（需核实）：{r_req}")
    if angle_txt:
        intent_lines.append(f"内容角度：{angle_txt}")
    intent_block = "\n".join(intent_lines) or "（无单独意图字段）"

    allow_f = bool(allow_fictional_experience)
    fictional_auth_block = (
        f"allow_fictional_experience={'是' if allow_f else '否'}。"
        + (
            "可用亲历式标题钩子（不强制）；禁止把证据作者身份伪装成当前创作者真实履历。"
            if allow_f
            else (
                "禁止无真实经历依据的「我亲测/我踩坑/我做成了」类标题；"
                "改为现象/指南/避雷/盘点视角，保留痛点与做法信息；"
                "证据中的第一人称亲历只作市场信号，不得抄进机会标题人称。"
            )
        )
    )

    user_feedback_block = feedback[:500] if feedback else "（无用户反馈）"
    history_block_for_prompt = hist if hist else "（无相关历史人工反馈）"
    conv = (conversation_context or "").strip()
    conversation_block = conv[:1800] if conv else "（无近期研讨对话）"

    parsed: Optional[Dict[str, Any]] = None
    if use_llm:
        try:
            prompt = ChatPromptTemplate.from_template(_load_opp_prompt())
            chain = prompt | _build_llm() | StrOutputParser()
            raw = chain.invoke(
                {
                    "max_n": max_opportunities,
                    "account_block": format_account_profile_block(account_profile),
                    "intent_block": intent_block,
                    "fictional_auth_block": fictional_auth_block,
                    "user_feedback_block": user_feedback_block,
                    "history_feedback_block": history_block_for_prompt,
                    "conversation_context_block": conversation_block,
                    "evidence_json": ev_json,
                }
            )
            parsed = _parse_opp_json(raw)
        except Exception as e:
            pack.degraded.append(f"llm_fail:{type(e).__name__}")
            parsed = None

    opps: List[ContentOpportunity] = []
    if parsed and isinstance(parsed.get("opportunities"), list):
        for item in parsed["opportunities"][:max_opportunities]:
            if not isinstance(item, dict):
                continue
            evs: List[EvidenceRef] = []
            for e in item.get("evidence") or []:
                if not isinstance(e, dict):
                    continue
                eid = str(e.get("evidence_id") or "").strip()
                cat = catalog_by_id.get(eid) if eid else None
                if cat:
                    text = str(cat.get("text") or "").strip()
                    if not text:
                        continue
                    evs.append(
                        EvidenceRef(
                            note_id=str(cat.get("note_id") or ""),
                            note_title=str(cat.get("note_title") or ""),
                            kind=str(cat.get("kind") or "comment"),
                            text=text[:160],
                            evidence_id=eid,
                        )
                    )
                    continue
                text = str(e.get("text") or "").strip()
                if not text:
                    continue
                evs.append(
                    EvidenceRef(
                        note_id=str(e.get("note_id") or ""),
                        note_title=str(e.get("note_title") or ""),
                        kind=str(e.get("kind") or "comment"),
                        text=text[:160],
                        evidence_id=eid,
                    )
                )
            title = str(item.get("title") or "").strip()
            if not title or not evs:
                continue
            ct = str(item.get("claim_type") or "interpretation").strip()
            if ct not in ("observed_fact", "interpretation", "hypothesis"):
                ct = "interpretation"
            opps.append(
                ContentOpportunity(
                    title=title[:80],
                    audience_need=str(item.get("audience_need") or "")[:120],
                    evidence=evs[:4],
                    novelty=str(item.get("novelty") or "")[:120],
                    limitations=str(item.get("limitations") or "")[:120],
                    claim_type=ct,
                )
            )
        for lim in parsed.get("limitations") or []:
            if str(lim).strip():
                pack.limitations.append(str(lim).strip()[:120])

    if not opps:
        # 不再注入硬编码「人设/画风」兜底卡；空结果交给调用方（Direct gaps / 空包）
        opps = _deterministic_fallback(evidence)
        pack.degraded.append("empty_llm_opportunities")

    # 仅当 LLM 实际返回 evidence_value 键时启用 M11 裁剪（兼容旧输出/无 LLM）
    apply_m11 = bool(parsed) and "evidence_value" in parsed and bool(catalog_by_id)
    value_by_id, unrated = (
        _parse_evidence_value_map(parsed, known_ids=list(catalog_by_id.keys()))
        if apply_m11
        else ({}, 0)
    )
    # 笔记级 notes_value 仅作诊断，不参与删除（v1.5）
    if parsed and isinstance(parsed.get("notes_value"), list):
        none_notes = [
            str(r.get("note_id") or "")
            for r in parsed["notes_value"]
            if isinstance(r, dict) and str(r.get("value") or "").lower() == "none"
        ]
        if none_notes:
            pack.limitations.append(
                f"notes_value 诊断标记 {len(none_notes)} 篇为无贡献"
                "（删除仍以片段级 evidence_value 为准）"
            )

    # 专题词只从意图字段抽；反馈是调整指令，不参与词表（否则污染/吞掉「超蓝」等锚点）
    focus_terms = _extract_focus_terms(
        research_subject, task_goal, content_angle
    )
    pack.opportunities = _finalize_opportunities(
        opps,
        pack=pack,
        focus_terms=focus_terms,
        user_feedback=feedback,
        evidence_value_by_id=value_by_id if apply_m11 else None,
        evidence_value_unrated=unrated if apply_m11 else 0,
    )
    pack.prompt_block = format_opportunities_block(pack)
    if not pack.prompt_block:
        pack.degraded.append("empty_opportunity_pack")
    return pack


def format_account_for_writing(profile: Optional[Dict[str, Any]]) -> str:
    """把账号 YAML 压成 Writer/Critic 可用的「风格与方向参考」块。

    P0 边界：
    - 可提供口吻、领域方向、受众与禁令提示；
    - **不得**写成「你就是该人设 / 必须用该身份经历主导本次题材」；
    - 本次用户主题优先于账号领域；不得把历史人物/经历自动写成用户素材。
    """
    if not profile:
        return ""
    inner = profile.get("profile") if isinstance(profile.get("profile"), dict) else profile
    # 保留「账号定位」字样供旧测试/日志检索；语义改为参考而非身份指令
    lines = [
        "【账号风格与方向参考】",
        "【账号定位】",
        "以下来自用户**明确选择**的账号档案，仅作口吻与内容方向参考；",
        "不是作者本人的强制身份，也不是本次必须采用的题材。",
        "若与本次主题冲突：以本次主题与已确认的研究/写稿要求为准，不要改写成账号领域故事。",
        "禁止把账号或历史作品中的具体人物、事件、经历，自动写成当前用户的亲身经历。",
    ]
    body_lines: list[str] = []
    if isinstance(inner, dict):
        niche = inner.get("niche") or ""
        if niche:
            body_lines.append(f"账号领域（方向参考，非强制题材）：{niche}")
        aud = inner.get("target_audience") or []
        if aud:
            body_lines.append("受众参考：" + "；".join(str(a) for a in aud[:4]))
        dirs = inner.get("content_directions") or []
        if dirs:
            body_lines.append("内容方向参考：" + "；".join(str(d) for d in dirs[:4]))
        prefs = inner.get("writing_preferences") or []
        if prefs:
            body_lines.append("写作口吻参考：" + "；".join(str(p) for p in prefs[:4]))
        cons = inner.get("constraints") or []
        if cons:
            body_lines.append(
                "写作时注意（账号侧禁令提示，不是用户点名的交付物）："
                + "；".join(str(c) for c in cons[:4])
            )
    if not body_lines:
        return ""
    lines.extend(body_lines)
    lines.append(
        "参考用法：可吸收口吻与相关方向感；"
        "不要假装成该账号人设发帖，也不要为了贴合账号而偏离本次主题。"
    )
    return "\n".join(lines)
