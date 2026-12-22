"""第三方笔记正文分析的证据定位核验与缓存指纹。

与 Module B 的关系
-----------------
Module B 已有等价能力（`app/services/module_b_evidence.py`），但它以
`OwnWorkRecord`（自有账号作品列表）为底，且服务于 700 篇自有作品的历史产物。
本模块**不修改** Module B，而是复用其**算法思路**（`_excerpt_in_text` /
`_canon_body_excerpt`）为第三方笔记场景提供独立实现：

- Module B：跨作品唯一定位（`locate_excerpt_across_works`）
- 本模块：单篇定位即可（第三方笔记场景更简单）

语义边界（务必遵守）
--------------------
`verified=True` **仅表示**「该片段能在本篇 raw_content 中唯一定位」，
**不表示**上层归纳结论正确，**也不表示**该内容属实。

本模块**不做**语义支持判定，因此不提供任何「支持 / 不支持」的布尔或枚举。
语义评估状态由 `BodyClaim.support_status` 记录为 `unassessed`（尚未评估）。
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from app.models.schemas import BodyEvidence

# 单条证据摘录的最大长度（与 Module B `_MAX_SIGNAL_EXCERPT` 对齐）
MAX_EXCERPT_CHARS = 220

# 分析逻辑版本：语义规则变化时手动 +1
BODY_ANALYSIS_LOGIC_VERSION = "v1"

# 输出 Schema 版本：输出结构变化时 +1
BODY_OUTPUT_SCHEMA_VERSION = "v1"

# 正文分析所用 prompt 路径（内容哈希参与版本计算）
BODY_PROMPT_PATHS = (Path("app/prompts/body_analysis_prompt.txt"),)


# ── 文本归一 ────────────────────────────────────────────────────────────────

def normalize_text(text: str) -> str:
    """归一化：去空白、全角空格、转小写。用于片段定位比对。"""
    s = (text or "").replace("\u3000", " ").replace("\xa0", " ")
    s = re.sub(r"\s+", "", s)
    return s.strip().lower()


def _excerpt_in_text(excerpt: str, full: str) -> bool:
    """片段是否出现在原文中（归一化后包含即可）。"""
    ne = normalize_text(excerpt)
    nf = normalize_text(full)
    if len(ne) < 2 or not nf:
        return False
    return ne in nf


def _canon_body_excerpt(body: str, excerpt: str) -> Optional[str]:
    """把 LLM 给出的摘录映射回原文中的**真实**连续片段。

    返回原文中实际存在的片段；无法可靠还原时返回 None
    （禁止用正文开头冒充，禁止改写概括）。
    """
    body = body or ""
    excerpt = (excerpt or "").strip()
    if not body or not excerpt:
        return None

    # 情形 1：原文直接子串（最常见）
    if excerpt in body:
        return excerpt if len(excerpt) <= MAX_EXCERPT_CHARS else excerpt[:MAX_EXCERPT_CHARS]

    # 情形 2：空白归一化后匹配 → 映射回原文起止下标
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


def locate_excerpt(body: str, excerpt: str) -> Optional[str]:
    """在正文中唯一定位片段；成功返回原文真实片段，失败返回 None。

    拒绝条件：
    - 片段过短（归一化后 < 2 字符）
    - 正文为空
    - 片段无法在正文中定位
    """
    if not (body or "").strip():
        return None
    # 归一化后 < 2 字符无法作为证据（与 Module B `_excerpt_in_text` 一致）
    if len(normalize_text(excerpt)) < 2:
        return None
    return _canon_body_excerpt(body, excerpt)


# ── 证据核验 ────────────────────────────────────────────────────────────────

def verify_body_evidence(
    raw_evidence: Sequence[Any],
    *,
    body: str,
) -> Tuple[List[BodyEvidence], List[str]]:
    """核验 LLM 输出的正文证据列表。

    每条证据必须能在 `body` 中定位。定位失败的直接丢弃（不进入结果）。
    字段名兼容 `excerpt` / `text` / `quote` —— 字段名不统一不应导致
    **证据内容被丢弃**。

    返回 (已核验证据, 拒收原因)。
    """
    ok: List[BodyEvidence] = []
    rejects: List[str] = []
    seen: set = set()

    for raw in raw_evidence or []:
        if isinstance(raw, BodyEvidence):
            excerpt = raw.excerpt
        elif isinstance(raw, dict):
            excerpt = str(
                raw.get("excerpt") or raw.get("text") or raw.get("quote") or ""
            ).strip()
        elif isinstance(raw, str):
            excerpt = raw.strip()
        else:
            rejects.append("invalid_raw")
            continue

        if not excerpt:
            rejects.append("empty_excerpt")
            continue

        canon = locate_excerpt(body, excerpt)
        if not canon:
            rejects.append("excerpt_not_found")
            continue

        key = normalize_text(canon)[:60]
        if key in seen:
            continue
        seen.add(key)

        ok.append(
            BodyEvidence(
                excerpt=canon[:MAX_EXCERPT_CHARS],
                source="note_body",
                verified=True,
            )
        )
    return ok, rejects


# ── 缓存指纹 ────────────────────────────────────────────────────────────────

def compute_body_fingerprint(raw_content: str) -> str:
    """正文内容指纹：归一化正文 → SHA256。

    正文变化即失效。归一化用于消除纯排版差异造成的假失效。
    """
    norm = normalize_text(raw_content)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def compute_body_analysis_version() -> str:
    """分析版本指纹：逻辑版本 + 输出 Schema 版本 + Prompt 内容哈希。

    Prompt 内容变化 → 版本变化 → 旧缓存自动失效重算。
    与 Module B `compute_analysis_version()` 同构。
    """
    h = hashlib.sha256()
    h.update(BODY_ANALYSIS_LOGIC_VERSION.encode("utf-8"))
    h.update(b"\x00")
    h.update(BODY_OUTPUT_SCHEMA_VERSION.encode("utf-8"))
    for p in BODY_PROMPT_PATHS:
        h.update(b"\x00")
        h.update(p.name.encode("utf-8"))
        try:
            h.update(p.read_bytes())
        except OSError:
            h.update(b"<missing>")
    return (
        f"{BODY_ANALYSIS_LOGIC_VERSION}"
        f"+{BODY_OUTPUT_SCHEMA_VERSION}"
        f"+{h.hexdigest()[:12]}"
    )


def is_reusable(
    analysis: Optional[Any],
    *,
    raw_content: str,
    analysis_version: str,
) -> bool:
    """判断已有分析结果能否复用（零 LLM 调用）。

    复用条件（全部满足）：
    - 分析结果存在
    - `analysis_version` 匹配（Prompt / Schema 未变）
    - `content_fingerprint` 匹配（正文未变）
    - 通过有效性校验（有带可定位证据的 claim，且无降级标记）
    """
    if analysis is None:
        return False
    if str(getattr(analysis, "analysis_version", "") or "") != analysis_version:
        return False
    if str(getattr(analysis, "content_fingerprint", "") or "") != compute_body_fingerprint(
        raw_content
    ):
        return False
    has_valid = getattr(analysis, "has_valid_result", None)
    if has_valid is not None:
        return bool(has_valid)
    # 兼容无该属性的对象：退化为「至少一条带 verified 证据的 claim」
    for c in getattr(analysis, "claims", []) or []:
        if any(getattr(e, "verified", False) for e in (getattr(c, "evidence", []) or [])):
            return True
    return False


__all__ = [
    "BODY_ANALYSIS_LOGIC_VERSION",
    "BODY_OUTPUT_SCHEMA_VERSION",
    "MAX_EXCERPT_CHARS",
    "compute_body_analysis_version",
    "compute_body_fingerprint",
    "is_reusable",
    "locate_excerpt",
    "normalize_text",
    "verify_body_evidence",
]
