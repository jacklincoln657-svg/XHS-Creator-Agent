"""
研究状态块构造：让 Material Chat / Conversation Memory 能看到**真实**研究结果。

## 为什么需要这个模块

S8 审计确认：`material_chat_service` 与 `conversation_memory` 都**不读**
`session.research_topics` ⇒ Agent 在结构上看不见 Findings、证据档位与缺口，
于是自行发明了页面上并不存在的 UI（「两栏」「素材卡」「草表」）。

## 三条硬约束

1. **只读 `session.research_topics`** —— 这是研究结果的**唯一**来源。
   不得从 `material_refs` 或笔记数量**推断**研究结论。
2. **无研究结果时必须显式说"没有"** —— 不能让 Agent 把普通采集材料
   误称为已形成的 Findings。
3. **只给基本情况，不灌原始证据** —— 支持/反面证据给**条数与档位**，
   证据原文仍走既有的证据下钻通道（`GET .../evidence/{fid}/{locator}`）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

# 单条发现进入上下文的最大长度（避免把整段正文灌进 Prompt）
_MAX_FINDING_TEXT = 220
_MAX_FINDINGS = 8


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _clip(text: str, n: int = _MAX_FINDING_TEXT) -> str:
    s = " ".join(str(text or "").split())
    if len(s) <= n:
        return s
    return s[: n - 1] + "…"


def _freshness_of(session: Dict[str, Any]) -> str:
    """研究结果新鲜度（fresh / stale / unknown）。

    ⚠️ 复用 `research_read_service._compute_freshness` —— **不复制**指纹算法，
    保证与读取路径（`GET .../research-topics`）永不漂移。
    ⚠️ 指纹算不出来时如实降级为 `unknown`，**不假装 fresh**。
    """
    try:
        from app.services.research import research_read_service

        stored = str(session.get("research_topics_input_fingerprint") or "").strip()
        return research_read_service._compute_freshness(session, stored)
    except Exception:  # noqa: BLE001
        return "unknown"


def research_state_snapshot(session: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """从 session 抽出**结构化**研究状态（供多处复用，避免各写一套口径）。

    返回字段：
    - `has_result`   —— 本轮是否已产生研究结果
    - `freshness`    —— fresh / stale / unknown
    - `summary`      —— 研究总体概括
    - `scope`        —— 材料范围（篇数、评论数、采样方式）
    - `findings`     —— 每条发现的**基本情况**（结论、支持条数、反面条数、档位、局限）
    - `limitations`  —— 本次研究的已知局限
    - `degraded`     —— 降级标记
    """
    sess = session if isinstance(session, dict) else {}
    topics = _as_dict(sess.get("research_topics"))
    has_result = bool(topics)

    if not has_result:
        return {
            "has_result": False,
            "freshness": "unknown",
            "summary": "",
            "scope": {},
            "findings": [],
            "findings_total": 0,
            "limitations": [],
            "degraded": [],
        }

    scope_raw = _as_dict(topics.get("scope"))
    raw_findings = [f for f in (topics.get("findings") or []) if isinstance(f, dict)]

    findings: List[Dict[str, Any]] = []
    for f in raw_findings[:_MAX_FINDINGS]:
        supporting = [x for x in (f.get("supporting_evidence") or []) if isinstance(x, dict)]
        counter = [x for x in (f.get("counter_evidence") or []) if isinstance(x, dict)]
        findings.append(
            {
                "finding_id": str(f.get("finding_id") or ""),
                "title": str(f.get("title") or ""),
                "finding": str(f.get("finding") or ""),
                "why": str(f.get("why") or ""),
                "kind": str(f.get("kind") or ""),
                "confidence_phrase": str(f.get("confidence_phrase") or ""),
                "evidence_strength": str(f.get("evidence_strength") or ""),
                "supporting_count": len(supporting),
                "counter_count": len(counter),
                "supporting_note_count": int(f.get("supporting_note_count") or 0),
                "note_count": int(f.get("note_count") or 0),
                "comment_evidence_count": int(f.get("comment_evidence_count") or 0),
                "limitations": str(f.get("limitations") or ""),
                "scope_hint": str(f.get("scope_hint") or ""),
            }
        )

    return {
        "has_result": True,
        "freshness": _freshness_of(sess),
        "summary": str(topics.get("summary") or ""),
        "scope": {
            "notes_used": int(scope_raw.get("notes_used") or 0),
            "comments_shown": scope_raw.get("comments_shown"),
            "sampling": str(scope_raw.get("sampling") or ""),
            "evidence_attribution_verified": bool(
                scope_raw.get("evidence_attribution_verified")
            ),
        },
        "findings": findings,
        "findings_total": len(raw_findings),
        "limitations": [str(x) for x in (topics.get("limitations") or [])],
        "degraded": [str(x) for x in (topics.get("degraded") or [])],
    }


def build_research_state_block(session: Optional[Dict[str, Any]]) -> str:
    """构造给 Material Chat 的**研究状态块**（Prompt 用）。

    ⚠️ 没有研究结果时，返回**明确声明"没有"**的文本 ——
    Agent 绝不能把普通采集材料误称为已形成的 Findings。
    """
    snap = research_state_snapshot(session)

    if not snap["has_result"]:
        return (
            "【当前研究状态】\n"
            "- 本轮**尚未产生研究发现**（没有 Findings）。\n"
            "- 目前手上只有采集到的参考笔记原文；这些是**原始材料**，"
            "**不是**研究结论。\n"
            "- 不得据此宣称已有研究结论、观点分布、证据强弱或争议归纳；"
            "材料里有评论就引用评论，但不要说成「研究发现」。\n"
            "- ⚠️ **当前证据缺口**：还没有形成研究结论。"
            "用户问「研究得怎么样」：如实说还在看材料/还没出结论，"
            "不要拿笔记条数冒充研究结果。"
        )

    lines: List[str] = ["【当前研究状态】"]

    summary = _clip(snap.get("summary") or "", 400)
    if summary:
        lines.append("- 总体概括：" + summary)

    scope = snap.get("scope") or {}
    scope_bits = []
    if scope.get("notes_used"):
        scope_bits.append("使用笔记 %s 篇" % scope["notes_used"])
    if scope.get("comments_shown") is not None:
        scope_bits.append("展示评论 %s 条" % scope["comments_shown"])
    if scope.get("sampling"):
        scope_bits.append("采样=%s" % scope["sampling"])
    if scope_bits:
        lines.append("- 材料范围：" + "，".join(scope_bits))

    freshness = snap.get("freshness")
    if freshness and freshness != "fresh":
        hint = {
            "stale": "这份结果对应的是**过去**的材料/需求，当前输入已变；"
            "若用户问最新情况，需说明可能已过时。",
            "unknown": "无法判定这份结果是否还对应当前输入（历史会话缺指纹）；"
            "陈述时保留不确定性。",
        }.get(freshness, "")
        if hint:
            lines.append("- ⚠️ 新鲜度：" + freshness + " —— " + hint)

    findings = snap.get("findings") or []
    total = snap.get("findings_total", len(findings))
    lines.append(
        "- 已形成研究发现 **%s 条**（下方列出最多 %s 条）。" % (total, _MAX_FINDINGS)
    )

    for i, f in enumerate(findings, start=1):
        title = _clip(f.get("title") or "", 60) or "（无标题）"
        body = _clip(f.get("finding") or "", _MAX_FINDING_TEXT)
        bits = []
        bits.append("支持证据 %s 条" % f["supporting_count"])
        bits.append("反面证据 %s 条" % f["counter_count"])
        if f.get("supporting_note_count"):
            bits.append("覆盖笔记 %s 篇" % f["supporting_note_count"])
        if f.get("comment_evidence_count"):
            bits.append("其中评论证据 %s 条" % f["comment_evidence_count"])
        if f.get("kind"):
            bits.append("类型=%s" % f["kind"])
        if f.get("evidence_strength"):
            bits.append("证据强度=%s" % f["evidence_strength"])
        if f.get("confidence_phrase"):
            bits.append("置信=%s" % _clip(f["confidence_phrase"], 40))
        lines.append(
            "  %d. [%s] %s\n     结论：%s\n     证据：%s"
            % (i, f.get("finding_id") or "-", title, body, "，".join(bits))
        )
        lim = _clip(f.get("limitations") or "", 160)
        if lim:
            lines.append("     局限：" + lim)

    if total > len(findings):
        lines.append("  （另有 %s 条未列出 —— 需要时让用户点名。）" % (total - len(findings)))

    counter_total = sum(f["counter_count"] for f in findings)
    if counter_total == 0:
        lines.append(
            "- ⚠️ **本次研究没有发现反面证据**。这不等于「没有争议」，"
            "只说明当前材料里没找到相反材料；不得据此断言「不存在反对意见」。"
        )

    lims = snap.get("limitations") or []
    if lims:
        lines.append("- 本次研究的已知局限：")
        for item in lims[:4]:
            lines.append("  · " + _clip(item, 120))

    degraded = snap.get("degraded") or []
    if degraded:
        lines.append("- ⚠️ 本次结果有降级项：" + "；".join(_clip(x, 80) for x in degraded[:3]))

    # ⚠️ **S8 批次 4 · 出口②**：把**证据缺口**显式列出来 ——
    #    Agent 必须能**如实说明证据不足和未覆盖内容**（计划 §7.3 第 2 条）。
    #    ⚠️ 只从研究结果自身推导（每条发现的 limitations + 全局 limitations），
    #    **不**臆测「还需要多少样本」。
    gaps = research_gaps(session)
    if gaps:
        lines.append("- 当前**证据缺口**（如实说明，不要回避）：")
        for g in gaps[:4]:
            lines.append("  · " + _clip(g, 120))

    lines.append(
        "- 陈述规则：**已确认的研究发现**（上方列出、可追溯到材料）"
        "与**尚未验证的推断**必须分开说。前者可作为结论讲；"
        "后者必须标明是推断、依据是什么、还缺什么。"
    )
    return "\n".join(lines)


def build_research_state_summary(session: Optional[Dict[str, Any]]) -> str:
    """**轻量**研究状态摘要（供 Conversation Memory 的标签块用）。

    ⚠️ 只给**计数与基本情况**，不灌发现正文、不灌原始证据。
    """
    snap = research_state_snapshot(session)
    if not snap["has_result"]:
        return "尚无研究发现（当前只有原始材料）"

    findings = snap.get("findings") or []
    total = snap.get("findings_total", len(findings))
    sup = sum(f["supporting_count"] for f in findings)
    ctr = sum(f["counter_count"] for f in findings)
    scope = snap.get("scope") or {}

    bits = ["研究发现 %s 条" % total]
    if scope.get("notes_used"):
        bits.append("用 %s 篇材料" % scope["notes_used"])
    bits.append("支持证据 %s 条" % sup)
    bits.append("反面证据 %s 条" % ctr)
    if snap.get("freshness") and snap["freshness"] != "fresh":
        bits.append("新鲜度=%s" % snap["freshness"])
    if not ctr:
        bits.append("无反面证据（不等于无争议）")
    return "，".join(bits)


def research_gaps(session: Optional[Dict[str, Any]]) -> List[str]:
    """当前**已知缺口**（供 Agent 理解研究还差什么）。

    ⚠️ 只从研究结果自身推导：
    - 没有研究结果 ⇒ 缺口是「还没有形成研究结论」；
    - 有研究结果 ⇒ 收集各家发现的局限、以及全局局限。
    """
    snap = research_state_snapshot(session)
    if not snap["has_result"]:
        return ["尚未形成研究结论"]

    gaps: List[str] = []
    for f in snap.get("findings") or []:
        lim = str(f.get("limitations") or "").strip()
        if lim:
            gaps.append(lim)
    for item in snap.get("limitations") or []:
        gaps.append(str(item))
    return gaps
