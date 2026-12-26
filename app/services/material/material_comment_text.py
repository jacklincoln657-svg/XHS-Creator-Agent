"""材料块共用的评论原文抽取（创作综合与洞察综合共用）。

⚠️ 本模块只放**确实共用**的底层能力，不含任何业务特化规则。
"""

from __future__ import annotations

from typing import List

from app.models.own_account import OwnWorkRecord
from app.services.research.material_limits import MATERIAL_COMMENTS_SHOWN_MAX

#: 评论原文条数上限（来自中立模块 `material_limits`，不另存一份数字）。
_MAX_COMMENTS_SHOWN = MATERIAL_COMMENTS_SHOWN_MAX


def _extract_shown_comment_texts(work: OwnWorkRecord) -> List[str]:
    """该篇**实际提供给综合器**的评论原文（唯一实现）。

    ## 为什么是共享助手（审查修正 3）

    `comments_shown` 统计必须与**实际提供给综合器的条数**一致。
    「两份实现恰好一致」不是保证 —— 常量被改动、过滤规则被调整时，
    两处会静默漂移。因此材料块与统计**共用同一个函数**，
    保证**结构性一致**。

    ## 规则（与 S2 既有材料块行为完全一致，**不改变任何行为**）

    1. 遍历 `work.comments`（原序）
    2. `text = (c.text or "").strip()` —— **跳过空白**
    3. 追加 `text[:120]`（内容截断到 120 字符，**不改变条数**）
    4. 累计到 `_MAX_COMMENTS_SHOWN`（12）条即停止

    ⚠️ **不做去重** —— 与材料块一致（去重会让多义摘录绕过闸门）。
    """
    out: List[str] = []
    for c in work.comments or []:
        text = (c.text or "").strip()
        if not text:
            continue
        out.append(text[:120])
        if len(out) >= _MAX_COMMENTS_SHOWN:
            break
    return out
