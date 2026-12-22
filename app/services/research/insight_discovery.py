"""B 层洞察记录：结构固定、维度自由。

## 设计边界（本步不做的事）

- **不做跨批次合并**：每条记录属于某一批，`batch` 字段标明来源。
- **不做归纳**：相同观点的多条记录各自保留，是否合并留给后续步骤。
- **不做 A/B/C 综合**：只定义单条洞察的记录与校验。

## 为什么结构固定、维度自由

不同题材的评论区信息形态不同，所以**不预设分类**（没有「困难/需求/行动」这类槽位），
`label` 由模型按内容自由命名。但每条记录的形状一致，否则后续无法比较、合并与核对。

## 为什么不信模型自报的数量

`support_count` 由程序按**去重后的合法索引**计算（复用
:func:`app.services.comment.comment_consensus.validate_claims` 的同一口径）。
模型只说「这条洞察由哪几条评论支撑」，说「几条」不算数。

## 为什么不用索引重叠判断两条洞察是否相同

同一观点可能由完全不同的评论支持，同一条评论也可能支持多个不同观点。
索引只是线索，不是同一性判据。本模块**不提供**任何按索引合并的函数。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from app.services.comment.comment_consensus import validate_claims

#: 一条洞察最少需要几个不同的支撑评论才算「有多条证据」。
#: 单条评论也可以是有效洞察（`supported=False`），只是不构成群体判断。
MIN_GROUP_SUPPORT = 2


@dataclass
class InsightRecord:
    """一条 B 层洞察。"""

    note_id: str
    batch: int
    observation: str
    #: 模型给出，程序校验；**篇内位置索引**，分批不重新编号。
    source_indices: List[int] = field(default_factory=list)
    #: 程序计算：合法索引去重后的条数。
    support_count: int = 0
    #: 模型自由命名，无枚举、无归一化、不承担合并逻辑。
    label: str = ""
    #: 被剔除的非法索引（越界 / 非整数），保留以便核对模型质量。
    rejected_indices: List[int] = field(default_factory=list)

    @property
    def supported(self) -> bool:
        """是否构成群体判断（≥2 条不同评论）。"""
        return self.support_count >= MIN_GROUP_SUPPORT

    def to_dict(self) -> Dict[str, Any]:
        return {
            "note_id": self.note_id,
            "batch": self.batch,
            "observation": self.observation,
            "source_indices": list(self.source_indices),
            "support_count": self.support_count,
            "label": self.label,
            "supported": self.supported,
            "rejected_indices": list(self.rejected_indices),
        }


def _split_valid(
    raw: Sequence[Any], total: int
) -> tuple[List[int], List[int]]:
    """拆分合法索引与越界索引（去重、保序）。

    非整数项直接丢弃（记为 -1 之外的约定：不进入 rejected，因为没有数值意义）。
    """
    valid: List[int] = []
    rejected: List[int] = []
    seen: Set[int] = set()
    for item in raw or []:
        try:
            n = int(item)
        except (TypeError, ValueError):
            continue
        if n < 0 or n >= total:
            if n not in rejected:
                rejected.append(n)
            continue
        if n not in seen:
            seen.add(n)
            valid.append(n)
    return valid, rejected


def build_insight_record(
    *,
    note_id: str,
    batch: int,
    observation: str,
    source_indices: Sequence[Any],
    label: str = "",
    total_comments: int,
) -> Optional[InsightRecord]:
    """构造一条洞察记录。

    - `source_indices` 越界项被剔除并记入 `rejected_indices`。
    - `support_count` 由程序按去重后的合法索引计算。
    - `observation` 为空时返回 ``None``（不产生空记录）。
    - **全部索引都越界时返回 ``None``**：零证据记录不得进入 B 层，
      否则会与归纳层「每条记录必须有证据」的约束冲突。
    """
    text = (observation or "").strip()
    if not text:
        return None
    valid, rejected = _split_valid(source_indices, max(0, int(total_comments)))
    if not valid:
        # 部分非法 → 保留合法索引（见上）；全部非法 → 不产出记录。
        return None
    return InsightRecord(
        note_id=note_id,
        batch=int(batch),
        observation=text,
        source_indices=valid,
        support_count=len(valid),
        label=(label or "").strip(),
        rejected_indices=rejected,
    )


def build_insight_records(
    raw_records: Iterable[Dict[str, Any]],
    *,
    note_id: str,
    batch: int,
    total_comments: int,
) -> List[InsightRecord]:
    """批量构造。`raw_records` 为模型输出的原始 dict 列表。"""
    out: List[InsightRecord] = []
    for raw in raw_records or []:
        if not isinstance(raw, dict):
            continue
        rec = build_insight_record(
            note_id=note_id,
            batch=batch,
            observation=str(raw.get("observation") or ""),
            source_indices=raw.get("source_indices") or [],
            label=str(raw.get("label") or ""),
            total_comments=total_comments,
        )
        if rec is not None:
            out.append(rec)
    return out


def supported_index_count(records: Sequence[InsightRecord]) -> int:
    """被至少一条洞察引用的不同评论数（覆盖率用，与记录条数无关）。"""
    used: Set[int] = set()
    for rec in records:
        used.update(rec.source_indices)
    return len(used)


def index_multiplicity(records: Sequence[InsightRecord]) -> Dict[int, int]:
    """每个索引被多少条洞察引用。

    ⚠️ 值 > 1 是**正常的**（一条评论可以支持多个不同观点），不是错误。
    """
    counts: Dict[int, int] = {}
    for rec in records:
        for idx in rec.source_indices:
            counts[idx] = counts.get(idx, 0) + 1
    return counts


def validate_record_indices(
    records: Sequence[InsightRecord], total_comments: int
) -> None:
    """断言所有索引都在范围内、`support_count` 与去重后的索引数一致。"""
    for rec in records:
        if rec.support_count != len(set(rec.source_indices)):
            raise AssertionError(
                f"{rec.note_id}#{rec.batch}: support_count {rec.support_count} "
                f"!= unique indices {len(set(rec.source_indices))}"
            )
        for idx in rec.source_indices:
            if idx < 0 or idx >= total_comments:
                raise AssertionError(
                    f"{rec.note_id}#{rec.batch}: index {idx} out of range "
                    f"0..{total_comments - 1}"
                )


def records_to_dicts(records: Sequence[InsightRecord]) -> List[Dict[str, Any]]:
    return [r.to_dict() for r in records]
