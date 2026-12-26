"""Module B · 结构化账号分析材料块（#5）。

## 定位

从 `module_b_analysis_service._materials_block` 原样迁出，**逻辑与迁移前完全一致**
（不修改函数体、签名、输出结构、业务规则与异常处理）。

## ⚠️ 与创作/洞察材料块「表面相似、规则不同」

| 维度 | 创作/洞察 | 本模块 |
|---|---|---|
| 评论过滤 | 只跳过空白 | **额外要求 `attribution_ok`** |
| 评论格式 | 纯文本 | `comment_id={cid} \\| {text}` |
| 计数字段 | 有 | **无** |
| 字段名 | `consensus` / `controversy` / `core_viewpoints` | `agreement` / `disagreement` / `single_topic` |

⇒ 这些差异是业务规则，**不得**因为同处 `material/` 就合并到其他实现里。
"""

from __future__ import annotations

from typing import List

from app.models.module_b_analysis import SingleNoteCommentAnalysis
from app.models.own_account import OwnWorkRecord
from app.services.research.material_limits import (
    MATERIAL_BODY_MAX_CHARS,
    MATERIAL_COMMENTS_SHOWN_MAX,
)


def _materials_block(
    works: List[OwnWorkRecord], singles: List[SingleNoteCommentAnalysis]
) -> str:
    by_id = {s.note_id: s for s in singles}
    parts: List[str] = []
    for w in works:
        s = by_id.get(w.note_id)
        comments = []
        for c in (w.comments or []):
            if not c.attribution_ok or not c.text:
                continue
            cid = c.comment_id or ""
            comments.append(f"comment_id={cid} | {(c.text or '')[:120]}")
            if len(comments) >= MATERIAL_COMMENTS_SHOWN_MAX:
                break
        parts.append(
            f"### note_id={w.note_id}\n"
            f"title={w.title or ''}\n"
            f"body={(w.content or '')[:MATERIAL_BODY_MAX_CHARS]}\n"
            f"single_topic={(s.discussion_topic if s else '')}\n"
            f"agreement={(s.agreement if s else '')}\n"
            f"disagreement={(s.disagreement if s else '')}\n"
            f"comments:\n- " + "\n- ".join(comments)
        )
    return "\n\n".join(parts)
