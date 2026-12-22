"""创作经验库并存关系检测（只提示，不处置）。

设计立场
--------
**程序只判定「可能相关」，不判定关系性质。**

- 不判断 `supersedes`（更新）—— 需要语义理解与时间线；
- 不判断 `conflicts`（矛盾）—— 需要语义理解，字符串匹配必误报；
- 不判断 `stale`（过时）—— 需要时间衰减模型。

理由：若程序自动判定「矛盾」并自动降级旧经验，会把「语义相似但结论不同」
误判为冲突，造成**错误失效**——用户白白丢掉一条真实经验。
这比「漏提示」危险得多（漏提示 = 用户多看一眼）。

因此本模块的输出**仅用于提示**，处置一律由人工在审核时决定。

判定条件
--------
**必要条件（全部满足才提示）：**

1. **同账号**（同一 `owner_account_key`）—— 跨账号经验本就不冲突；
2. **适用范围重叠**：
   - 两条都是 `direction` 级 → `direction_ids` 有交集；
   - 任一为 `account` 级 → 视为可能重叠（账号级适用范围最广）；
3. **结论主题相似**：字符二元组 Jaccard ≥ `SIMILARITY_THRESHOLD`（0.20）。

**增强信号（不作为必要条件）：**

4. **证据作品有交集** —— 新旧经验可能来自不同时间段、不同作品，
   但仍属同一主题；新经验也可能是对旧经验的验证或更新。
   故**不作为必要条件**，仅在提示理由中标记，确定性更高。

阈值校准
--------
字符二元组 Jaccard 与 `module_b_corpus_gate._token_set` / `_jaccard` 同源。

实测（真实经验结论 + 实验标题共 10 条，36 对组合）：

    >= 0.30 : 0 / 36   ← 漏掉全部真实同主题对，不可用
    >= 0.25 : 3 / 36
    >= 0.22 : 5 / 36
    >= 0.20 : 6 / 36   ← 命中全部真实同主题对（最高分 0.273），选定
    >= 0.15 : 7 / 36   ← 开始引入低相似噪声

**未达阈值 → 不提示。** 不做「弱提示」「待观察」等模糊处理。

已知局限
--------
字符 Jaccard 存在**前缀偏误**：共享长前缀的不同主题得分偏高。

    实测：「历史书单推荐：标注入门难度分级」 vs 「心理学入门：标注入门难度分级」
          Jaccard = 0.444  ← 高于「同主题-不同表述」的 0.212

缓解措施：适用范围重叠已作为必要条件，不同方向不会因前缀相同被提示。
但同一方向内的不同主题仍可能误报 —— 这是字符法的固有局限，
通过「只提示不自动处置」控制风险。
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Set

from app.models.creator_memory import CreatorMemoryEntry, RelatedEntryHint

# 结论主题相似度阈值（实测校准，见模块 docstring）
SIMILARITY_THRESHOLD = 0.20

# 结论最小长度门槛：短文本的二元组噪声过大
# （实测「书单推荐」vs「书单推荐好」得 0.750，纯属噪声）
MIN_CONCLUSION_LEN = 8


def _normalize(text: str) -> str:
    """去空白 + 小写。"""
    return re.sub(r"\s+", "", (text or "")).lower()


def _bigrams(text: str) -> Set[str]:
    """字符二元组集合（与 module_b_corpus_gate._token_set 同源）。"""
    cleaned = _normalize(text)
    if len(cleaned) < 2:
        return set()
    return {cleaned[i : i + 2] for i in range(len(cleaned) - 1)}


def conclusion_similarity(a: str, b: str) -> float:
    """两条结论的字符二元组 Jaccard 相似度（0.0 ~ 1.0）。"""
    ta, tb = _bigrams(a), _bigrams(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    if not inter:
        return 0.0
    return inter / float(len(ta) + len(tb) - inter)


def _scope_overlaps(
    a: CreatorMemoryEntry,
    b: CreatorMemoryEntry,
) -> bool:
    """适用范围是否重叠。

    - 任一为 `account` 级 → 视为可能重叠（账号级适用范围最广）
    - 两条都是 `direction` 级 → `direction_ids` 有交集才算重叠
    """
    a_account = (a.scope_level or "account") == "account"
    b_account = (b.scope_level or "account") == "account"
    if a_account or b_account:
        return True
    return bool(set(a.direction_ids or []) & set(b.direction_ids or []))


def _evidence_work_ids(entry: CreatorMemoryEntry) -> Set[str]:
    """该经验涉及的全部作品 id（证据 + 各来源快照）。"""
    ids: Set[str] = set()
    for ref in entry.evidence_refs or []:
        nid = (getattr(ref, "note_id", "") or "").strip()
        if nid:
            ids.add(nid)
    for src in entry.sources or []:
        for nid in src.evidence_work_ids or []:
            if (nid or "").strip():
                ids.add(nid)
    return ids


def detect_related_entries(
    new_entry: CreatorMemoryEntry,
    existing: Sequence[CreatorMemoryEntry],
) -> List[RelatedEntryHint]:
    """检出与 `new_entry` **可能相关**的已有经验。

    只产出提示，**不修改任何已有经验**。

    返回按相似度倒序排列的提示列表。
    """
    if new_entry is None:
        return []

    new_conclusion = (new_entry.conclusion or "").strip()
    # 门槛：结论为空 / 过短 → 不做任何比较
    if len(_normalize(new_conclusion)) < MIN_CONCLUSION_LEN:
        return []

    new_key = (new_entry.owner_account_key or "").strip()
    new_works = _evidence_work_ids(new_entry)

    hints: List[RelatedEntryHint] = []
    for old in existing or []:
        if old is None:
            continue
        # 必要条件 1：同账号
        if (old.owner_account_key or "").strip() != new_key:
            continue

        old_conclusion = (old.conclusion or "").strip()
        if len(_normalize(old_conclusion)) < MIN_CONCLUSION_LEN:
            continue

        # 必要条件 2：适用范围重叠
        if not _scope_overlaps(new_entry, old):
            continue

        # 必要条件 3：结论主题相似
        sim = conclusion_similarity(new_conclusion, old_conclusion)
        if sim < SIMILARITY_THRESHOLD:
            continue

        # 增强信号：证据作品交集（非必要条件）
        old_works = _evidence_work_ids(old)
        shared = bool(new_works & old_works)

        reasons = [
            "同账号",
            "适用范围重叠",
            f"结论相似度 {sim:.3f} ≥ {SIMILARITY_THRESHOLD}",
        ]
        if shared:
            reasons.append("证据作品有交集")

        hints.append(
            RelatedEntryHint(
                memory_id=old.memory_id or "",
                conclusion=old_conclusion,
                status=old.status or "",
                scope_level=old.scope_level or "",
                direction_ids=list(old.direction_ids or []),
                relation="possible_overlap",
                similarity=round(sim, 4),
                reason="；".join(reasons),
                evidence_shared=shared,
            )
        )

    hints.sort(key=lambda h: h.similarity, reverse=True)
    return hints


def format_related_hints(hints: Sequence[RelatedEntryHint]) -> str:
    """把并存提示格式化为可读文本（写入 MemorySource.note）。"""
    rows: List[str] = []
    for h in hints or []:
        rows.append(
            f"- {h.memory_id}｜相似度 {h.similarity:.3f}｜状态 {h.status}"
            f"｜范围 {h.scope_level}"
            f"{(' / ' + '、'.join(h.direction_ids)) if h.direction_ids else ''}"
            f"｜{h.reason}｜结论：{h.conclusion}"
        )
    if not rows:
        return ""
    return "可能相关的已有经验（仅提示，需人工判断）：\n" + "\n".join(rows)


__all__ = [
    "SIMILARITY_THRESHOLD",
    "MIN_CONCLUSION_LEN",
    "conclusion_similarity",
    "detect_related_entries",
    "format_related_hints",
]
