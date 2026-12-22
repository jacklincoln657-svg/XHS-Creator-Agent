"""洞察聊天的**专属上下文装配**（模块 C · P4 · A4）。

## 为什么需要独立模块（不是复用 `assemble_conversation_context`）

创作路径的 `assemble_conversation_context` → `build_tag_block` 是**纯创作口径**：

| `build_tag_block` 读的东西 | 创作语义 | 洞察路径的后果 |
|---|---|---|
| `intent_pack.confirmed_title` / `confirmed_angle` | 创作方向承诺 | ❌ 洞察无创作方向 |
| `selected_opportunity.title` | 已选选题 | ❌ 洞察无选题 |
| `intent_pack.targeted_keywords` | 定向写稿弹药 | ❌ 洞察无定向弹药 |
| `research_brief.creation_goal` | 创作交付目标 | ❌ 洞察无创作交付 |
| `research_brief.audience_hint` | 目标受众 | ⚠️ 创作语义的"受众" ≠ 洞察的"讨论人群" |
| `build_research_state_summary(rec)` | 读 `research_topics` | ❌ **容器错位** —— 洞察结果是新研究报告 `report_layer.json` |
| `research_gaps(rec)` | 读 `research_topics` | ❌ 同上 |

⚠️ **实测后果（修复前）**：洞察会话的聊天上下文里会出现

```
创作目标：了解围绕《红楼梦》人物性别特质的当代读者讨论
研究状态：尚无研究发现（当前只有原始材料）
```

⇒ 「研究状态」读的是**创作容器** ⇒ **即使洞察报告已生成，它仍说"尚无研究发现"**
⇒ 与 `insight_state` 块（声明自己是唯一权威）**直接矛盾**
⇒ 追问时 Agent 大概率答"还没有形成洞察报告"或自行编造。

## 本模块的做法

**独立装配**，只复用**真正中立**的纯工具：

| 复用 | 来源 | 为什么中立 |
|---|---|---|
| `visible_dialogue_messages` | `conversation_memory` | 纯消息过滤（可见集 + 跳过暗桩） |
| `build_user_utterance_block` | `conversation_memory` | 纯格式化（用户原话全集） |
| `clip_assistant` | `conversation_memory` | 纯截断 |

⚠️ **不复用** `build_tag_block` / `assemble_conversation_context`
（它们硬编码创作语义 ⇒ 见上表）。

## 本模块装配的内容（洞察专属）

1. **研究目标摘要**（来自 `research_brief` 的**洞察字段**：`subject` / `task_goal` /
   `search_keywords` / `research_request`；⛔ **不含** `creation_goal`）
2. **用户历次原话全集**（中立工具）
3. **近期问答流**（中立工具 + 同样的截断策略）
4. **洞察状态摘要**（读新研究报告 `report_layer.json`，⛔ 不读 `research_topics`、
   也不读旧 `exploration_report`）

## ⛔ 硬约束

本模块产出的文本里**不得**出现：

- `创作目标` / `创作目标：`（`creation_goal`）
- `题材：` / `角度：`（`confirmed_title` / `confirmed_angle`）
- `关键词：`（`intent_pack.targeted_keywords`）
- `已选选题` / `selected_opportunity`
- `research_topics` 的任何状态（研究状态 / 已知研究缺口）
- 任何「写稿 / 选题 / 交接 Writer」的表述

⇒ 有测试锁住（见 `tests/test_module_c_p4_chat_flow.py`）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from app.services.research.conversation_memory import (
    ASSISTANT_HEAD,
    ASSISTANT_TAIL,
    CONTEXT_CHAR_LIMIT,
    RECENT_FULL_ASSISTANTS,
    build_user_utterance_block,
    clip_assistant,
    visible_dialogue_messages,
)

#: ⛔ 洞察上下文**禁止出现**的创作语义标记（测试用同一份清单锁住）。
FORBIDDEN_CREATION_MARKERS: Tuple[str, ...] = (
    "创作目标",
    "题材：",
    "角度：",
    "已确认方向",
    "已选选题",
    "交给 Writer",
    "进入创作",
)


def _clip_line(text: str, n: int = 80) -> str:
    """单行截断（与创作 `conversation_memory._clip_line` 同口径）。

    ⚠️ **刻意不复用**那个私有函数（跨模块引用私有名会漂移）——
    但**行为完全一致**（同样的空白归一 + 同样的尾部省略号）。
    """
    s = " ".join(str(text or "").split())
    if len(s) <= n:
        return s
    return s[: n - 1] + "…"


def _insight_tag_block(session: Optional[Dict[str, Any]]) -> str:
    """洞察专属的「当前状态」轻量摘要（**不是**读材料的阅读卡）。

    ⚠️ 只读：
    - `research_brief` 的**洞察字段**（⛔ 不读 `creation_goal`）
    - 新研究报告 `report_layer.json`（经 `session_report_context`，与状态块同一入口）
    - `material_refs.note_ids`（材料计数）

    ⛔ **不读**：`intent_pack` / `selected_opportunity` / `research_topics` /
    旧 `exploration_report`。
    """
    from app.services.research.insight_report_read import session_report_context

    rec = session or {}
    brief = rec.get("research_brief") if isinstance(rec.get("research_brief"), dict) else {}
    refs = rec.get("material_refs") if isinstance(rec.get("material_refs"), dict) else {}
    report_ctx = session_report_context(rec)
    report = report_ctx.get("report") or {}

    lines = ["【当前洞察状态】"]

    subject = str(brief.get("subject") or "").strip()
    if subject:
        lines.append("研究主题：" + _clip_line(subject, 60))

    goal = str(brief.get("task_goal") or "").strip()
    if goal:
        lines.append("研究问题：" + _clip_line(goal, 100))

    kws = [str(x).strip() for x in (brief.get("search_keywords") or []) if str(x).strip()]
    if kws:
        lines.append("检索词：" + "、".join(kws[:6]))

    note_ids = [str(x).strip() for x in (refs.get("note_ids") or []) if str(x).strip()]
    cov = "材料：本次采集笔记约 %s 条" % (len(note_ids) or 0)
    lines.append(cov)

    # ── 洞察结果状态（读新研究报告）──────────────────────────────────
    if not report:
        reason = str(report_ctx.get("reason") or "本次会话还没有生成研究报告")
        lines.append("洞察结论：尚无可用研究报告（%s）。" % reason)
    else:
        sections = [s for s in (report.get("sections") or []) if isinstance(s, dict)]
        themes = sum(
            len([t for t in (s.get("themes") or []) if isinstance(t, dict)])
            for s in sections
        )
        bits = ["章节 %s 个" % len(sections), "主题 %s 条" % themes]
        lims = report.get("limitations") or []
        if lims:
            bits.append("已知局限 %s 条" % len(lims))
        lines.append("洞察结论：" + "，".join(bits))
        summary = _clip_line(str(report.get("summary") or ""), 160)
        if summary:
            lines.append("报告总览：" + summary)

    lines.append(
        "若用户历次原话前后矛盾，以时间更晚的用户原话为准；"
        "本轮用户点名的关注点应覆盖旧话题。"
    )
    return "\n".join(lines)


def assemble_insight_context(
    session: Optional[Dict[str, Any]],
    *,
    exclude_user_text: str = "",
    max_chars: int = CONTEXT_CHAR_LIMIT,
    assistant_policy: str = "recent_full",
) -> str:
    """装配洞察聊天的上下文（**洞察专属**）。

    ## 与创作 `assemble_conversation_context` 的关系

    | 项 | 创作 | 洞察 |
    |---|---|---|
    | 状态块 | `build_tag_block`（创作口径） | **`_insight_tag_block`**（洞察口径） |
    | 结果来源 | `research_topics` | **`report_layer.json`** |
    | 消息可见集 / 截断 | 复用 | ✅ **复用同一批纯函数** |
    | 总长度上限 | `CONTEXT_CHAR_LIMIT` | ✅ 同 |

    ## 降级策略

    与创作一致：超长时**先丢**助手旧消息（clip → drop），
    再把保留的助手消息 clip，最后才整体 drop。
    """
    rec = session or {}
    dialogue, saw_crawl = visible_dialogue_messages(
        rec.get("messages") or [],
        exclude_user_text=exclude_user_text,
    )
    tag = _insight_tag_block(rec)
    users = build_user_utterance_block(dialogue)

    asst_indices = [i for i, it in enumerate(dialogue) if it.get("role") == "助手"]
    full_asst = set(asst_indices[-RECENT_FULL_ASSISTANTS:])
    asst_mode: Dict[int, str] = {}
    tight = assistant_policy == "all_clip"
    clip_h, clip_t = (80, 40) if tight else (ASSISTANT_HEAD, ASSISTANT_TAIL)
    for i in asst_indices:
        if tight:
            asst_mode[i] = "clip"
        else:
            asst_mode[i] = "full" if i in full_asst else "clip"

    def render_dialogue() -> str:
        lines = ["【近期聊天框可见问答流】"]
        if not dialogue:
            lines.append("（无）")
        else:
            for i, it in enumerate(dialogue):
                role = it["role"]
                text = it["content"]
                if role == "助手":
                    mode = asst_mode.get(i) or "clip"
                    if mode == "drop":
                        continue
                    if mode == "clip":
                        text = clip_assistant(text, head=clip_h, tail=clip_t)
                lines.append(f"{role}：{text}")
        if saw_crawl:
            lines.append("[已采集参考笔记]")
        return "\n".join(lines)

    def total() -> str:
        return "\n\n".join([tag, users, render_dialogue()])

    def over() -> bool:
        return len(total()) > max_chars

    if over():
        clip_order = [i for i in asst_indices if asst_mode.get(i) == "clip"]
        for i in clip_order:
            asst_mode[i] = "drop"
            if not over():
                break
    if over():
        full_order = [i for i in asst_indices if asst_mode.get(i) == "full"]
        for i in full_order:
            asst_mode[i] = "clip"
            if not over():
                break
    if over():
        remain = [i for i in asst_indices if asst_mode.get(i) in ("clip", "full")]
        for i in remain:
            asst_mode[i] = "drop"
            if not over():
                break

    return total()


__all__ = [
    "FORBIDDEN_CREATION_MARKERS",
    "assemble_insight_context",
]
