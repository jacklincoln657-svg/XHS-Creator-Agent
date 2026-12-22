"""模块 C · 洞察材料块构造（用户与内容洞察路径）。

## 定位

为洞察综合 Prompt 构造**材料块** —— 与创作路径的 `build_materials_block`
**并列**而非替换。

## ⚠️ 三条硬纪律（来自 P2 · 2.1 审查）

### ① 只用**真实存在**的字段

⚠️ `questions` / `misunderstandings` **没有数据源** ——
`module_b_analysis_service.py:274` 硬编码 `questions=""`，
注释明写「comment_analyzer 无独立『提问』维度，**不冒充**」。

⇒ **不接这两个字段** —— 接一个恒为空的字段，比不做更糟
（报告里会出现永远空白的「用户疑问」段，看起来有能力、实际没有）。

⇒ 实际使用字段（均有真实来源）：
`discussion_topic` / `consensus` / `controversy` / `core_viewpoints` /
`audience_dislikes` / `comments`（评论原文）/ `author`（作者数披露）。

### ② 空字段**不生成虚假内容**

字段为空 ⇒ **该行直接不出现**。绝不用「（无）」「未提及」等占位语，
更不能由 LLM 补写。

⚠️ 报告侧同理：洞察报告**不强制填满所有分析维度**。

### ③ 避免「评论摘要 + 原始评论」重复堆叠

⚠️ `consensus` / `core_viewpoints` 是**评论区的摘要**，
`comments` 是**评论原文**。两者同时出现时，若摘要就是原文的复述，
模型会看到同一件事两遍 ⇒ 误判证据密度。

⇒ 做法：
- 摘要字段**保留**（它们携带了原文没有的结构化判断，如「分歧阵营」），
- 但**显式标注**摘要与原文的关系，并要求模型以**原文为准**。
- ⚠️ **不做自动去重**（摘要是改写过的，与原文不是字符串相等关系，
  字符串去重会漏掉真重复、误删不同表述）。

## ⚠️ 与创作路径材料块的关系

| 项 | 创作 | 洞察 |
|---|---|---|
| 函数 | `research_synthesis.build_materials_block` | 本模块 `build_insight_materials_block` |
| 评论条数上限 | 12 | 12（同口径，共用 `_extract_shown_comment_texts`） |
| 计数口径 | `comments_analyzed_lower_bound` / `comments_shown` | 同（**共用同一助手** ⇒ 结构性一致） |
| 新增 | — | `author`（洞察独有：来源独立性披露） |

⚠️ 评论条数与计数**共用既有实现** ⇒ 不会与创作路径漂移。
"""
from __future__ import annotations

from typing import List, Sequence

from app.models.own_account import OwnWorkRecord
from app.models.module_b_analysis import SingleNoteCommentAnalysis

# ⚠️ 评论原文条数上限与创作路径**同口径**。
# ⚠️ 复用 `research_synthesis._extract_shown_comment_texts` ⇒ 不会漂移。
from app.services.research.material_limits import MATERIAL_BODY_MAX_CHARS
from app.services.research.research_synthesis import _extract_shown_comment_texts

# ⚠️ 「无信息」占位语 —— 采集层用它表示「该维度无内容」。
# ⇒ 洞察材料块**直接省略**这些字段（不写占位语），避免模型误当成真实内容。
_EMPTY_MARKERS = ("无有效信息", "未提及", "（无）", "无")


def _is_meaningful(value: str) -> bool:
    """字段是否含**真实内容**。

    ⚠️ 采集层用「无有效信息」表示某维度没有内容 ⇒ 这种值**直接省略**，
    绝不让模型看到（否则会当成一条真实观察）。
    """
    text = (value or "").strip()
    if not text:
        return False
    return not any(text == m or text.startswith(m) for m in _EMPTY_MARKERS)


def _clean_lines(value: str) -> List[str]:
    """把分号/换行分隔的摘要拆成行，并剔除占位项。"""
    out: List[str] = []
    for raw in (value or "").replace("；", ";").replace("\n", ";").split(";"):
        item = raw.strip()
        if item and _is_meaningful(item):
            out.append(item)
    return out


def build_insight_materials_block(
    works: Sequence[OwnWorkRecord],
    singles: Sequence[SingleNoteCommentAnalysis],
) -> str:
    """构造送进**洞察** Prompt 的材料块。

    ## 输出形态

    ```
    ### note_id=n1
    title=...
    body=...
    author=...                       ← 仅当有值（洞察独有：来源独立性）
    discussion_topic=...             ← 仅当有值
    consensus=...                    ← 仅当有值
    controversy=...                  ← 仅当有值
    core_viewpoints=...              ← 仅当有值（可能多行）
    audience_dislikes=...            ← 仅当有值
    comments_analyzed_lower_bound=N comments_available=M comments_shown=K
    comments_count_note=...
    comments:
    - 原文1
    - 原文2
    ```

    ⚠️ **每个字段都是「有值才出现」** —— 空字段不占位、不补写。
    """
    by_id = {s.note_id: s for s in singles}
    parts: List[str] = []
    for w in works:
        s = by_id.get(w.note_id)
        # ⚠️ 复用共享助手 → 与 `comments_shown` 统计**结构性一致**
        comments = _extract_shown_comment_texts(w)

        analyzed = (s.comments_used if s else 0) or 0
        available = len(w.comments or [])
        lines = [
            f"### note_id={w.note_id}",
            f"title={w.title or ''}",
            f"body={(w.content or '')[:MATERIAL_BODY_MAX_CHARS]}",
        ]
        # ── 作者（洞察独有）────────────────────────────────────────
        # ⚠️ 只写**原始作者名**，不推断「独立用户数」「观点数」。
        author = (getattr(w, "author", "") or "").strip()
        if author:
            lines.append(f"author={author}")
        if s is not None and s.status == "success":
            # ⚠️ **有值才写**（纪律 ②）
            topic = (s.discussion_topic or "").strip()
            if _is_meaningful(topic):
                lines.append(f"discussion_topic={topic}")
            consensus = (s.agreement or "").strip()
            if _is_meaningful(consensus):
                lines.append(f"consensus={consensus}")
            controversy = (s.disagreement or "").strip()
            if _is_meaningful(controversy):
                lines.append(f"controversy={controversy}")
            viewpoints = _clean_lines(s.core_viewpoints_text)
            if viewpoints:
                # ⚠️ 与创作路径**同格式**（`字段=值`）⇒ 展示层与模型都熟悉
                lines.append("core_viewpoints=" + "; ".join(viewpoints))
            dislikes = (s.audience_dislikes or "").strip()
            if _is_meaningful(dislikes):
                lines.append(f"audience_dislikes={dislikes}")
            # ── 两个计数必须分开呈现（与创作路径同口径）──
            lines.append(
                f"comments_analyzed_lower_bound={analyzed} "
                f"comments_available={available} "
                f"comments_shown={len(comments)}"
            )
            lines.append(
                "comments_count_note="
                f"comments_analyzed_lower_bound 是**历史评论分析快照**的分析范围下界"
                f"（该快照由另一轮分析生成，本轮未重跑）；"
                f"comments_shown 是本次实际提供给你的评论原文条数"
                f"（上限 12 条）。"
                "**不得**将 comments_shown 视为 comments_analyzed_lower_bound 的代表样本，"
                "**不得**据此推断这些评论的代表性或占比。"
            )
            # ⚠️ 纪律 ③：显式说明「摘要 vs 原文」的关系
            lines.append(
                "summary_vs_raw_note="
                "上方 consensus / controversy / core_viewpoints / audience_dislikes "
                "是**对评论区的结构化概括**；下方 comments 是**评论原文**。"
                "同一件事可能同时出现在两处 ⇒ **引用证据时以 comments 原文为准**，"
                "**不得**因摘要与原文重复出现而误判证据密度。"
            )
        lines.append("comments:")
        lines.extend(f"- {c}" for c in comments)
        parts.append("\n".join(lines))
    return "\n\n".join(parts)
