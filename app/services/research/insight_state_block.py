"""
洞察研究状态块构造（模块 C · P4）。

## 为什么需要这个模块

创作路径的 `research_state_block` 只读 `session.research_topics` ⇒
洞察路径**用不了**（洞察的结果在新研究报告 `report_layer.json`）。

而洞察聊天 Agent 必须能看见**自己的洞察报告** ——
否则用户在报告完成后追问「为什么」时，Agent 看不见任何发现，
只能凭空回答（这正是创作路径历史上「Agent 看不见 Findings ⇒ 发明虚构 UI」的根因）。

⇒ 本模块构造**洞察专属**的状态块。

## 与创作 `research_state_block` 的关系

| 项 | 创作 | 洞察 |
|---|---|---|
| 结果容器 | `research_topics` | **`report_layer.json`**（经 `insight_report_read`） |
| 结构 | findings（`rf_`） | **sections → themes**（章节 → 主题） |
| 下一步语义 | `next_actions`（去写稿） | **待解问题**（还想了解什么） |

## 三条硬约束

1. **只读新研究报告**（`report_layer.json`）—— 唯一权威来源，
   不得从笔记条数推断结论，**不得**回退旧 `exploration_report`。
2. **无报告时必须显式说「没有」** —— 不得把原始材料误称为研究发现。
3. **只给基本情况，不灌原始证据** —— 证据原文走既有的证据下钻通道。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.services.research.insight_report_read import session_report_context

# 单条主题正文的**压缩下限**：只有整体超预算时才逐级降到这个长度。
# ⚠️ 默认完整保留正文 —— 结论成立的条件、反例与分歧常在正文后半部分，
#    机械截断会让模型只看到结论、看不到边界。
_MIN_THEME_TEXT = 200
# 状态块总长上限：先尝试完整保留，超出后整体压缩（不逐条平均截断）。
_MAX_BLOCK_CHARS = 6000
# 局限 / 待解问题默认全列；只有超预算时才截断单条长度。
_MAX_BOUNDARY = 4
_BOUNDARY_TEXT = 120


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _clip(text: str, n: Optional[int] = None) -> str:
    s = " ".join(str(text or "").split())
    if n is None or len(s) <= n:
        return s
    return s[: n - 1] + "…"


def _ref_counts(source_refs: Any) -> Dict[str, int]:
    """来源条目计数（按 a/b/c 分组），只用于说明「综合了多少条分析结果」。"""
    refs = _as_dict(source_refs)
    return {
        key: len([x for x in (refs.get(key) or []) if str(x).strip()])
        for key in ("a", "b", "c")
    }


def insight_state_snapshot(session: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """从 session 抽出**结构化**洞察状态（供多处复用，避免各写一套口径）。

    ⚠️ 数据来源只有 :func:`insight_report_read.session_report_context`
    —— 与聊天上下文装配**同一个入口、同一个 run、同一份报告**。
    """
    sess = session if isinstance(session, dict) else {}
    ctx = session_report_context(sess)
    report = _as_dict(ctx.get("report"))

    if not report:
        return {
            "has_result": False,
            "run_id": str(ctx.get("run_id") or ""),
            "reason": str(ctx.get("reason") or ""),
            "summary": "",
            "sections": [],
            "open_questions": [],
            "limitations": [],
            "warnings": [],
            "layer_states": {},
        }

    sections: List[Dict[str, Any]] = []
    for section in report.get("sections") or []:
        if not isinstance(section, dict):
            continue
        themes: List[Dict[str, Any]] = []
        for theme in section.get("themes") or []:
            if not isinstance(theme, dict):
                continue
            themes.append(
                {
                    "title": str(theme.get("title") or ""),
                    "body": str(theme.get("body") or ""),
                    "source_counts": _ref_counts(theme.get("source_refs")),
                    "evidence_count": len(
                        [e for e in (theme.get("evidence_refs") or []) if str(e).strip()]
                    ),
                }
            )
        sections.append({"title": str(section.get("title") or ""), "themes": themes})

    return {
        "has_result": True,
        "run_id": str(ctx.get("run_id") or ""),
        "reason": "",
        "summary": str(report.get("summary") or ""),
        "sections": sections,
        "open_questions": [str(x) for x in (report.get("open_questions") or [])],
        "limitations": [str(x) for x in (report.get("limitations") or [])],
        "warnings": [str(x) for x in (report.get("warnings") or [])],
        "layer_states": _as_dict(report.get("layer_states")),
    }


def build_insight_state_block(session: Optional[Dict[str, Any]]) -> str:
    """构造给洞察聊天 Agent 的**研究状态块**（Prompt 用）。

    ⚠️ 没有研究报告时，返回**明确声明「没有」**的文本 ——
    Agent 绝不能把普通采集材料误称为已形成的洞察发现。
    """
    snap = insight_state_snapshot(session)

    if not snap["has_result"]:
        reason = snap.get("reason") or "本次会话还没有生成研究报告"
        return (
            "【当前洞察报告状态】\n"
            "- 本轮**尚未产生洞察报告**（没有研究发现）。原因：%s。\n"
            "- 目前手上只有采集到的原始笔记与评论；这些是**原始材料**，"
            "**不是**研究结论。\n"
            "- 不得据此宣称已有观点分布、证据强弱或争议归纳；"
            "材料里有评论就引用评论，但不要说成「洞察发现」。\n"
            "- ⚠️ **当前证据缺口**：还没有形成洞察结论。"
            "用户问「研究得怎么样」：如实说还在看材料/还没出结论，"
            "不要拿笔记条数冒充研究结果。" % reason
        )

    lines: List[str] = ["【当前洞察报告状态】"]
    if snap.get("run_id"):
        lines.append("- 报告编号：" + str(snap["run_id"]))

    summary = _clip(snap.get("summary") or "")
    if summary:
        lines.append("- 报告总览：" + summary)

    theme_total = sum(len(s["themes"]) for s in snap.get("sections") or [])
    lines.append(
        "- 报告结构：%s 个章节、%s 条主题（下方按章节列出主题标题与正文）。"
        % (len(snap.get("sections") or []), theme_total)
    )

    # ⚠️ 默认**完整**保留正文与边界；只有整体超预算时才逐级压缩，
    #    且压缩是**整体**行为（先长正文，再边界），不是每条平均砍一刀。
    for theme_cap, boundary_cap in (
        (None, None),
        (400, None),
        (_MIN_THEME_TEXT, _BOUNDARY_TEXT),
    ):
        text = _render(lines, snap, theme_cap=theme_cap, boundary_cap=boundary_cap)
        if len(text) <= _MAX_BLOCK_CHARS:
            return text
    return text


def _render(
    head: List[str],
    snap: Dict[str, Any],
    *,
    theme_cap: Optional[int],
    boundary_cap: Optional[int],
) -> str:
    """按给定压缩档位渲染状态块（档位为空 ⇒ 完整保留）。"""
    lines = list(head)
    for si, section in enumerate(snap.get("sections") or [], start=1):
        lines.append("%s. %s" % (_cn_num(si), section.get("title") or "（无标题章节）"))
        for theme in section.get("themes") or []:
            bits = []
            sc = theme.get("source_counts") or {}
            if any(sc.values()):
                bits.append(
                    "来源 A%s/B%s/C%s"
                    % (sc.get("a", 0), sc.get("b", 0), sc.get("c", 0))
                )
            if theme.get("evidence_count"):
                bits.append("原始证据 %s 条" % theme["evidence_count"])
            lines.append("  · " + (theme.get("title") or "（无标题主题）"))
            body = _clip(theme.get("body") or "", theme_cap)
            if body:
                lines.append("    " + body)
            if bits:
                lines.append("    （" + "，".join(bits) + "）")
    return _finish(lines, snap, boundary_cap=boundary_cap)


def _cn_num(n: int) -> str:
    nums = "一二三四五六七八九十"
    return nums[n - 1] if 1 <= n <= len(nums) else str(n)


def _finish(
    lines: List[str],
    snap: Dict[str, Any],
    *,
    boundary_cap: Optional[int] = None,
) -> str:
    """追加研究边界（局限 / 待解问题）并返回文本。

    ⚠️ 默认**全列且完整**；只有整体超预算时才传 `boundary_cap` 压缩单条长度。
    """
    lims = [x for x in (snap.get("limitations") or []) if str(x).strip()]
    if lims:
        lines.append("- 已知局限：")
        shown = lims if boundary_cap is None else lims[:_MAX_BOUNDARY]
        for item in shown:
            lines.append("  · " + _clip(item, boundary_cap))
        if len(shown) < len(lims):
            lines.append("  · （另有 %s 条）" % (len(lims) - len(shown)))

    opens = [x for x in (snap.get("open_questions") or []) if str(x).strip()]
    if opens:
        lines.append("- 待解问题：")
        shown = opens if boundary_cap is None else opens[:_MAX_BOUNDARY]
        for item in shown:
            lines.append("  · " + _clip(item, boundary_cap))
        if len(shown) < len(opens):
            lines.append("  · （另有 %s 条）" % (len(opens) - len(shown)))

    warns = len([x for x in (snap.get("warnings") or []) if str(x).strip()])
    if warns:
        lines.append("- 整理层另有 %s 条告警（结构提示，不代表结论错误）。" % warns)
    return "\n".join(lines)


__all__ = [
    "insight_state_snapshot",
    "build_insight_state_block",
]
