"""创作路径 · 研究综合材料块（#1）。

## 定位

从 `research_synthesis` 迁出的材料块构造，**逻辑与迁移前完全一致**
（不修改函数体、签名、输出结构、业务规则与异常处理）。

## 依赖

- `material_comment_text._extract_shown_comment_texts`：评论原文抽取（与洞察共用）
- `material_comment_count.build_comments_count_lines`：两个计数 + 口径说明
- `research.material_limits.MATERIAL_BODY_MAX_CHARS`：正文入块截断上限
"""

from __future__ import annotations

from typing import List, Sequence

from app.models.module_b_analysis import SingleNoteCommentAnalysis
from app.models.own_account import OwnWorkRecord
from app.services.material.material_comment_count import build_comments_count_lines
from app.services.material.material_comment_text import _extract_shown_comment_texts
from app.services.research.material_limits import MATERIAL_BODY_MAX_CHARS


def build_materials_block(
    works: Sequence[OwnWorkRecord],
    singles: Sequence[SingleNoteCommentAnalysis],
) -> str:
    """构造送进 Prompt 的材料块。

    与 Module B 的 `_materials_block` 结构对齐，但：
    - 评论**不输出 comment_id**（采集层无真实 ID，且不得编造）
    - **区分两个评论计数**（审查 J-2）：
      - `comments_analyzed_lower_bound`：**历史评论分析快照**的分析范围下界
        （该快照由另一轮 LLM 分析生成，本轮**并未**重跑）
      - `comments_shown`：**本轮实际提供给综合器的**评论原文条数

    ⚠️ **措辞纪律**：绝不能让模型把 `comments_shown` 当成
    `comments_analyzed_lower_bound` 的代表样本 —— 否则模型会高估证据密度，
    把 12 条示例当成 50 条分析的结论。

    ⚠️ 材料块只含**评论文本**，不含 `attribution_ok` 等任何内部标志。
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
        if s is not None and s.status == "success":
            lines.append(f"discussion_topic={s.discussion_topic}")
            lines.append(f"consensus={s.agreement}")
            lines.append(f"controversy={s.disagreement}")
            lines.append(f"core_viewpoints={s.core_viewpoints_text}")
            # ── 两个计数必须分开呈现（审查 J-2）──
            lines.extend(build_comments_count_lines(analyzed, available, len(comments)))
        lines.append("comments:")
        lines.extend(f"- {c}" for c in comments)
        parts.append("\n".join(lines))
    return "\n\n".join(parts)
