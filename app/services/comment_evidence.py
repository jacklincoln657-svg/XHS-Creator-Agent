"""评论原话的确定性原文定位与来源索引。

与 Module B / 第一阶段正文证据的关系
-----------------------------------
- Module B（`module_b_evidence.py`）：校验对象是**自有账号作品**的评论，
  带真实 `comment_id`，服务于 700 篇自有作品的历史产物。**本模块不修改它**。
- 第一阶段正文证据（`body_evidence.py`）：定位对象是**笔记正文**。
- 本模块：定位对象是**第三方笔记的评论区**，且 `comments_raw` 只有字符串，
  **没有真实评论 ID**（采集层已丢弃，见审计报告 C6）。

因此本模块提供的是 **`source_index`（原始评论列表下标）**，而不是 `comment_id`。
未来采集层若保留真实 ID，可在此基础上升级，调用方无需改动。

严格规则（本阶段的核心约束）
----------------------------
引文必须与**某一条完整评论逐字完全一致**才被接受：

- 完整匹配          → 接受，记录 source_index
- 仅为原文的一部分  → **丢弃**（不作为完整原话展示）
- 原文完全不存在    → **丢弃**
- 定位歧义（多条评论都能匹配）→ **丢弃**并标记歧义（不假装唯一定位）

理由：截短的引文会以"评论原话"的标签进入 Writer，可能改变原评论语义
（审计发现 88 条引文中 8 条截短、2 条凭空生成）。
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Tuple

# 单条引文的最大长度（与 `module_b_evidence._MAX_SIGNAL_EXCERPT` 对齐）
MAX_QUOTE_CHARS = 220

# 引文与评论的匹配方式
MATCH_EXACT = "exact"
MATCH_SUBSTRING = "substring"   # 仅为原文一部分 → 本阶段丢弃
MATCH_ABSENT = "absent"           # 原文不存在 → 丢弃
MATCH_AMBIGUOUS = "ambiguous"     # 多条评论都能匹配 → 丢弃并标记


def normalize_comment(text: str) -> str:
    """归一化：去空白、全角空格、转小写。用于比对。"""
    s = (text or "").replace("\u3000", " ").replace("\xa0", " ")
    s = re.sub(r"\s+", "", s)
    return s.strip().lower()


def _comment_texts(comments: Sequence) -> List[str]:
    """把评论输入统一成文本列表（兼容 str / dict）。

    dict 的字段名与 `comment_analyzer._normalize_comments` 保持一致。
    """
    out: List[str] = []
    for item in comments or []:
        if isinstance(item, str):
            text = item.strip()
        elif isinstance(item, dict):
            text = str(
                item.get("text")
                or item.get("content")
                or item.get("comment")
                or ""
            ).strip()
        else:
            continue
        if text:
            out.append(text)
    return out


def locate_quote(
    quote: str,
    comments: Sequence[str],
) -> Tuple[str, Optional[int]]:
    """在评论列表中定位一条引文。

    返回 (匹配方式, source_index)。
    - `MATCH_EXACT` + index：唯一且逐字完全一致
    - `MATCH_SUBSTRING` + index：是某条评论的一部分（**本阶段应丢弃**）
    - `MATCH_ABSENT` + None：原文不存在
    - `MATCH_AMBIGUOUS` + None：多条评论都能匹配（定位歧义）

    比对采用**逐字完全一致**；仅在完全一致失败时，才退而判断"是否为子串"
    （用于把"截短"与"不存在"区分开，给出可诊断的原因）。
    """
    q = (quote or "").strip()
    if not q or not comments:
        return MATCH_ABSENT, None

    # 1) 逐字完全一致
    exact_hits = [i for i, c in enumerate(comments) if c == q]
    if len(exact_hits) == 1:
        return MATCH_EXACT, exact_hits[0]
    if len(exact_hits) > 1:
        # 同一条评论重复出现 → 定位歧义，不假装唯一定位
        return MATCH_AMBIGUOUS, None

    # 2) 归一化后完全一致（仅空白差异）→ 仍是"同一条完整评论"
    nq = normalize_comment(q)
    if len(nq) < 2:
        return MATCH_ABSENT, None
    norm_hits = [
        i for i, c in enumerate(comments) if normalize_comment(c) == nq
    ]
    if len(norm_hits) == 1:
        return MATCH_EXACT, norm_hits[0]
    if len(norm_hits) > 1:
        return MATCH_AMBIGUOUS, None

    # 3) 是某条评论的子串 → 截短
    sub_hits = [i for i, c in enumerate(comments) if q in c]
    if sub_hits:
        return MATCH_SUBSTRING, sub_hits[0]

    # 4) 原文不存在
    return MATCH_ABSENT, None


def verify_quote(
    quote: str,
    comments: Sequence[str],
) -> Tuple[Optional[int], str]:
    """校验一条引文是否可以作为"完整原话"进入下游。

    返回 (source_index 或 None, 匹配方式)。

    **本阶段只接受逐字完全匹配**：
    - 截短（substring）→ 丢弃
    - 不存在（absent）→ 丢弃
    - 歧义（ambiguous）→ 丢弃

    保留 `MATCH_*` 返回值是为了让调用方能记录拒绝原因，便于排查。
    """
    mode, index = locate_quote(quote, comments)
    if mode == MATCH_EXACT and index is not None:
        return index, mode
    return None, mode


def verify_quotes(
    quotes: Sequence[str],
    comments: Sequence,
) -> Tuple[List[str], List[int], Dict[str, int]]:
    """批量校验引文。

    返回 (通过校验的引文, 通过校验的 source_index 列表, 各拒绝原因计数)。

    通过校验的引文与 source_index **一一对应**（同序）。
    """
    texts = _comment_texts(comments)
    kept: List[str] = []
    kept_idx: List[int] = []
    rejects: Dict[str, int] = {}

    for q in quotes or []:
        raw = str(q or "").strip()
        if not raw:
            rejects["empty"] = rejects.get("empty", 0) + 1
            continue
        if len(raw) > MAX_QUOTE_CHARS:
            rejects["too_long"] = rejects.get("too_long", 0) + 1
            continue
        index, mode = verify_quote(raw, texts)
        if index is None:
            rejects[mode] = rejects.get(mode, 0) + 1
            continue
        kept.append(raw)
        kept_idx.append(index)

    return kept, kept_idx, rejects


__all__ = [
    "MATCH_ABSENT",
    "MATCH_AMBIGUOUS",
    "MATCH_EXACT",
    "MATCH_SUBSTRING",
    "MAX_QUOTE_CHARS",
    "locate_quote",
    "normalize_comment",
    "verify_quote",
    "verify_quotes",
]
