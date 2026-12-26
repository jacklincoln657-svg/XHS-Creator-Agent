"""证据片段定位的通用文本工具（唯一实现）。

## 为什么有这个模块

`normalize_text` / `excerpt_in_text` / `canon_body_excerpt` 此前在**三个**模块里
各有一份几乎逐行的实现：

- `app/services/body_evidence.py`（第三方笔记正文）
- `app/services/module_b_evidence.py`（自有账号作品正文 + 评论）
- `app/services/research/research_read_service.py`（研究阅读，仅 `excerpt_in_text`）

两份实现恰好一致**不是保证**：常量被改动、过滤规则被调整时会静默漂移。
⇒ 底层文本算法共用一个实现，保证**结构性一致**。

## ⚠️ 本模块只放纯文本算法，不含任何业务校验

上层的定位对象、失败语义、证据规则仍各自独立：

| 模块 | 定位对象 | 特化规则 |
|---|---|---|
| `body_evidence` | 第三方笔记正文 | 单篇定位即可，含正文指纹与版本 |
| `module_b_evidence` | 自有账号作品正文/评论 | 额外要求 `attribution_ok`、claim 覆盖、内容结构 |
| `research_read_service` | 研究阅读的证据 | 证据访问范围（宽松口径）

⇒ **共享底层算法 ≠ 统一业务规则。** 不要因为用了同一个工具函数就合并三个模块。

## 语义

`verified=True` 只表示「片段能在原文中定位」，**不表示**内容属实或结论正确。
"""

from __future__ import annotations

import re
from typing import List, Optional

#: 单条证据摘录的最大长度（固定算法参数，**不是**可配置上限）。
#: 原 `body_evidence.MAX_EXCERPT_CHARS` 与 `module_b_evidence` 中的魔数 `220` 同值。
MAX_EXCERPT_CHARS = 220


def normalize_text(text: str) -> str:
    """归一化：去空白、全角空格、转小写。用于片段定位比对。"""
    s = (text or "").replace("\u3000", " ").replace("\xa0", " ")
    s = re.sub(r"\s+", "", s)
    return s.strip().lower()


def excerpt_in_text(excerpt: str, full: str) -> bool:
    """片段是否出现在原文中（归一化后包含即可）。

    归一化后 < 2 字符不作为证据（中文短评常见 2–3 字，1 字无法判定）。
    """
    ne = normalize_text(excerpt)
    nf = normalize_text(full)
    if len(ne) < 2 or not nf:
        return False
    return ne in nf


def canon_body_excerpt(body: str, excerpt: str) -> Optional[str]:
    """把 LLM 给出的摘录映射回原文中的**真实**连续片段。

    返回原文中实际存在的片段；无法可靠还原时返回 `None`
    （禁止用正文开头冒充，禁止改写概括）。

    ## 规则

    1. 原文直接子串（最常见）⇒ 原样返回，超过 `MAX_EXCERPT_CHARS` 则截断
    2. 否则归一化后匹配，再映射回原文起止下标
    3. 截断时仍须保留匹配内容：从匹配起点起取 `MAX_EXCERPT_CHARS`
    4. 任何一步无法可靠还原 ⇒ `None`
    """
    body = body or ""
    excerpt = (excerpt or "").strip()
    if not body or not excerpt:
        return None
    # 原文直接子串（最常见）
    if excerpt in body:
        return excerpt if len(excerpt) <= MAX_EXCERPT_CHARS else excerpt[:MAX_EXCERPT_CHARS]
    # 空白归一化匹配后，映射回原文起止下标
    ne = normalize_text(excerpt)
    if len(ne) < 2:
        return None
    orig_index_for_norm: List[int] = []
    norm_chars: List[str] = []
    for i, ch in enumerate(body):
        if ch in ("\u3000", "\xa0") or ch.isspace():
            continue
        norm_chars.append(ch.lower())
        orig_index_for_norm.append(i)
    nb = "".join(norm_chars)
    idx = nb.find(ne)
    if idx < 0 or idx >= len(orig_index_for_norm):
        return None
    end_norm = idx + len(ne) - 1
    if end_norm >= len(orig_index_for_norm):
        return None
    start_orig = orig_index_for_norm[idx]
    end_orig = orig_index_for_norm[end_norm] + 1
    slice_ = body[start_orig:end_orig]
    if not slice_ or ne not in normalize_text(slice_):
        return None
    if len(slice_) > MAX_EXCERPT_CHARS:
        # 截断时仍须保留匹配内容：从匹配起点起取
        slice_ = body[start_orig : start_orig + MAX_EXCERPT_CHARS]
        if ne not in normalize_text(slice_):
            return None
    return slice_
