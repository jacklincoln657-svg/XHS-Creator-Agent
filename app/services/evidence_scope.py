# -*- coding: utf-8 -*-
"""证据范围（evidence scope）——**只描述事实，不判定充分性**。

职责边界（严格）
----------------
本模块的唯一职责是：**把当前任务实际拥有的证据覆盖面，如实描述出来**，
供表达策略决策器判断「结论范围能否被证据范围支撑」。

本模块**不做**以下任何事：
- 不判定「证据充分 / 证据不足」
- 不把来源篇数表述成独立证据数
- 不做筛选、评分、排序，不参与选题排名、策略类型选择或 Writer 材料裁剪
- 不改变任何既有产出（Writer / Topic / Opportunity）的内容

为什么需要它
------------
「材料里出现了多少部作品」与「有多少独立来源支持某个结论」是**两件不同的事**。
异世界番案例中，材料块里出现了 5 部作品，但它们全部来自**同一篇**笔记
（一篇"4 部异世界番推荐"帖），奴隶制吐槽也来自这 1 篇的评论区。
若按"材料涉及 5 部作品"去理解证据范围，会得出"证据充分"的结论 ———
而这恰恰就是论点扩张的机制本身。

因此本模块区分：
- **来源篇数**（source notes）：证据来自几篇笔记
- **独立证据数**（independent evidence）：**不计算**。重复内容、同一来源的转载、
  无关作品都无法可靠识别，一律标记为未知。

可确定性提取的维度
------------------
1. 正文材料来源篇数 / 其中含"作者核心论点标记"的篇数
2. 评论证据来源篇数 / 最大单篇占比（判断是否集中在单篇）
3. 主题相关来源篇数（按关键词相关性近似，**弱证据**）
4. 已知限制（机会块 limitations、ammo degraded）

不可判定的维度（显式标记未知，不估算、不填 0）
------------------------------------------------
- 一篇笔记内包含多部作品 / 多条独立信息
- 重复内容与同一来源的转载去重
- 某条证据是否支持**当前创作论点**（`is_core_claim` 标记的是**作者本人的**核心论点，
  不是"支持本文论点"——后者取决于 task 与 angle，在正文分析时不可知）

相关性 / 相似度计算**复用** `app.services.material_blocks` 的同源函数，
避免两套计算口径漂移。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from app.services.material_blocks import (
    _goal_keywords,
    _similarity,
    _topic_relevance,
)

# 未知值的统一表述。**不使用 0、不使用估算值**。
UNKNOWN = "未知"

# 判定"主题相关"的最低相关性阈值（与 material_blocks 共用 _topic_relevance 口径）
_TOPIC_RELEVANT_THRESHOLD = 0.01

# 重复内容判定阈值（与 material_blocks 块内去重同源口径）
_DUP_SIMILARITY_THRESHOLD = 0.85

# 参与去重统计的最大 claim 数（避免大材料块带来无意义的计算量）
_MAX_DEDUP_CLAIMS = 120


def _clip(text: str, limit: int) -> str:
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)].rstrip() + "…"


def _note_has_body_claims(ammo: Any) -> bool:
    """该笔记是否有可用的正文分析 claim。"""
    analysis = getattr(ammo, "body_analysis", None)
    if analysis is None:
        return False
    claims = getattr(analysis, "claims", None) or []
    return bool(claims)


def _note_has_core_claims(ammo: Any) -> bool:
    """该笔记是否含 `is_core_claim` 标记的 claim。

    注意：这只表示**作者本人被识别出的核心论点**，
    **不代表**这些论点支持当前创作论点（后者不可判定）。
    """
    analysis = getattr(ammo, "body_analysis", None)
    if analysis is None:
        return False
    for claim in getattr(analysis, "claims", None) or []:
        if getattr(claim, "is_core_claim", False):
            return True
    return False


def _note_has_comment_signals(ammo: Any) -> bool:
    """该笔记是否带评论区信号。"""
    for key in ("audience_signals", "disputes", "dislikes", "golden_quotes"):
        if getattr(ammo, key, None):
            return True
    return False


def _comment_signal_count(ammo: Any) -> int:
    total = 0
    for key in ("audience_signals", "disputes", "dislikes", "golden_quotes"):
        total += len(getattr(ammo, key, None) or [])
    return total


def _collect_claims(ammo: Any) -> List[str]:
    analysis = getattr(ammo, "body_analysis", None)
    if analysis is None:
        return []
    out: List[str] = []
    for claim in getattr(analysis, "claims", None) or []:
        text = str(getattr(claim, "text", "") or "").strip()
        if text:
            out.append(text)
    return out


def _count_duplicate_claims(ammo_notes: Sequence[Any]) -> Optional[int]:
    """统计疑似重复的 claim 条数（块内去重口径的粗略重算）。

    **仅作事实描述**：这不是可靠的转载/同源识别，只能提示"存在近似表述"。
    返回 None 表示无法计算。
    """
    texts: List[str] = []
    for ammo in ammo_notes:
        texts.extend(_collect_claims(ammo))
    if not texts:
        return 0
    texts = texts[:_MAX_DEDUP_CLAIMS]
    kept: List[str] = []
    dup = 0
    for t in texts:
        if any(_similarity(k, t) >= _DUP_SIMILARITY_THRESHOLD for k in kept):
            dup += 1
            continue
        kept.append(t)
    return dup


def build_evidence_scope(
    ammo_pack: Any,
    *,
    goal: str = "",
    topic: str = "",
    angle: str = "",
    opportunity_limitations: str = "",
    external_fact_block: str = "",
) -> Dict[str, Any]:
    """构建证据范围统计（**只描述事实，不判定充分性**）。

    参数
    ----
    ammo_pack : WritingAmmoPack（或任何含 `.notes` 的对象）
    opportunity_limitations : 已确认机会块的"证据局限"文本
    external_fact_block : 外部事实参考块文本（第三通道）。
        **只用于统计外部来源数与未核实项数**，不混入笔记来源口径 ——
        外部来源与笔记来源是两类证据，不能合并计数。

    返回
    ----
    Dict[str, Any] —— 结构化统计。**每个字段都可能是字符串 "未知"**。
    """
    ammo_notes: List[Any] = list(getattr(ammo_pack, "notes", None) or [])

    body_notes = [a for a in ammo_notes if _note_has_body_claims(a)]
    core_note_count = sum(1 for a in body_notes if _note_has_core_claims(a))
    comment_notes = [a for a in ammo_notes if _note_has_comment_signals(a)]
    comment_total = sum(_comment_signal_count(a) for a in comment_notes)

    # 最大单篇评论占比（判断评论证据是否集中在单篇）
    max_single_share = None
    if comment_total > 0 and comment_notes:
        max_single = max(_comment_signal_count(a) for a in comment_notes)
        max_single_share = round(max_single / float(comment_total), 3)

    # 主题相关来源篇数（弱证据：关键词近似）
    #
    # 口径说明：`_goal_keywords` 从 goal/topic/angle 切出的是**长词组**
    # （如「职场新人入职适应期」），而 claim 文本是短句 —— 二元组 Jaccard 几乎
    # 必然为 0。因此该指标在实践中常恒为 0，**不能**据此认为"没有相关材料"。
    # 这里把 0 视为"该指标口径在本批次不适用"，按未知处理，避免误导下游。
    keywords = _goal_keywords(goal, topic, angle)
    topic_relevant = 0
    topic_relevant_measurable = bool(keywords)
    if keywords and body_notes:
        for a in body_notes:
            best = 0.0
            for text in _collect_claims(a):
                best = max(best, _topic_relevance(text, keywords))
            if best > _TOPIC_RELEVANT_THRESHOLD:
                topic_relevant += 1
    if topic_relevant == 0:
        # 0 命中在此口径下不可区分于"指标失效"，统一标记为未知
        topic_relevant_display: Any = UNKNOWN
    else:
        topic_relevant_display = topic_relevant

    duplicate_claims = _count_duplicate_claims(ammo_notes)

    degraded = list(getattr(ammo_pack, "degraded", None) or [])

    # ── 外部事实（第三通道）────────────────────────────────────────
    # 独立统计，不与笔记来源合并：外部来源是公开网页核验结果，
    # 笔记来源是采集到的第三方笔记，两者是不同类型的证据。
    ext_block = (external_fact_block or "").strip()
    if ext_block:
        ext_items = ext_block.count("\n  - [")
        ext_unverified = ext_block.count("[unverified]")
        ext_partial = ext_block.count("[partial]")
        ext_supported = ext_block.count("[supported]")
        ext_source_urls = ext_block.count("http://") + ext_block.count("https://")
    else:
        ext_items = 0
        ext_unverified = 0
        ext_partial = 0
        ext_supported = 0
        ext_source_urls = 0

    return {
        # ── 来源篇数（事实）──
        "total_notes": len(ammo_notes),
        "body_source_notes": len(body_notes),
        "body_notes_with_author_core_claims": core_note_count,
        "comment_source_notes": len(comment_notes),
        "comment_signal_total": comment_total,
        "max_single_note_comment_share": max_single_share,
        "topic_relevant_notes": topic_relevant_display,
        "topic_relevant_notes_raw": topic_relevant,
        "topic_relevant_measurable": topic_relevant_measurable,
        # ── 独立证据数：**不计算**，显式未知 ──
        "independent_evidence_count": UNKNOWN,
        "multi_work_single_note": UNKNOWN,
        "repost_or_duplicate_dedup": UNKNOWN,
        "duplicate_claim_estimate": (
            duplicate_claims if duplicate_claims is not None else UNKNOWN
        ),
        # ── 已知限制 ──
        "known_limitations": _clip(opportunity_limitations, 300) or UNKNOWN,
        "ammo_degraded": degraded[:8],
        # ── 外部事实（第三通道，独立口径）──
        "external_fact_block_present": bool(ext_block),
        "external_fact_item_count": ext_items,
        "external_fact_supported_count": ext_supported,
        "external_fact_partial_count": ext_partial,
        "external_fact_unverified_count": ext_unverified,
        "external_source_url_count": ext_source_urls,
        # ── 口径声明（防止下游误读）──
        "notes": [
            "本统计只描述证据覆盖面，不判定证据是否充分。",
            "来源篇数是**进入写作环节的入选素材**篇数（受单次素材上限约束），"
            "不等于本任务采集到的全部笔记。",
            "来源篇数不等于独立证据数；重复内容、同一来源转载、无关作品均未去重识别。",
            "「含作者核心论点标记」指笔记作者本人被识别出的核心论点，"
            "不代表这些论点支持当前创作论点。",
            "主题相关篇数按关键词相关性近似，属弱证据；"
            "该指标在本口径下常无法命中（关键词为长词组、claim 为短句），"
            "为 0 时按「未知」呈现，**不可**读作「没有相关材料」。",
            "外部事实来源与笔记来源是**两类独立证据**，统计口径分开，不合并计数。",
        ],
    }


def _fmt_int(value: Any) -> str:
    if value == UNKNOWN or value is None:
        return UNKNOWN
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return UNKNOWN


def _fmt_share(value: Any) -> str:
    if value == UNKNOWN or value is None:
        return UNKNOWN
    try:
        return f"{round(float(value) * 100)}%"
    except (TypeError, ValueError):
        return UNKNOWN


def format_evidence_scope(scope: Optional[Dict[str, Any]]) -> str:
    """把证据范围渲染成给策略决策器的文本块。

    渲染原则：
    - 只陈述事实，**不出现**"充分 / 不足 / 够 / 不够"等判断词
    - 不可判定项显式写"未知"
    - 附带口径声明，避免下游把统计数字当成充分性证明
    """
    if not isinstance(scope, dict) or not scope:
        return (
            "证据范围：未知（本次未能构建证据范围统计；"
            "结构中的任何归纳都不得假定证据覆盖面）"
        )

    lines = [
        "证据范围（确定性统计，仅供判断结论边界，**不得当作「证据充分」的结论**）：",
        f"- 正文材料来源：{_fmt_int(scope.get('body_source_notes'))} 篇笔记"
        f"（其中 {_fmt_int(scope.get('body_notes_with_author_core_claims'))} 篇"
        "含作者核心论点标记）",
        f"- 评论证据来源：{_fmt_int(scope.get('comment_source_notes'))} 篇笔记"
        f"（共 {_fmt_int(scope.get('comment_signal_total'))} 条信号，"
        f"最大单篇占比 {_fmt_share(scope.get('max_single_note_comment_share'))}）",
        f"- 主题相关来源：{_fmt_int(scope.get('topic_relevant_notes'))} 篇笔记"
        "（按关键词相关性近似，属弱证据；"
        "为「未知」表示该指标在本口径下无法命中，**不可**读作「没有相关材料」）",
        f"- 独立证据数：{scope.get('independent_evidence_count', UNKNOWN)}"
        "（**不计算**：重复内容、同一来源转载、无关作品均无法可靠识别）",
        f"- 一篇笔记内含多部作品/多条独立信息：{scope.get('multi_work_single_note', UNKNOWN)}"
        "（**不可判定**：作品名只出现在 claim 文本里，无结构化字段）",
        f"- 重复内容去重：{scope.get('repost_or_duplicate_dedup', UNKNOWN)}"
        f"（块内近似表述粗测 {_fmt_int(scope.get('duplicate_claim_estimate'))} 条，"
        "仅提示存在近似表述，不是可靠转载识别）",
        f"- 已知限制：{scope.get('known_limitations', UNKNOWN)}",
    ]

    degraded = scope.get("ammo_degraded") or []
    if degraded:
        lines.append(f"- 素材降级标记：{'；'.join(str(d) for d in degraded[:6])}")

    lines.append("口径说明：")
    for note in scope.get("notes") or []:
        lines.append(f"  · {note}")

    return "\n".join(lines)


__all__ = [
    "UNKNOWN",
    "build_evidence_scope",
    "format_evidence_scope",
]
