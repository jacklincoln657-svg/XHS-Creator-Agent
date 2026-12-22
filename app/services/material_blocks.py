"""材料分块构建：内容材料 / 受众洞察。

职责分离（本模块是隔离的**唯一实现点**）
-----------------------------------------
- `build_content_material_block(analyses, ...)` 只接受 `NoteBodyAnalysis`，
  **拿不到** `audience_signals` / `disputes` / `dislikes` / `golden_quotes`
  → 评论信号在类型层面就不可能进入内容材料块。
- `build_audience_insight_block(ammo_notes, ...)` 只接受 `NoteAmmo`，
  **拿不到** `claims` → 正文内容不会进入受众洞察块。

隔离靠**函数签名**，不靠字符串约定。

裁剪策略
--------
不是"拼起来统一截断"，而是**按类别分配独立预算** + **按多因素重要性排序**后裁剪。

内容材料的多因素优先级（`_claim_priority`）：
1. 与当前创作主题的相关程度
2. 是否属于文章核心论点（`is_core_claim`）
3. 是否被其他材料重复表达（跨笔记归一化相似度）
4. 是否覆盖了不同来源笔记（防止单篇霸占预算）

类别优先级（content > opinion > experience > speculation）**仅作兜底**，
在四因素得分接近时用于 tie-break —— 不机械执行。

受众洞察按创作目标类型调整保留顺序，不固定"争议 > 需求"。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.models.schemas import BodyClaim, NoteBodyAnalysis, is_hard_degraded

# ── 块标题（Writer Prompt 中用于区分材料类型）─────────────────────────────
# 回退至 233559（Step1 完成 / Step2 前）口径：块头保留「第三方笔记」性质说明。
# Critic 侧 `_CONTENT_BLOCK_HEADERS` 已兼容该历史块头。
CONTENT_BLOCK_HEADER = "【内容材料（第三方笔记，未核实不得当作官方事实）】"
AUDIENCE_BLOCK_HEADER = "【受众洞察（评论区）】"
STYLE_REFERENCE_BLOCK_HEADER = (
    "【写法参考（第三方笔记的组织方式；只供结构规划，禁止模仿口吻）】"
)
EXTERNAL_BLOCK_HEADER = "【外部事实参考（公开来源，非创作指令）】"

# 外部事实块硬预算（字符）
DEFAULT_EXTERNAL_BLOCK_BUDGET = 1400
# 单条来源摘录上限
_EXTERNAL_EXCERPT_LIMIT = 220
# 单条结论上限
_EXTERNAL_CONCLUSION_LIMIT = 180
# 单条来源上限（每条事实最多保留几个来源）
_EXTERNAL_MAX_SOURCES = 3

# 写法参考块硬预算（字符）；不与内容主槽争抢
DEFAULT_STYLE_REFERENCE_BUDGET = 800
_STYLE_FIELD_LIMIT = 120
_STYLE_TITLE_LIMIT = 36

# 类别兜底优先级
_CLAIM_TYPE_FALLBACK = {
    "content": 0,
    "opinion": 1,
    "experience": 2,
    "speculation": 3,
}

# 创作目标类型 → 受众信号保留顺序
_AUDIENCE_PRIORITY_BY_GOAL: Dict[str, Tuple[str, ...]] = {
    "review": ("disputes", "dislikes", "audience_signals", "golden_quotes"),
    "decision": ("disputes", "dislikes", "audience_signals", "golden_quotes"),
    "avoid": ("dislikes", "disputes", "audience_signals", "golden_quotes"),
    "tutorial": ("audience_signals", "disputes", "dislikes", "golden_quotes"),
    "guide": ("audience_signals", "disputes", "dislikes", "golden_quotes"),
    "opinion": ("audience_signals", "golden_quotes", "disputes", "dislikes"),
    "resonance": ("audience_signals", "golden_quotes", "disputes", "dislikes"),
    "list": ("audience_signals", "disputes", "golden_quotes", "dislikes"),
    "info": ("audience_signals", "disputes", "golden_quotes", "dislikes"),
}

_DEFAULT_AUDIENCE_PRIORITY = ("audience_signals", "disputes", "dislikes", "golden_quotes")


def _norm(text: str) -> str:
    """归一化：去空白、小写。用于相似度与包含判断。"""
    s = re.sub(r"\s+", "", (text or "")).lower()
    return s


def _clip(text: str, limit: int) -> str:
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)].rstrip() + "…"


def _clip_excerpt(text: str, limit: int) -> str:
    """截断原文摘录，**保留连续、有上下文的片段**。

    与 `_clip` 的区别：不从头部硬切一刀，而是在句读边界处收尾，
    保证留下的片段仍是一句可读的原文（不做无语义的头/尾拼接）。
    """
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    head = s[: max(0, limit - 1)]
    # 在后半段找最近的句读边界；找不到则退回普通截断（不制造拼接碎片）
    cut = -1
    for i in range(len(head) - 1, max(0, len(head) - 60) - 1, -1):
        if head[i] in "。！？!?；;\n":
            cut = i + 1
            break
    if cut > 0:
        return head[:cut].rstrip() + "…"
    return head.rstrip() + "…"


def _similarity(a: str, b: str) -> float:
    """基于字符二元组的 Jaccard 相似度（确定性，无外部依赖）。"""
    na, nb = _norm(a), _norm(b)
    if len(na) < 2 or len(nb) < 2:
        return 1.0 if na == nb else 0.0
    ga = {na[i : i + 2] for i in range(len(na) - 1)}
    gb = {nb[i : i + 2] for i in range(len(nb) - 1)}
    if not ga or not gb:
        return 0.0
    inter = len(ga & gb)
    union = len(ga | gb)
    return inter / union if union else 0.0


def _goal_keywords(goal: str, topic: str, angle: str) -> List[str]:
    """从创作目标/主题/角度中提取用于相关性打分的关键词。"""
    out: List[str] = []
    for raw in (goal or "", topic or "", angle or ""):
        text = (raw or "").strip()
        if not text:
            continue
        # 按中文标点与空白切分；再保留 2-4 字的连续片段
        for piece in re.split(r"[\s，,。.、；;：:！!？?（）()\[\]【】]+", text):
            piece = piece.strip()
            if len(piece) >= 2:
                out.append(piece)
    return out


def _topic_relevance(claim_text: str, keywords: Sequence[str]) -> float:
    """claim 与创作主题的相关程度（0~1）。"""
    if not keywords:
        return 0.0
    norm_claim = _norm(claim_text)
    hits = 0
    for kw in keywords:
        nk = _norm(kw)
        if not nk:
            continue
        if nk in norm_claim:
            hits += 1
        elif _similarity(kw, claim_text) > 0.35:
            hits += 1
    if not hits:
        return 0.0
    return min(1.0, hits / float(len(keywords)))


def _claim_priority(
    claim: BodyClaim,
    *,
    note_id: str,
    keywords: Sequence[str],
    seen_texts: Sequence[str],
    note_counts: Dict[str, int],
) -> Tuple[float, Dict[str, float]]:
    """计算单条 claim 的保留优先级（越高越先保留）。

    返回 (总分, 各因素得分明细)。
    """
    # 因素 1：与当前创作主题的相关程度（权重最高）
    relevance = _topic_relevance(claim.text, keywords)

    # 因素 2：是否属于文章核心论点
    core = 1.0 if claim.is_core_claim else 0.0

    # 因素 3：是否被其他材料重复表达（重复者降权）
    duplicate = 0.0
    for prev in seen_texts:
        if _similarity(prev, claim.text) >= 0.6:
            duplicate = 1.0
            break

    # 因素 4：来源笔记覆盖（同一篇已有很多条时降权，防单篇霸占预算）
    source_penalty = min(1.0, max(0, note_counts.get(note_id, 0) - 1) / 3.0)

    # 类别优先级仅作兜底（贡献很小）
    fallback = 1.0 - (_CLAIM_TYPE_FALLBACK.get(claim.claim_type, 3) / 4.0)

    score = (
        relevance * 40.0
        + core * 25.0
        - duplicate * 20.0
        - source_penalty * 15.0
        + fallback * 5.0
    )
    detail = {
        "relevance": round(relevance, 3),
        "core": core,
        "duplicate": duplicate,
        "source_penalty": round(source_penalty, 3),
        "type_fallback": round(fallback, 3),
    }
    return score, detail


# 可感 / 术语启发式：仅用于材料主展示选型，不增 LLM、不改 Writer。
# 目标：当同条 claim 已有更可感且可核对的原文时，把它抬成主阅读单元。
_TECH_MARKERS = re.compile(
    r"粗糙度|衰减|参数|算法|系数|像素|分辨率|帧率|材质|光锥|路径引导|高光边缘"
)
_VIVID_MARKERS = re.compile(
    r"硬生生|微弱|一点点|死黑|吞掉|压着|贴着|逼进|唯一|扫过来|缩进|"
    r"愣住|泛着|幽幽|冷光|认路|辨认|黑影|掩体"
)


def _vivid_score(text: str) -> int:
    """越高越偏场面/效果；越低越偏术语摘要。"""
    t = text or ""
    return len(_VIVID_MARKERS.findall(t)) - len(_TECH_MARKERS.findall(t))


def _pick_primary_lived_excerpt(claim: BodyClaim) -> str:
    """在已核验原文中选一条明显更可感、且优于 claim.text 的展示句。

    选不出则返回空串 → 保持旧排版（归纳为主）。
    不把「第一条原文」无脑抬上：S3 的 evidence[0] 本身仍可能含术语。
    """
    verified = [
        str(ev.excerpt or "").strip()
        for ev in (claim.evidence or [])
        if getattr(ev, "verified", False) and str(ev.excerpt or "").strip()
    ]
    if not verified:
        return ""
    claim_score = _vivid_score(claim.text or "")
    best = max(verified, key=_vivid_score)
    best_score = _vivid_score(best)
    # 必须明显优于归纳，且自身不能仍是术语主导
    if best_score <= claim_score:
        return ""
    if best_score < 1:
        return ""
    if best_score - claim_score < 2 and claim_score >= 0:
        return ""
    return best


def _format_claim_line(claim: BodyClaim, *, note_id: str) -> str:
    """单条 claim 的展示文本。

    默认：类型标记 + 归纳 + 原文依据（历史口径）。
    微创：若存在更可感的已核验原文，将其提为主阅读单元，归纳降为「要点」标签；
    其余原文仍作溯源附件。不要求成稿照抄原文。
    """
    type_label = {
        "content": "内容",
        "opinion": "观点",
        "experience": "第三方亲历",
        "speculation": "推测",
    }.get(claim.claim_type, "内容")
    lived = _pick_primary_lived_excerpt(claim)
    verified = [
        str(ev.excerpt or "").strip()
        for ev in (claim.evidence or [])
        if getattr(ev, "verified", False) and str(ev.excerpt or "").strip()
    ]
    if lived:
        parts = [
            f"[{type_label}] 可感说法「{_clip(lived, 80)}」",
            f"要点：{_clip(claim.text, 100)}",
        ]
        # 附带其余原文（最多再 1 条，避免噪声）
        extra = 0
        for ex in verified:
            if ex == lived:
                continue
            parts.append(f"原文「{_clip(ex, 60)}」")
            extra += 1
            if extra >= 1:
                break
        return " ".join(parts)

    parts = [f"[{type_label}] {_clip(claim.text, 160)}"]
    for ev in claim.evidence[:2]:
        if ev.verified:
            parts.append(f"原文「{_clip(ev.excerpt, 60)}」")
    return " ".join(parts)


def build_content_material_block(
    analyses: Sequence[NoteBodyAnalysis],
    *,
    goal: str = "",
    topic: str = "",
    angle: str = "",
    budget: int,
    max_claim_chars: int = 160,
    max_evidence_chars: int = 60,
) -> str:
    """构建内容材料块（正文分析产物）。

    **只接受 `NoteBodyAnalysis`** —— 评论信号在类型层面无法进入此块。

    失败时**不回退**到 280 字符截断正文，而是在块内显式写明原因：
    静默退回会让用户误以为"正文已经完整处理"。
    """
    if not analyses:
        return (
            f"{CONTENT_BLOCK_HEADER}\n"
            "（本次没有获得正文语义分析结果，未获得正文内容材料。"
            "不要据此认为正文已被完整阅读。）"
        )

    keywords = _goal_keywords(goal, topic, angle)

    # 收集所有 claim，标注来源笔记。
    # **硬失败**（分析未成功完成）时 claim 不可信，不进入材料块；
    # **软失败**（部分 claim 被丢弃）时剩余 claim 仍然可用。
    entries: List[Tuple[str, BodyClaim]] = []
    hard_failed = False
    for an in analyses:
        if is_hard_degraded(an.degraded):
            hard_failed = True
            continue
        for c in an.claims:
            # 无可定位证据的 claim 不进入材料块（证据是唯一可追溯凭据）
            if not any(e.verified for e in (c.evidence or [])):
                continue
            entries.append((an.note_id or "unknown", c))

    if not entries:
        degraded = [d for an in analyses for d in (an.degraded or [])]
        reason = "、".join(degraded) if degraded else "未知原因"
        if hard_failed:
            return (
                f"{CONTENT_BLOCK_HEADER}\n"
                f"（正文分析未成功完成（{reason}），未获得正文内容材料。"
                "不要据此认为正文已被完整阅读，也不要凭标题脑补正文内容。）"
            )
        return (
            f"{CONTENT_BLOCK_HEADER}\n"
            f"（正文已读取，但未获得可用内容信息（{reason}）。"
            "不要据此认为正文已被完整阅读。）"
        )

    # 多因素优先级排序
    note_counts: Dict[str, int] = {}
    seen_texts: List[str] = []
    scored: List[Tuple[float, str, BodyClaim]] = []
    for note_id, claim in entries:
        score, _detail = _claim_priority(
            claim,
            note_id=note_id,
            keywords=keywords,
            seen_texts=seen_texts,
            note_counts=note_counts,
        )
        scored.append((score, note_id, claim))
        seen_texts.append(claim.text)
        note_counts[note_id] = note_counts.get(note_id, 0) + 1

    # 稳定排序：分数降序；同分保持原顺序
    order = sorted(range(len(scored)), key=lambda i: -scored[i][0])

    header = (
        f"{CONTENT_BLOCK_HEADER}\n"
        "以下是采集笔记正文里提取到的内容材料，不是官方事实，未经核实不得当作定论。"
        "用法（材料可借鉴、经历不能继承；与是否允许虚构无关）："
        "[内容]/[观点]可消化借鉴；[第三方亲历]可作现象/做法/感受依据，禁止继承为「我试了/我做成了」；"
        "[推测]不得当定论。创作者亲历只认独立的「创作者提供的真实经历」块。"
        "成文时把信息消化进叙述；不要写「材料/笔记/第三方」等来源标签或免责声明式前缀。"
    )

    lines: List[str] = []
    # 预算必须计入**完整块头**（不只是常量名），否则块头膨胀会突破预算上限。
    used = len(header)
    kept = 0
    kept_texts: List[str] = []
    for i in order:
        _score, note_id, claim = scored[i]
        # 重复表达：只保留最先入选（分数最高）的一条
        if any(_similarity(kept_text, claim.text) >= 0.85 for kept_text in kept_texts):
            continue
        line = f"  - {_format_claim_line(claim, note_id=note_id)}"
        # 保留证据片段（语义支持未判定时，证据是唯一可追溯凭据）
        if used + len(line) + 1 > budget:
            continue
        lines.append(line)
        used += len(line) + 1
        kept += 1
        kept_texts.append(claim.text)

    dropped = len(scored) - kept
    body = "\n".join(lines)
    tail_parts: List[str] = []
    if dropped > 0:
        tail_parts.append(
            f"因长度上限省略 {dropped} 条，"
            "完整内容见 01b_writing_ammo.json 的 content_material_block"
        )
    # 软失败披露：部分 claim 因无法定位原文被丢弃（不静默）
    soft = [
        d
        for an in analyses
        for d in (an.degraded or [])
        if str(d).startswith("dropped_unverified_claims")
    ]
    if soft:
        tail_parts.append(f"另有 {soft[0].split(':')[-1]} 条内容因原文片段无法定位未被采纳")
    tail = ("\n（" + "；".join(tail_parts) + "）") if tail_parts else ""
    if not lines:
        return (
            f"{header}\n"
            "（内容材料因长度预算未能保留任何条目，"
            "本次几乎没有正文材料可用。）"
        )
    return f"{header}\n{body}{tail}"


def _detect_goal_kind(goal: str, topic: str, angle: str) -> str:
    """从创作目标/主题/角度粗判目标类型，用于受众信号保留顺序。"""
    text = " ".join(x for x in (goal or "", topic or "", angle or "") if x).lower()
    if not text:
        return ""
    table = [
        ("review", ("测评", "评测", "评价", "分析")),
        ("decision", ("适不适合", "值不值", "值得", "入手", "买不买")),
        ("avoid", ("避雷", "劝退", "踩雷", "别买", "不要买")),
        ("tutorial", ("教程", "攻略", "怎么玩", "怎么用", "步骤", "教学", "指南")),
        ("guide", ("教程", "攻略", "指南", "怎么玩")),
        ("opinion", ("观点", "看法", "评价", "聊聊")),
        ("resonance", ("共鸣", "感受", "心情", "吐槽", "碎碎念")),
        ("list", ("清单", "列表", "盘点", "整理")),
        ("info", ("整理", "汇总", "信息", "整理")),
    ]
    for kind, keywords in table:
        for kw in keywords:
            if kw in text:
                return kind
    return ""


def build_audience_insight_block(
    ammo_notes: Sequence[Any],
    *,
    goal: str = "",
    topic: str = "",
    angle: str = "",
    budget: int,
) -> str:
    """构建受众洞察块（评论信号）。

    **只接受 `NoteAmmo`** —— 正文 claims 在类型层面无法进入此块。

    保留顺序按创作目标类型调整，不固定"争议 > 需求"。
    """
    if not ammo_notes:
        return (
            f"{AUDIENCE_BLOCK_HEADER}\n"
            "（本次没有获得评论区信号。）"
        )

    goal_kind = _detect_goal_kind(goal, topic, angle)
    priority = _AUDIENCE_PRIORITY_BY_GOAL.get(goal_kind, _DEFAULT_AUDIENCE_PRIORITY)

    # 收集各信号类型的条目
    buckets: Dict[str, List[str]] = {
        "audience_signals": [],
        "disputes": [],
        "dislikes": [],
        "golden_quotes": [],
    }
    for ammo in ammo_notes:
        for key in buckets:
            for item in getattr(ammo, key, []) or []:
                text = str(item).strip()
                if text:
                    buckets[key].append(text)

    if not any(buckets.values()):
        return (
            f"{AUDIENCE_BLOCK_HEADER}\n"
            "（本次没有获得评论区信号。）"
        )

    labels = {
        "audience_signals": "底下有人在意",
        "disputes": "有人意见不合（别写成「所有人都这样想」）",
        "dislikes": "有人嫌弃/踩雷",
        "golden_quotes": "评论里原话味道（偷语气，别整句搬）",
    }

    used = len(AUDIENCE_BLOCK_HEADER)
    lines: List[str] = []
    kept = 0
    total = sum(len(v) for v in buckets.values())

    for key in priority:
        items = buckets.get(key) or []
        if not items:
            continue
        section = f"  {labels[key]}："
        if used + len(section) + 1 > budget:
            continue
        lines.append(section)
        used += len(section) + 1
        for item in items:
            line = f"    - {item}"
            if used + len(line) + 1 > budget:
                continue
            lines.append(line)
            used += len(line) + 1
            kept += 1

    dropped = total - kept
    header = (
        f"{AUDIENCE_BLOCK_HEADER}\n"
        "以下是评论区反映的受众关注点、争议与反感点。"
        "这些是**受众反应**，不是内容事实依据；"
        "评论提到的说法只能当线索，不能写成事实。"
    )
    body = "\n".join(lines)
    tail = ""
    if dropped > 0:
        tail = (
            f"\n（因长度上限省略 {dropped} 条，"
            "完整内容见 01b_writing_ammo.json 的 audience_insight_block）"
        )
    if not lines:
        return f"{header}\n（受众信号因长度预算未能保留任何条目。）"
    return f"{header}\n{body}{tail}"


def build_style_reference_block(
    analyses: Sequence[NoteBodyAnalysis],
    *,
    budget: int = DEFAULT_STYLE_REFERENCE_BUDGET,
) -> str:
    """组装「写法参考」块：只传组织规律，不传口吻。

    - 仅收录 ``structure_valid`` 为真的笔记结构
    - **不收录** ``expression_style``（防口吻污染）
    - 块头带 content_type 统计，提示禁止平权拼盘
    """
    header = STYLE_REFERENCE_BLOCK_HEADER
    if budget < len(header) + 40:
        return f"{header}\n（写法参考预算过紧，本次省略。）"

    entries: List[Tuple[str, str, Any]] = []
    for an in analyses or []:
        if is_hard_degraded(getattr(an, "degraded", None) or []):
            continue
        st = getattr(an, "structure", None)
        if st is None:
            continue
        if not bool(getattr(st, "structure_valid", False)):
            continue
        opening = str(getattr(st, "opening_approach", "") or "").strip()
        narrative = str(getattr(st, "narrative_structure", "") or "").strip()
        closing = str(getattr(st, "closing_approach", "") or "").strip()
        if not (opening or narrative or closing):
            continue
        ctype = str(getattr(st, "content_type", "") or "other").strip() or "other"
        title = str(getattr(an, "title", "") or "").strip() or (
            str(getattr(an, "note_id", "") or "未命名")
        )
        entries.append((ctype, title, st))

    if not entries:
        return f"{header}\n（本次无可用写法参考。）"

    type_counts: Dict[str, int] = {}
    for ctype, _title, _st in entries:
        type_counts[ctype] = type_counts.get(ctype, 0) + 1
    stat = "、".join(f"{k}×{v}" for k, v in sorted(type_counts.items(), key=lambda x: (-x[1], x[0])))
    intro = (
        f"共{len(entries)}篇有效结构摘要（类型分布：{stat}）。"
        "只汲取能服务当前选题唯一主轴的开头/展开/收束节奏；"
        "禁止把不同 content_type 的骨架平权拼进同一条 structure；"
        "禁止模仿口吻或复述某博主腔。"
    )

    used = len(header) + 1 + len(intro) + 1
    lines: List[str] = [intro]
    for ctype, title, st in entries:
        opening = _clip(str(getattr(st, "opening_approach", "") or ""), _STYLE_FIELD_LIMIT)
        narrative = _clip(str(getattr(st, "narrative_structure", "") or ""), _STYLE_FIELD_LIMIT)
        closing = _clip(str(getattr(st, "closing_approach", "") or ""), _STYLE_FIELD_LIMIT)
        title_s = _clip(title, _STYLE_TITLE_LIMIT)
        parts = [f"  - 《{title_s}》｜类型:{ctype}"]
        if opening:
            parts.append(f"开头:{opening}")
        if narrative:
            parts.append(f"展开:{narrative}")
        if closing:
            parts.append(f"收束:{closing}")
        line = "；".join(parts)
        if used + len(line) + 1 > budget:
            remain = budget - used - 1
            if remain >= 24:
                lines.append(_clip(line, remain))
                used = budget
            break
        lines.append(line)
        used += len(line) + 1

    body = "\n".join(lines)
    out = f"{header}\n{body}"
    if len(out) > budget:
        out = out[: max(0, budget - 1)].rstrip() + "…"
    return out


def _finding_is_effective_supported(finding: Any) -> bool:
    """supported 状态 + 最低证据字段检查；不满足则不得按可写事实渲染。

    块戳只标识研究上下文归属；本函数只做证据门槛，不改变 items 既有等级规则。
    """
    from app.models.external_facts import FACT_STATUS_SUPPORTED

    if str(getattr(finding, "support_status", "") or "") != FACT_STATUS_SUPPORTED:
        return False
    sources = list(getattr(finding, "sources", None) or [])
    if not sources:
        return False
    has_id = any(
        str(getattr(s, "url", "") or "").strip()
        or str(getattr(s, "title", "") or "").strip()
        for s in sources
    )
    if not has_id:
        return False
    has_body_clue = any(
        str(getattr(s, "kind", "") or "") == "page_excerpt"
        or str(getattr(s, "relevant_excerpt", "") or "").strip()
        for s in sources
    )
    return bool(has_body_clue)


# 强锚点内发现正文初值上限；有剩余预算再扩展到 _EXTERNAL_CONCLUSION_LIMIT
_FINDING_ANCHOR_BODY_LIMIT = 60
_STRONG_FACT_TAG = "supported｜可作事实依据"
_DEMOTE_BUDGET_TAG = "supported｜预算不足未保留可核对来源，按线索性参考处理"
_DEMOTE_FORMAT_TAG = "supported｜可核对来源未能完整输出，按线索性参考处理"

# ── 三种材料使用状态（直接由现有 status 映射，不新增评分/分类器）─────
# usable    有可靠依据 → 可作为事实写进正文
# leads     有一定参考价值但未充分核实 → 可用于启发选题、补充背景、表达角度，
#                                    但不能直接当成确定事实
# conflicted 相互矛盾或明显不可靠 → 保留疑点，不得擅自选一边写进正文
_USAGE_USABLE = "usable"
_USAGE_LEADS = "leads"
_USAGE_CONFLICTED = "conflicted"

# 三段标题（材料块自带的 Writer 使用说明；Prompt 与此对齐）
_SECTION_USABLE_HEADER = "【可直接陈述】有可靠依据，可作为事实写进正文（保留来源）"
_SECTION_LEADS_HEADER = (
    "【线索性参考】有一定参考价值但未充分核实："
    "可用于启发选题、补充背景与表达角度；"
    "**不得**直接当成确定事实，数字与清单不得写死。"
)
_SECTION_CONFLICT_HEADER = (
    "【冲突或不可用】相互矛盾或明显不可靠：保留疑点，**不得擅自选一边**写进正文。"
)

# 使用状态标签。**保留事实级 status 前缀**（如 [partial]），
# 以便 evidence_scope 的分状态计数与「状态可见」这一既有契约继续成立。
_LEADS_FACT_TAG = "线索性参考｜可参考，勿当事实"
_CONFLICT_FACT_TAG = "冲突或不可用｜保留疑点，不得择一"


def _usage_state(status: str, has_conflict: bool = False) -> str:
    """把现有事实级 status 映射为「材料使用状态」。

    刻意**不做**来源评分、风险分类或主观断言检测：
    supported → usable；partial → leads；
    conflicting/contradicted/unverified → conflicted。
    """
    st = str(status or "").strip().lower()
    if has_conflict or st in ("conflicting", "contradicted", "unverified"):
        return _USAGE_CONFLICTED
    if st == "supported":
        return _USAGE_USABLE
    if st == "partial":
        return _USAGE_LEADS
    return _USAGE_CONFLICTED


def _item_usage_state(item: Any) -> str:
    conflicts = list(getattr(item, "conflicts", None) or [])
    return _usage_state(
        str(getattr(item, "status", "") or ""), has_conflict=bool(conflicts)
    )


def _finding_usage_state(finding: Any) -> str:
    oq = [str(x) for x in list(getattr(finding, "open_questions", None) or [])]
    has_conflict = any("冲突" in q for q in oq)
    return _usage_state(
        str(getattr(finding, "support_status", "") or ""), has_conflict=has_conflict
    )


def _format_finding_source_anchor_line(src: Any) -> Optional[str]:
    """格式化单条来源，并校验**输出串**仍含可核对标识与正文线索。

    URL 不截断。title/excerpt 截断后必须仍非空（若原始非空）。
    不接受占位式空输出。失败返回 None（该来源不可作锚点）。
    """
    kind = str(getattr(src, "kind", "") or "").strip() or "unknown"
    title_raw = str(getattr(src, "title", "") or "").strip()
    title = _clip(title_raw, 50) if title_raw else ""
    if title_raw and not title:
        return None
    url = str(getattr(src, "url", "") or "").strip()  # 永不截断 URL
    excerpt_raw = str(getattr(src, "relevant_excerpt", "") or "").strip()
    excerpt = (
        _clip(excerpt_raw, _EXTERNAL_EXCERPT_LIMIT) if excerpt_raw else ""
    )
    if excerpt_raw and not excerpt:
        return None

    has_id = bool(url or title)
    has_body = (kind == "page_excerpt") or bool(excerpt)
    if not has_id or not has_body:
        return None

    line = f"      · [{kind}] {title}"
    if url:
        line += f" — {url}"
    if excerpt:
        line += f"\n        原文：{excerpt}"

    # 核对格式化后的实际输出，而非仅原始字段存在
    if url and url not in line:
        return None
    if (not url) and title and title not in line:
        return None
    if excerpt and excerpt not in line:
        return None
    if kind == "page_excerpt" and not excerpt and "page_excerpt" not in line:
        return None
    return line


def _finding_label(finding: Any) -> str:
    did = str(getattr(finding, "direction_id", "") or "").strip() or "?"
    subj = _clip(str(getattr(finding, "subject_label", "") or "").strip(), 60)
    return f"{did}" + (f"｜{subj}" if subj else "")


def _build_strong_evidence_anchor(
    finding: Any, *, body_limit: int = _FINDING_ANCHOR_BODY_LIMIT
) -> Optional[str]:
    """构造不可半截的强锚点：强标签 + 短发现 + 已校验来源行。

    若格式化后来源无法满足证据门槛，返回 None（不得输出可作事实依据）。
    """
    src_lines: List[str] = []
    for src in list(getattr(finding, "sources", None) or [])[:_EXTERNAL_MAX_SOURCES]:
        line = _format_finding_source_anchor_line(src)
        if line:
            src_lines.append(line)
    if not src_lines:
        return None

    label = _finding_label(finding)
    parts = [f"  - [{_STRONG_FACT_TAG}] {label}"]
    body = _clip(str(getattr(finding, "finding", "") or "").strip(), body_limit)
    if body:
        parts.append(f"\n    · 发现：{body}")
    parts.append("\n" + "\n".join(src_lines))
    text = "".join(parts)
    # 最终自检：强标签与全部已校验来源行仍完整在输出中
    if _STRONG_FACT_TAG not in text:
        return None
    for sl in src_lines:
        if sl not in text:
            return None
    return text


def _strong_optional_tail(finding: Any) -> str:
    """强锚点之外的可选尾部：使用边界 / 待核实 / 可改写草稿。"""
    parts: List[str] = []
    hint = str(getattr(finding, "usage_hint", "") or "").strip()
    if hint:
        parts.append(f"\n    · 使用边界：{_clip(hint, 160)}")
    oq = [
        _clip(str(x), 100)
        for x in list(getattr(finding, "open_questions", None) or [])[:3]
        if str(x).strip()
    ]
    if oq:
        parts.append("\n    · 待核实：" + "；".join(oq))
    snippet = str(getattr(finding, "usable_snippet", "") or "").strip()
    if snippet:
        parts.append(f"\n    · 可改写草稿：{_clip(snippet, 160)}")
    return "".join(parts)


def _render_usage_finding_parts(
    finding: Any, *, forced_tag: str = ""
) -> Tuple[str, List[Tuple[str, str]], List[Tuple[str, int]]]:
    """三态渲染（findings 侧）：按使用状态给标签，并保留来源原文摘录。

    · 线索性参考（leads）      —— 保留原料与出处，标明「可参考，勿当事实」
    · 冲突或不可用（conflicted）—— 保留双方来源，标明「不得择一」

    两者都**不得**出现「可作事实依据」。

    返回：(头部「状态标签+标签+主体」, 来源组 [(来源标识行, 摘录行)],
          附加片段 [(文本, 降级 rank)])
    """
    state = _finding_usage_state(finding)
    status = str(getattr(finding, "support_status", "") or "unverified")
    # 「伪 supported」：状态标 supported 但证据字段不足 → 明确说明，不装作冲突
    pseudo = status == "supported" and not _finding_is_effective_supported(finding)
    if forced_tag:
        tag = forced_tag
    elif pseudo:
        tag = f"{status}｜状态与证据不一致，按线索性参考处理"
    elif state == _USAGE_LEADS:
        tag = f"{status}｜{_LEADS_FACT_TAG}"
    else:
        tag = f"{status}｜{_CONFLICT_FACT_TAG}"
    label = _finding_label(finding)
    head = f"  - [{tag}] {label}"
    # 防御：非强段不得残留强事实语义
    if _STRONG_FACT_TAG in head or "可作事实依据" in head:
        head = head.replace(_STRONG_FACT_TAG, _DEMOTE_BUDGET_TAG).replace(
            "可作事实依据", "不得作为正文事实"
        )
    # ── 来源优先（P0-1）───────────────────────────────────────────
    # 顺序：状态标签+主体 → 来源标识 → 关键摘录 → 线索摘要 → 用法。
    # 来源与摘录必须排在「线索摘要/使用边界/待核实」**之前**，
    # 否则尾部整体截断会把 URL 与原文摘录整段裁掉。
    src_groups = _format_weak_source_lines(
        list(getattr(finding, "sources", None) or [])
    )
    extras: List[Tuple[str, int]] = []
    finding_txt = _clip(str(getattr(finding, "finding", "") or "").strip(), 120)
    if finding_txt:
        extras.append((f"\n    · 线索摘要：{finding_txt}", 1))
    hint = str(getattr(finding, "usage_hint", "") or "").strip()
    if hint:
        extras.append((f"\n    · 使用边界：{_clip(hint, 140)}", 2))
    oq = [
        _clip(str(x), 100)
        for x in list(getattr(finding, "open_questions", None) or [])[:3]
        if str(x).strip()
    ]
    if oq:
        extras.append(("\n    · 待核实：" + "；".join(oq), 2))
    if state == _USAGE_LEADS:
        extras.append(("\n    · 用法：可作选题与背景参考，不得写成确定事实", 2))
    else:
        extras.append(("\n    · 用法：保留疑点，双方说法并列，不得择一写死", 2))
    return head, src_groups, extras


def _render_usage_finding_line(finding: Any, *, forced_tag: str = "") -> str:
    """三态渲染：按使用状态给标签，并保留来源原文摘录（纯文本视图）。

    保留本函数是为了兼容既有调用方；新代码请用
    `_render_usage_finding_parts` 拿到可降级的结构化片段。
    """
    head, src_groups, extras = _render_usage_finding_parts(
        finding, forced_tag=forced_tag
    )
    parts = [head]
    if src_groups:
        parts.append("\n" + "\n".join(g for g, _e in src_groups))
    parts.extend(t for t, _r in extras)
    return "".join(parts)


def build_content_findings_reference_block(
    findings: Sequence[Any],
    *,
    budget: int = DEFAULT_EXTERNAL_BLOCK_BUDGET,
) -> str:
    """组装 content_findings 材料块（Writer/讨论共享边界）。

    **三段式**（按使用方式分）：
      · 可直接陈述   —— 有可靠依据，可作正文事实依据，保留来源与原文摘录
      · 线索性参考   —— 可用于启发选题、补充背景与表达角度；不得直接当成确定事实
      · 冲突或不可用 —— 保留疑点，不得擅自选一边写进正文

    有效 supported：以「证据锚点」为不可半截单元（强标签+短发现+已校验来源）。
    锚点装不下则整条降级，绝不输出半截「可作事实依据」。
    """
    header = "【内容发现（content_findings）】"
    rows = list(findings or [])
    if not rows:
        return f"{header}\n（本次没有内容发现。）"

    strong: List[Any] = []
    leads: List[Any] = []
    conflicted: List[Any] = []
    for f in rows:
        state = _finding_usage_state(f)
        effective = _finding_is_effective_supported(f)
        if state == _USAGE_USABLE and effective:
            strong.append(f)
        elif state == _USAGE_LEADS:
            leads.append(f)
        elif state == _USAGE_USABLE and not effective:
            # 「伪 supported」：状态标 supported 但证据字段不足
            # → 归入线索性参考（不是冲突：并没有来源互相矛盾）
            leads.append(f)
        else:
            conflicted.append(f)

    intro = (
        "以下为内容研究方向的发现，按使用方式分三段："
        "「可直接陈述」可作为正文事实依据，但不得超出来源支持范围；"
        "「线索性参考」可用于启发选题、补充背景与表达角度，"
        "但不得直接当成确定事实；"
        "「冲突或不可用」保留疑点，不得擅自选一边写进正文。"
    )
    header_len = len(header) + 1
    intro_len = len(intro) + 1
    lines: List[str] = [intro]
    used = header_len + intro_len
    kept = 0

    # ── 预算切分：先给弱段留出保底份额 ────────────────────────────
    # 否则 Pass 2 的「用剩余预算加长强条」会把弱段全部挤掉
    # （此前 T3 案例里 Hiraeth 条目就是这样丢失的）。
    n_weak_total = len(leads) + len(conflicted)
    strong_cap = budget
    weak_budget = 0
    if n_weak_total:
        # 预算**固定切分**：弱段拿一份保底，强段拿剩下的。
        # 否则 Pass 2「用剩余预算加长强条」会随 budget 变大而吃掉更多，
        # 弱段反而装不下（预算越大越少条目，行为非单调）。
        # 注意：保底份额只与**弱条目数**有关；强段没有条目时，
        # 它预留的额度必须还回来（否则弱段凭空少掉一半预算）。
        avail = max(0, budget - header_len - intro_len)
        weak_budget = int(avail * 0.45)
        strong_cap = max(0, budget - weak_budget)
        if not strong:
            # 没有强条目 → 强段额度全部让给弱段
            strong_cap = budget
            weak_budget = avail

    # ── Pass 1：FIFO 完整安置强锚点；装不下 / 格式化失败 → 降级弱段 ──
    placed: List[Tuple[Any, str]] = []  # (finding, text)
    demoted: List[Tuple[Any, str]] = []  # (finding, forced_tag)

    if strong:
        sec = _SECTION_USABLE_HEADER
        if used + len(sec) + 1 <= strong_cap:
            lines.append(sec)
            used += len(sec) + 1

    for f in strong:
        core = _build_strong_evidence_anchor(f, body_limit=_FINDING_ANCHOR_BODY_LIMIT)
        if core is None:
            demoted.append((f, _DEMOTE_FORMAT_TAG))
            continue
        need = len(core) + 1  # 与 lines 之间的换行
        if used + need > strong_cap:
            demoted.append((f, _DEMOTE_BUDGET_TAG))
            continue
        placed.append((f, core))
        used += need
        kept += 1

    # ── Pass 2：剩余预算扩展已安置强条（加长正文 → 可选尾部）──
    for idx, (f, text) in enumerate(list(placed)):
        avail = strong_cap - used
        if avail <= 0:
            break
        # 加长发现正文（重建锚点，来源不变）
        longer = _build_strong_evidence_anchor(
            f, body_limit=_EXTERNAL_CONCLUSION_LIMIT
        )
        if longer and len(longer) > len(text):
            gain = len(longer) - len(text)
            if gain <= avail:
                placed[idx] = (f, longer)
                used += gain
                text = longer
                avail = strong_cap - used
        # 追加 hint / oq / snippet（不得回切 core）
        if avail <= 0:
            continue
        tail = _strong_optional_tail(f)
        if not tail:
            continue
        if len(tail) <= avail:
            placed[idx] = (f, text + tail)
            used += len(tail)
        # 尾部装不下则整段省略，绝不截断 core

    # 将已安置强条写入 lines
    for _f, text in placed:
        lines.append(text)

    # ── Pass 3：段二（线索性参考）与段三（冲突或不可用）只用剩余预算 ──
    # 三态分头呈现，让 Writer 能分辨「可参考」与「不得择一」。
    leads_queue: List[Tuple[Any, str]] = [(f, "") for f in leads]
    leads_queue.extend(demoted)
    conflict_queue: List[Tuple[Any, str]] = [(f, "") for f in conflicted]

    # 两段共享剩余预算：先按总条目数均分，避免先到的段把预算吃光、
    # 后面的段整段丢失（此前 Hiraeth 条目就是这样被挤掉的）。
    total_weak = len(leads_queue) + len(conflict_queue)
    if total_weak:
        # 弱段用**固定份额**（不随强段实际占用而变），保证弱条目不消失。
        weak_remaining = weak_budget
        # 每段标题各占一份，其余按条目数均分
        header_cost = 0
        if leads_queue:
            header_cost += len(_SECTION_LEADS_HEADER) + 1
        if conflict_queue:
            header_cost += len(_SECTION_CONFLICT_HEADER) + 1
        per_item = max(80, (weak_remaining - header_cost) // total_weak)
        per_item = min(per_item, max(80, weak_remaining))

        # 两段共享**递减**预算：前一段用掉的必须从 weak_remaining 里扣掉，
        # 否则后一段（冲突段）会因前一段吃光额度而整段消失。
        weak_remaining = weak_budget
        weak_omitted: List[str] = []

        # 先统一组装，再统一分配额度（与 items 段同一套分配器，
        # 避免两处逻辑分叉）。分配器保证每条至少保住「头部 + 一条来源标识」，
        # 冲突段（排在前面的线索段之后）因此不会被整段挤掉。
        _prepared: List[Tuple[str, List[Tuple[str, str]], List[Tuple[str, int]]]] = []
        _prepared_ids: List[str] = []
        _prepared_secs: List[str] = []
        for queue, sec_header in (
            (leads_queue, _SECTION_LEADS_HEADER),
            (conflict_queue, _SECTION_CONFLICT_HEADER),
        ):
            for f, forced in queue:
                head, src_groups, extras = _render_usage_finding_parts(
                    f, forced_tag=forced
                )
                if "可作事实依据" in head:
                    # 硬防御：非强段不得出现强事实标签
                    continue
                _prepared.append((head, src_groups, extras))
                _prepared_ids.append(str(getattr(f, "direction_id", "") or "?"))
                _prepared_secs.append(sec_header)

        _limits = _alloc_weak_limits(_prepared, max(0, weak_remaining - header_cost))
        _header_emitted = set()
        for (head, src_groups, extras), item_limit, fid, sec_header in zip(
            _prepared, _limits, _prepared_ids, _prepared_secs
        ):
            if item_limit <= 0:
                weak_omitted.append(fid)
                continue
            # 逆序降级：优先保住来源标识与摘录，其次才是线索摘要
            shrunk, _dropped = _shrink_weak_block(
                head=head,
                src_groups=src_groups,
                extras=extras,
                limit=item_limit,
            )
            if shrunk is None:
                weak_omitted.append(fid)
                continue
            if "可作事实依据" in shrunk:
                continue
            need = len(shrunk) + 1 + (
                0 if sec_header in _header_emitted else len(sec_header) + 1
            )
            if used + need > budget:
                # 本段放不下了：整条省略（禁止半截强标签，此处本就无强标签）
                weak_omitted.append(fid)
                continue
            if sec_header not in _header_emitted:
                lines.append(sec_header)
                used += len(sec_header) + 1
                _header_emitted.add(sec_header)
            lines.append(shrunk)
            used += len(shrunk) + 1
            kept += 1
            weak_remaining = max(0, weak_remaining - len(shrunk) - 1)

        if weak_omitted:
            _omit_ids = list(dict.fromkeys(weak_omitted))
            _omit_note = (
                f"（因长度上限省略 {len(_omit_ids)} 条：{'、'.join(_omit_ids[:6])}）"
            )
            if used + len(_omit_note) + 1 <= budget:
                lines.append(_omit_note)
                used += len(_omit_note) + 1

    if kept == 0:
        return f"{header}\n（内容发现块预算过小，本次未能保留条目；共 {len(rows)} 条。）"
    body = "\n".join(lines)
    out = f"{header}\n{body}"
    # 不在此横切 out：装配阶段 used 已受 budget 约束，避免半截「可作事实依据」
    return out


def compose_external_reference_material(
    block: Any,
    *,
    for_writer: bool = True,
    budget: int = DEFAULT_EXTERNAL_BLOCK_BUDGET,
) -> str:
    """组合 content_findings + items 分区材料；永不输出 research_meta。

    for_writer=True：不注入 research_advice 全文。
    for_writer=False（讨论）：可附极短研究建议。
    仅 items 时退回原 build_external_reference_block 行为（含原 header）。
    """
    findings = list(getattr(block, "content_findings", None) or [])
    items = list(getattr(block, "items", None) or [])
    if not findings and not items:
        return ""

    if findings and not items:
        text = build_content_findings_reference_block(findings, budget=budget)
    elif items and not findings:
        text = build_external_reference_block(items, budget=budget)
    else:
        # 双通道：findings 优先保住证据；总预算略放大以免两区互相挤掉 URL/摘录
        dual_budget = min(int(budget * 1.45), budget + 700)
        find_budget = max(720, int(dual_budget * 0.68))
        find_text = build_content_findings_reference_block(findings, budget=find_budget)
        # findings 段**按实际占用**结算：没用掉的额度留给 items 段，
        # 否则 findings 空置的预算会让 items 段（主张核验）被挤到放不下来源。
        item_budget = max(320, dual_budget - len(find_text))
        item_raw = build_external_reference_block(items, budget=item_budget)
        if item_raw.startswith(EXTERNAL_BLOCK_HEADER):
            item_text = "【主张核验（items）】" + item_raw[len(EXTERNAL_BLOCK_HEADER) :]
        else:
            item_text = "【主张核验（items）】\n" + item_raw
        text = find_text.rstrip() + "\n\n" + item_text.lstrip()

    if not for_writer:
        advice = str(getattr(block, "research_advice", "") or "").strip()
        if advice:
            text = (
                text.rstrip()
                + "\n\n【研究建议（非事实，仅供讨论）】\n"
                + _clip(advice, 280)
            )
    # 硬隔离：材料中不得出现观测键名（防御）
    for banned in (
        "finish_observability",
        "agent_tail_messages",
        "fact_block_context_fingerprint",
    ):
        if banned in text:
            text = text.replace(banned, "")
    return text


def build_external_reference_block(
    fact_items: Sequence[Any],
    *,
    budget: int = DEFAULT_EXTERNAL_BLOCK_BUDGET,
) -> str:
    """组装「外部事实参考」块（**三段式**：按使用方式分段）。

    **只接受 `ExternalFactItem`** —— 评论信号与笔记正文在类型层面无法进入此块。

    第一版 Writer 与 Critic **共享同一份**块（critic_and_revise 只有单一材料入口
    `audience_insights`，且 Direct 逐字复用 writer_result.audience_insights）。

    ── 为什么要分段 ────────────────────────────────────────────────
    人工审稿发现（医保异地就医案例）：`[partial]` 条目与 `[supported]` 条目
    用同一种格式渲染时，Writer 会摘出 partial 里「看起来确定」的那半句写进正文，
    同时丢掉两处关键限定：
      · 丢地域/版本限定（福建、泉州的地方规定被写成通用清单）
      · 丢未确认部分（条目本身 partial，正文只取已确认的那半句）
    Critic 抓到了但修不了（只判不改），所以必须在**建块阶段**就把两者分开。

    三段的语义边界：
      第一段（可直接陈述）      —— 有可靠依据，可作为正文事实依据，保留来源与原文摘录
      第二段（线索性参考）      —— 有一定参考价值但未充分核实；可用于启发选题、
                                  补充背景与表达角度；**不得**直接当成确定事实
      第三段（冲突或不可用）    —— 保留疑点与双方来源，**不得**擅自选一边写进正文

    status 语义（事实级）保持原样呈现：
      supported    已找到直接支持
      partial      只支持一部分
      contradicted 找到相反证据
      conflicting  可靠来源之间冲突
      unverified   当前没有足够证据（**不等于事实为假**）
    """
    header = EXTERNAL_BLOCK_HEADER
    if not fact_items:
        return f"{header}\n（本次没有进行外部事实核验。）"

    # 状态在前的条目优先（已核实的更可能被采用），同状态保持原顺序
    order = {
        "supported": 0,
        "partial": 1,
        "conflicting": 2,
        "contradicted": 3,
        "unverified": 4,
    }

    def _rank(item: Any) -> int:
        return order.get(str(getattr(item, "status", "") or ""), 5)

    items = sorted(list(fact_items), key=_rank)

    supported_items: List[Any] = []
    leads_items: List[Any] = []
    conflict_items: List[Any] = []
    for it in items:
        state = _item_usage_state(it)
        if state == _USAGE_USABLE:
            supported_items.append(it)
        elif state == _USAGE_LEADS:
            leads_items.append(it)
        else:
            conflict_items.append(it)

    intro = (
        "以下是本次核验到的公开来源事实。来源为「第三方笔记/评论」以外的公开网页，"
        "已按使用方式分三段："
        "「可直接陈述」有可靠依据，可作为正文事实依据；"
        "「线索性参考」有一定参考价值但未充分核实，"
        "可用于启发选题、补充背景与表达角度，但**不得**直接当成确定事实；"
        "「冲突或不可用」保留疑点，**不得擅自选一边**写进正文。"
        "引用时须尊重各条适用范围，不得补齐来源里没有的数字。"
    )

    # ── 预算分配：两段各自按条目数均分 ──────────────────────────────
    # 早期实现把整块预算当成「第一条的额度」：一条事实的完整块
    # （claim + conclusion + scope + 3 个来源含摘录）可长达 1400 字符，
    # 而总预算恰好也是 1400 → 第一条就吃掉全部，后续条目全被丢弃，
    # 表现为「研究拿到了证据，但材料块里一条都不剩」。
    # 改为：先按条目数均分，单条超出的部分截断，保证**每条都能进块**。
    header_len = len(header) + 1
    intro_len = len(intro) + 1
    total_remaining = max(0, budget - header_len - intro_len)

    # 弱状态段固定占预算的一部分（它不含摘录，单条短，但仍可能条目多）。
    # 若没有 supported 条目，预算全部给弱状态段，避免浪费。
    weak_items = leads_items + conflict_items
    if supported_items and weak_items:
        weak_share = int(total_remaining * 0.35)
    elif weak_items:
        weak_share = total_remaining
    else:
        weak_share = 0
    strong_share = total_remaining - weak_share

    lines: List[str] = [intro]
    used = header_len + intro_len
    kept = 0

    # ══════════════════════════════════════════════════════════════
    # 第一段：supported —— 可写入正文，保留来源与摘录
    # ══════════════════════════════════════════════════════════════
    if supported_items:
        sec = _SECTION_USABLE_HEADER
        if used + len(sec) + 1 <= budget:
            lines.append(sec)
            used += len(sec) + 1

    strong_per_item = (
        strong_share // len(supported_items) if supported_items else 0
    )
    strong_per_item = max(120, min(strong_per_item, max(0, strong_share)))

    for item in supported_items:
        status = str(getattr(item, "status", "") or "unverified")
        claim = _clip(str(getattr(item, "claim", "") or ""), 90)
        conclusion = _clip(
            str(getattr(item, "conclusion", "") or ""), _EXTERNAL_CONCLUSION_LIMIT
        )
        parts = [f"  - [{status}] {claim}"]
        if conclusion:
            parts.append(f"｜结论：{conclusion}")
        scope = str(getattr(item, "scope", "") or "").strip()
        if scope:
            parts.append(f"｜适用范围：{_clip(scope, 60)}")
        line = "".join(parts)

        src_lines: List[str] = []
        for src in list(getattr(item, "sources", []) or [])[:_EXTERNAL_MAX_SOURCES]:
            stype = str(getattr(src, "source_type", "") or "unknown")
            title = _clip(str(getattr(src, "title", "") or ""), 50)
            url = str(getattr(src, "url", "") or "").strip()
            excerpt = _clip(
                str(getattr(src, "relevant_excerpt", "") or ""), _EXTERNAL_EXCERPT_LIMIT
            )
            src_line = f"      · [{stype}] {title}"
            if url:
                src_line += f" — {url}"
            if excerpt:
                src_line += f"\n        原文：{excerpt}"
            src_lines.append(src_line)

        limits = [
            _clip(str(x), 100) for x in list(getattr(item, "limitations", []) or [])[:2]
        ]
        conflicts = [
            _clip(str(x), 100) for x in list(getattr(item, "conflicts", []) or [])[:2]
        ]

        block = line + ("\n" + "\n".join(src_lines) if src_lines else "")
        if limits:
            block += "\n      限制：" + "；".join(limits)
        if conflicts:
            block += "\n      冲突：" + "；".join(conflicts)

        # 单条按均分额度截断。**但强条目不得半截**：
        # 截断若切掉 URL/原文，会留下「有强标签、没证据」的残条
        # （Writer 会当成已核实事实）。因此：先缩结论，仍装不下就整条省略。
        if len(block) > strong_per_item:
            # ① 先尝试只保留 claim + scope + 来源行（缩掉结论）
            slim = line.split("｜结论：")[0] + (
                "\n" + "\n".join(src_lines) if src_lines else ""
            )
            if limits:
                slim += "\n      限制：" + "；".join(limits)
            if conflicts:
                slim += "\n      冲突：" + "；".join(conflicts)
            if len(slim) <= strong_per_item:
                block = slim
            else:
                # ② 来源行本身都装不下 → 整条省略（绝不半截强标签）
                continue

        if used + len(block) + 1 > budget:
            remain = budget - used - 1
            if remain >= 60:
                lines.append(_clip(block, remain))
                used = budget
                kept += 1
            break
        lines.append(block)
        used += len(block) + 1
        kept += 1

    # ══════════════════════════════════════════════════════════════
    # 第二段（线索性参考）与第三段（冲突或不可用）
    #   —— 保留结论摘要与来源摘录（原料与出处），但标明使用边界
    #
    # 预算规则（P0-2）：两段**共享同一份递减预算**（weak_remaining 逐段扣减），
    # 不再各自从完整份额起算 —— 否则前一段吃光预算，后一段整段消失。
    # 第三段（冲突）必须留痕：有预算时至少展示一条完整最小条目；
    # 实在放不下时必须写出未展示数量与原因，禁止静默消失。
    # ══════════════════════════════════════════════════════════════
    weak_remaining = max(0, weak_share)
    weak_omitted: List[str] = []  # 被省略的条目 id（degraded 留痕）

    # ── 公平分配（P0-2 根因）────────────────────────────────────
    # 旧实现按「段」各自从完整份额起算：线索段把 weak_share 吃光，
    # 冲突段因 `used + header > budget` 直接整段消失。
    # 现在按**条目**统一分配额度，两段共享同一份额度，
    # 冲突段因此天然保底（不靠特判、不靠硬编码条目）。
    _weak_headers = 0
    if leads_items:
        _weak_headers += len(_SECTION_LEADS_HEADER) + 1
    if conflict_items:
        _weak_headers += len(_SECTION_CONFLICT_HEADER) + 1
    _weak_avail = max(0, weak_remaining - _weak_headers)

    # ── 冲突段预留（P0-2 保底）────────────────────────────────────
    # 线索段条目可能很长，把 weak_share 吃光；那样冲突段连段头都放不下，
    # 就会**静默消失**——读者无法区分「没有冲突信息」与「有但被挤掉了」。
    # 因此先为冲突段预留一份额度（段头 + 至少一条最小条目 + 省略说明），
    # 线索段不得侵占。
    _conflict_reserve = 0
    if conflict_items:
        _conflict_reserve = min(
            weak_remaining // 2,
            len(_SECTION_CONFLICT_HEADER)
            + 1
            + 120  # 一条最小条目（头部 + 主张）
            + 60,  # 省略说明
        )

    # 先把每个弱条目组装成 (head, src_groups, extras)，再统一分配额度
    _prepared: List[Tuple[str, List[Tuple[str, str]], List[Tuple[str, int]]]] = []
    _prepared_ids: List[str] = []
    _prepared_tags: List[Tuple[str, str]] = []
    for _bucket, _tag, _usage in (
        (leads_items, _LEADS_FACT_TAG, "可作选题与背景参考，不得写成确定事实"),
        (
            conflict_items,
            _CONFLICT_FACT_TAG,
            "保留疑点，双方说法并列，不得择一写死",
        ),
    ):
        for item in _bucket:
            status = str(getattr(item, "status", "") or "unverified")
            claim = _clip(str(getattr(item, "claim", "") or ""), 90)
            scope = str(getattr(item, "scope", "") or "").strip()
            lims = [
                _clip(str(x), 120)
                for x in list(getattr(item, "limitations", []) or [])[:2]
            ]
            cfs = [
                _clip(str(x), 120)
                for x in list(getattr(item, "conflicts", []) or [])[:2]
            ]
            src_groups = _format_weak_source_lines(
                list(getattr(item, "sources", None) or [])
            )
            concl = _clip(
                str(getattr(item, "conclusion", "") or "").strip(),
                _EXTERNAL_CONCLUSION_LIMIT,
            )
            head, extras = _build_weak_item_parts(
                status=status,
                claim=_sanitize_weak_claim(claim),
                tag=_tag,
                src_groups=src_groups,
                conclusion=concl,
                usage=_usage,
                scope=scope,
                limits=lims,
                conflicts=cfs,
            )
            _prepared.append((head, src_groups, extras))
            _prepared_ids.append(str(getattr(item, "claim_id", "") or "?"))
            _prepared_tags.append((_tag, _usage))

    _limits = _alloc_weak_limits(_prepared, _weak_avail)

    # 段头在各自的首条之前插入（线索段 → 冲突段）
    _header_emitted = set()
    for idx, ((head, src_groups, extras), item_limit, claim_id) in enumerate(
        zip(_prepared, _limits, _prepared_ids)
    ):
        # 该条目所属段的段头（首次遇到该段时插入）
        _tag = _prepared_tags[idx][0]
        _sec = (
            _SECTION_LEADS_HEADER
            if _tag == _LEADS_FACT_TAG
            else _SECTION_CONFLICT_HEADER
        )
        if _sec not in _header_emitted:
            if used + len(_sec) + 1 > budget:
                weak_omitted.append(claim_id)
                continue
            lines.append(_sec)
            used += len(_sec) + 1
            _header_emitted.add(_sec)
        shrunk, _dropped_srcs = _shrink_weak_block(
            head=head,
            src_groups=src_groups,
            extras=extras,
            limit=item_limit,
        )
        if shrunk is None:
            # 整条装不下 → 省略并留痕（不留残缺 URL）
            weak_omitted.append(claim_id)
            continue
        # 线索段不得侵占为冲突段预留的额度（保证冲突段至少有位置出现）
        _is_leads = _tag == _LEADS_FACT_TAG
        _allow = budget - used - 1
        if _is_leads and _conflict_reserve:
            _allow = min(_allow, max(0, budget - _conflict_reserve - used - 1))
        if len(shrunk) + 1 > _allow:
            weak_omitted.append(claim_id)
            continue
        lines.append(shrunk)
        used += len(shrunk) + 1
        kept += 1
        weak_remaining = max(0, weak_remaining - len(shrunk) - 1)

    # ── 冲突段保底（P0-2）──────────────────────────────────────
    # 空段不算修复成功：必须能区分「冲突信息确实没有」与「有但渲染时丢了」。
    # 判据：冲突段头是否真的带出**至少一条条目**（段头后面有条目行）。
    conflict_shown = 0
    _ci = _SECTION_CONFLICT_HEADER
    if _ci in lines:
        _ci_idx = lines.index(_ci)
        conflict_shown = sum(
            1 for ln in lines[_ci_idx + 1 :] if ln.lstrip().startswith("- [")
        )
    if conflict_items and conflict_shown == 0:
        note = (
            f"（冲突或不可用条目本次未能展示，共 {len(conflict_items)} 条；"
            "原因：材料块长度预算不足。）"
        )
        if used + len(note) + 1 <= budget:
            lines.append(note)
            used += len(note) + 1
        else:
            # 连省略说明都放不下 → 从已渲染内容里**回收**空间：
            # 丢掉最后一个弱条目，换取冲突段的说明位置。
            # （说明比条目更重要：没有说明，读者会误以为「本来就没有冲突」）
            while lines and used + len(note) + 1 > budget:
                _last = lines.pop()
                used -= len(_last) + 1
                if _last.lstrip().startswith("- ["):
                    kept = max(0, kept - 1)
            if used + len(note) + 1 <= budget:
                lines.append(note)
                used += len(note) + 1
            else:
                weak_omitted.extend(
                    str(getattr(it, "claim_id", "") or "?") for it in conflict_items
                )

    if weak_omitted:
        _omit_ids = list(dict.fromkeys(weak_omitted))
        _omit_note = (
            f"（因长度上限省略 {len(_omit_ids)} 条：{'、'.join(_omit_ids[:6])}）"
        )
        if used + len(_omit_note) + 1 <= budget:
            lines.append(_omit_note)
            used += len(_omit_note) + 1

    if kept == 0:
        # 预算实在太小，连一条都放不下：给出明确说明而不是静默丢弃。
        return f"{header}\n（外部事实块长度预算过小，本次未能保留条目；共 {len(items)} 条待用。）"

    body = "\n".join(lines)
    out = f"{header}\n{body}"
    if len(out) > budget:
        # **不横切字符串**：直接截断会把 URL 切成残缺串。
        # 改为逐行丢弃（保留完整行），直到装得下。
        _ls = out.split("\n")
        while len(_ls) > 1 and len("\n".join(_ls)) > budget:
            # 丢掉最后一条**完整行**（不切内容）
            _ls.pop()
        out = "\n".join(_ls)
        if len(out) > budget:
            out = out[: max(0, budget - 1)].rstrip() + "…"
    return out


def _format_weak_source_lines(sources: Sequence[Any]) -> List[Tuple[str, str]]:
    """把来源渲染成「来源标识行 + 原文摘录」两组。

    来源标识行 = `[kind] 标题 — 完整URL`：**URL 永不截断**，
    也不允许被通用尾部截断器裁成残缺 URL。
    返回 [(来源标识行, 摘录正文 or "")]，摘录正文不含缩进与「原文：」前缀，
    以便降级时按实际额度**缩短摘录**而不是整段丢弃。
    """
    groups: List[Tuple[str, str]] = []
    for src in list(sources or [])[:_EXTERNAL_MAX_SOURCES]:
        url = str(getattr(src, "url", "") or "").strip()
        title = _clip(str(getattr(src, "title", "") or ""), 50)
        kind = str(getattr(src, "kind", "") or "search_snippet")
        if not (url or title):
            continue
        head = f"      · [{kind}] {title}"
        if url:
            head += f" — {url}"
        excerpt = str(getattr(src, "relevant_excerpt", "") or "").strip()
        # 完整性自检：URL 必须完整出现在渲染结果里
        if url and url not in head:
            continue
        groups.append((head, excerpt))
    return groups


def _render_weak_source_group(head: str, excerpt: str) -> str:
    """渲染一组来源：来源标识行 + （可选）原文摘录行。"""
    if not excerpt:
        return head
    return f"{head}\n        原文：{excerpt}"


def _build_weak_item_parts(
    *,
    status: str,
    claim: str,
    tag: str,
    src_groups: Sequence[Tuple[str, str]],
    conclusion: str = "",
    usage: str = "",
    scope: str = "",
    limits: Sequence[str] = (),
    conflicts: Sequence[str] = (),
) -> Tuple[str, List[Tuple[str, int]]]:
    """按**来源优先**顺序组装弱状态条目块。

    顺序：状态标签+主张 → 来源标识 → 关键摘录 → 结论摘要 → 用法/适用范围。

    返回：(头部「状态标签+主张」, 附加片段列表 [(文本, 降级 rank)])
    rank 越小越先被丢弃：结论摘要=1，用法/限制/冲突=2，适用范围=3。
    """
    head = f"  - [{status}｜{tag}] 主张：{claim}"
    extras: List[Tuple[str, int]] = []
    if conclusion:
        extras.append((f"\n    · 结论摘要：{conclusion}", 1))
    if usage:
        extras.append((f"\n    · 用法：{usage}", 2))
    # 适用范围**不截断到 60 字** —— 地域/版本限定正是关键信息
    if scope:
        extras.append((f"\n    · 适用范围：{_clip(scope, 200)}", 3))
    if limits:
        extras.append(("\n    · 本次限制：" + "；".join(limits), 2))
    if conflicts:
        extras.append(("\n    · 来源冲突：" + "；".join(conflicts), 2))
    return head, extras


def _alloc_weak_limits(
    prepared: Sequence[Tuple[str, Sequence[Tuple[str, str]], Sequence[Tuple[str, int]]]],
    avail: int,
) -> List[int]:
    """为弱条目分配渲染额度。

    规则（按优先级）：
      1. 每条先保底拿到「最小可识别形态」的额度：
         头部（状态标签+主张）+ **一条来源标识行**（URL 完整）。
         没有来源的条目只需头部。
      2. 保底装不下时，从**前面的条目**（线索段）开始压缩，
         末尾的条目（冲突段）优先保住 —— 冲突信息最不该被挤掉。
      3. 保底装得下时，剩余额度在所有条目之间**均分**。

    这样避免了「均分额度小于单条来源长度 → URL 全被丢掉」的问题。
    """
    n = len(prepared)
    if n == 0:
        return []
    minimal: List[int] = []
    for head, groups, _extras in prepared:
        base = len(head) + 1
        if groups:
            base += len(groups[0][0]) + 1
        minimal.append(base)
    total = sum(minimal)
    if total <= avail:
        limits = list(minimal)
        extra = avail - total
        base_add = extra // n
        rem = extra % n
        for i in range(n):
            limits[i] += base_add
        for i in range(rem):
            limits[i] += 1
        return limits
    # 保底装不下 → 从前到后压缩（末尾条目优先保住完整来源）
    limits = list(minimal)
    over = total - avail
    for i in range(n):
        if over <= 0:
            break
        floor = len(prepared[i][0]) + 1  # 至少保住头部
        reducible = max(0, limits[i] - floor)
        d = min(reducible, over)
        limits[i] -= d
        over -= d
    return limits


def _shrink_excerpts_to_fit(
    groups: List[Tuple[str, str]],
    limit: int,
    head: str,
    extras: List[Tuple[str, int]],
) -> List[Tuple[str, str]]:
    """按可用额度**缩短摘录**，而不是丢来源。

    URL 是来源身份（不可丢），摘录是可压缩的原文证据。
    缩短后仍保留连续、有上下文的片段（见 `_clip_excerpt`）。
    """
    if not groups:
        return groups

    def _size(gs: List[Tuple[str, str]]) -> int:
        parts = [head]
        if gs:
            parts.append(
                "\n" + "\n".join(_render_weak_source_group(g, e) for g, e in gs)
            )
        for text, _r in extras:
            parts.append(text)
        return len("".join(parts))

    out = list(groups)
    # 逐轮把最长的摘录压到当前允许的长度
    for _round in range(12):
        if _size(out) <= limit:
            return out
        over = _size(out) - limit
        idx = max(range(len(out)), key=lambda i: len(out[i][1]))
        excerpt = out[idx][1]
        if not excerpt:
            # 该组没有摘录：改压下一组；若都没有则跳出
            if not any(e for _g, e in out):
                break
            out.sort(key=lambda g: len(g[0]) + len(g[1]), reverse=True)
            continue
        target = max(40, len(excerpt) - over)
        if target >= len(excerpt):
            break
        out = list(out)
        out[idx] = (out[idx][0], _clip_excerpt(excerpt, target))
    return out


def _shrink_weak_block(
    *,
    head: str,
    src_groups: Sequence[Tuple[str, str]],
    extras: Sequence[Tuple[str, int]],
    limit: int,
) -> Tuple[Optional[str], List[str]]:
    """把弱条目块压进 limit 字符：**逆序降级**，来源标识优先保留。

    降级顺序（从先丢到最后丢）：
      1. 结论摘要（extras rank=1）
      2. 关键摘录（只留来源标识行，URL 完整）
      3. 用法/限制/冲突等说明（extras rank=2,3）
      4. 适用范围（extras rank=4）
      5. 来源标识行本身（**整条丢弃**，绝不截半 URL）

    若压到只剩「状态标签+主张」仍装不下 → 返回 (None, ...) 表示整条省略，
    绝不留下半截 URL 或半截标签。

    src_groups: [(来源标识行, 摘录行 or "")]；extras: [(文本, 降级 rank)]
    返回：(渲染文本 or None, 被丢弃的来源标识行列表)
    """
    if limit <= 0:
        return None, []
    groups = [g for g in src_groups]
    extra_list = [(t, r) for t, r in extras]
    dropped: List[str] = []

    def _render(gs: List[Tuple[str, str]]) -> str:
        parts = [head]
        if gs:
            parts.append(
                "\n"
                + "\n".join(
                    _render_weak_source_group(g, e) for g, e in gs
                )
            )
        for text, _r in extra_list:
            parts.append(text)
        return "".join(parts)

    if len(_render(groups)) <= limit:
        return _render(groups), dropped

    # ① 先丢结论摘要（rank 1）：结论是整理后的解释，摘录是原文证据。
    extra_list = [(t, r) for t, r in extra_list if r != 1]
    if len(_render(groups)) <= limit:
        return _render(groups), dropped

    # ② **缩短摘录**而不是丢来源：URL 是来源身份，摘录可以变短。
    #    摘录缩短后仍保留连续、有上下文的原文片段。
    groups = _shrink_excerpts_to_fit(groups, limit, head, extra_list)
    if len(_render(groups)) <= limit:
        return _render(groups), dropped

    # ③ 按 rank 丢其它说明（用法/限制/冲突 → 适用范围）
    for rank in (2, 3, 4):
        extra_list = [(t, r) for t, r in extra_list if r != rank]
        if len(_render(groups)) <= limit:
            return _render(groups), dropped

    # ④ 仍装不下 → **整条丢弃来源**（来源标识 + 摘录一起丢），
    #    优先丢最长的来源组；保留的来源必须带原文依据才有核对价值。
    while groups and len(_render(groups)) > limit:
        groups.sort(key=lambda g: len(g[0]) + len(g[1]), reverse=True)
        dropped.append(groups.pop(0)[0])

    if groups and len(_render(groups)) <= limit:
        return _render(groups), dropped

    # ⑤ 摘录可丢（来源标识行必须保留）
    groups = [(g, "") for g, _e in groups]
    if len(_render(groups)) <= limit:
        return _render(groups), dropped

    # ⑥ 来源标识行本身也装不下 → 逐条丢弃**最长**的（整条丢，不截半 URL）
    while groups:
        groups.sort(key=lambda g: len(g[0]), reverse=True)
        dropped.append(groups.pop(0)[0])
        if len(_render(groups)) <= limit:
            return _render(groups), dropped

    # ⑦ 连「状态标签+主张」都装不下 → 整条省略
    if len(head) <= limit:
        return head, dropped
    return None, dropped


def _sanitize_weak_claim(claim: str) -> str:
    """剥掉弱状态条目 claim 里的**举例清单**。

    核验目标（claim）本身常写成「…所需材料清单及办理时限，如发票、费用清单、病历、
    社保卡等」——后半截是**可搬运的具体清单**，正是 Writer 抄进正文的直接来源。
    这里只保留「在核验什么」，把「如…等」的举例部分去掉。

    保留的部分仍能让 Strategy 判断「存在口径差异、需提示读者核实本地要求」。
    """
    text = (claim or "").strip()
    if not text:
        return text
    # 「如…等」「例如…」「（如…）」等举例引导
    m = re.search(r"(?:如|例如|比如|诸如)\s*[（(]?", text)
    if m and m.start() > 0:
        head = text[: m.start()].rstrip("，,、；;。 ")
        # 举例前必须有实质内容，否则整条说明白
        return head if len(head) >= 6 else "（本次核验目标为一项具体清单/细节）"
    return text


def _as_block_text(value: Any) -> str:
    """把材料块规整为字符串。

    测试替身（MagicMock）或非字符串值一律忽略 —— 不能让它们污染材料包，
    也不能让它们在 join 时抛 TypeError。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return ""


def merge_material_blocks(
    content_material_block: str,
    audience_insight_block: str,
    external_reference_block: str = "",
) -> str:
    """把内容材料块、受众洞察块、外部事实块拼成 Writer 的材料上下文。

    三块**始终**以各自标题出现，保持物理分区；
    不做统一截断（各自预算已在各自构建时保证）。
    **不含**写法参考（写法参考仅进 Strategy，防双头指挥）。
    """
    parts = [
        _as_block_text(content_material_block),
        _as_block_text(audience_insight_block),
        _as_block_text(external_reference_block),
    ]
    return "\n\n".join(p for p in parts if p)


def merge_strategy_insight_blocks(
    content_material_block: str,
    audience_insight_block: str,
    style_reference_block: str = "",
    external_reference_block: str = "",
) -> str:
    """Strategy 侧材料：内容 → 外部事实 → 写法参考 → 受众。

    外部事实放在写法参考之前：Strategy 需要先知道哪些事实已核实、
    哪些只是部分支持、哪些仍不确定，才能决定文章结构与措辞强度。
    """
    parts = [
        _as_block_text(content_material_block),
        _as_block_text(external_reference_block),
        _as_block_text(style_reference_block),
        _as_block_text(audience_insight_block),
    ]
    return "\n\n".join(p for p in parts if p)


__all__ = [
    "AUDIENCE_BLOCK_HEADER",
    "CONTENT_BLOCK_HEADER",
    "DEFAULT_EXTERNAL_BLOCK_BUDGET",
    "DEFAULT_STYLE_REFERENCE_BUDGET",
    "EXTERNAL_BLOCK_HEADER",
    "STYLE_REFERENCE_BLOCK_HEADER",
    "build_audience_insight_block",
    "build_content_findings_reference_block",
    "build_content_material_block",
    "build_external_reference_block",
    "build_style_reference_block",
    "compose_external_reference_material",
    "merge_material_blocks",
    "merge_strategy_insight_blocks",
]
