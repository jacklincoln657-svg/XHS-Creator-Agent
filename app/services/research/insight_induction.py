"""分层归纳的纯程序校验：映射闭合、证据不凭空增加、少数观点存活。

## 两种映射必须分开检查

- **归纳映射**：上一层记录归入哪条下一层记录。要求每条输入**恰好**归属一次。
- **证据映射**：最终洞察能追溯到哪些原始评论。要求输出证据**不得超出**它所合并的输入证据的并集。

只证明「记录没丢」不等于「原始证据没丢」：模型完全可能保留记录、却在证据里塞入
输入中没有的索引。因此两者都要断言。

## 为什么不预设压缩目标

每层输出规模由模型的真实归纳结果决定。`max_records_per_call` 只是**单次调用的输入上限**，
不是「必须压缩到 N 条」。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

#: 证据标识：(note_id, 篇内位置索引)。
EvidenceKey = Tuple[str, int]


def evidence_key(note_id: str, index: Any) -> Optional[EvidenceKey]:
    """规范化为证据键；非法索引返回 ``None``。"""
    try:
        n = int(index)
    except (TypeError, ValueError):
        return None
    if n < 0:
        return None
    return (str(note_id), n)


@dataclass
class InducedRecord:
    """一层归纳后的记录。"""

    observation: str
    evidence: List[EvidenceKey] = field(default_factory=list)
    label: str = ""
    relation: str = "merged"
    distinction: str = ""
    #: 本批输入中的序号（0 起），**全局下标**（跨批时已加偏移）。
    #: 旧归纳契约要求闭合覆盖；综合契约只要求指向真实输入，可重复、可不覆盖全部。
    merged_from: List[int] = field(default_factory=list)
    layer: int = 0
    #: `original` = 提取阶段的原始洞察（不经 LLM 改写）；
    #: `synthesis` = 综合阶段新增的洞察。
    kind: str = "original"

    @property
    def support_count(self) -> int:
        return len(set(self.evidence))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "observation": self.observation,
            "label": self.label,
            "evidence": [{"note_id": n, "index": i} for n, i in self.evidence],
            "support_count": self.support_count,
            "relation": self.relation,
            "distinction": self.distinction,
            "merged_from": list(self.merged_from),
            "layer": self.layer,
            "kind": self.kind,
        }

    @classmethod
    def from_dict(cls, row: Dict[str, Any]) -> "InducedRecord":
        """从 :meth:`to_dict` 的输出重建记录。

        `support_count` 是派生字段（由 evidence 去重算出），读取时忽略。
        证据兼容 `{"note_id", "index"}` 与 `[note_id, index]` 两种写法。
        """
        evidence = []
        for item in row.get("evidence") or []:
            if isinstance(item, dict):
                evidence.append((str(item.get("note_id")), int(item.get("index") or 0)))
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                evidence.append((str(item[0]), int(item[1])))
        return cls(
            observation=str(row.get("observation") or ""),
            evidence=evidence,
            label=str(row.get("label") or ""),
            relation=str(row.get("relation") or "merged"),
            distinction=str(row.get("distinction") or ""),
            merged_from=[int(i) for i in (row.get("merged_from") or [])],
            layer=int(row.get("layer") or 0),
            kind=str(row.get("kind") or "original"),
        )


class InductionMappingError(AssertionError):
    """映射不闭合或证据凭空增加。"""


def check_mapping_closure(
    outputs: Sequence[InducedRecord], total_inputs: int
) -> None:
    """每条输入记录必须**有且只有一个**归属。

    ⚠️ 用于「全量整理」契约（旧归纳）。综合契约**不使用**它：
    原始记录不经 LLM，天然不丢；综合记录允许为 0 条。
    综合阶段改用 :func:`check_synthesis_refs`。

    - 遗漏 ⇒ 信息在中间层被静默丢弃。
    - 重复归属 ⇒ 同一记录被算进两条洞察，后续统计会虚高。
    """
    seen: Dict[int, int] = {}
    for pos, rec in enumerate(outputs):
        for src in rec.merged_from:
            if src < 0 or src >= total_inputs:
                raise InductionMappingError(
                    f"output[{pos}] merged_from {src} out of range 0..{total_inputs - 1}"
                )
            if src in seen:
                raise InductionMappingError(
                    f"input {src} claimed twice: output[{seen[src]}] and output[{pos}]"
                )
            seen[src] = pos
    missing = [i for i in range(total_inputs) if i not in seen]
    if missing:
        raise InductionMappingError(
            f"{len(missing)} input records lost: {missing[:20]}"
        )


def check_synthesis_refs(
    outputs: Sequence[InducedRecord], total_inputs: int
) -> None:
    """综合记录的 `merged_from` 必须指向真实输入（可重复指向，不必覆盖全部）。

    与 :func:`check_mapping_closure` 的区别：

    - **不要求**每条输入都被认领（未被综合的记录以原始形式保留）；
    - **不禁止**同一输入被多条综合记录引用（同一事实可支撑多个理解）；
    - 但**禁止**越界下标：引用了不存在的输入就是编造。
    """
    for pos, rec in enumerate(outputs):
        if not rec.merged_from:
            raise InductionMappingError(
                f"synthesis[{pos}] has empty merged_from; cannot trace its source"
            )
        for src in rec.merged_from:
            if src < 0 or src >= total_inputs:
                raise InductionMappingError(
                    f"synthesis[{pos}] merged_from {src} out of range 0..{total_inputs - 1}"
                )


def check_evidence_grounded(
    outputs: Sequence[InducedRecord],
    input_evidence: Sequence[Sequence[EvidenceKey]],
) -> None:
    """输出证据必须来自它所合并的输入证据，不得凭空增加。"""
    for pos, rec in enumerate(outputs):
        allowed: Set[EvidenceKey] = set()
        for src in rec.merged_from:
            if 0 <= src < len(input_evidence):
                allowed.update(input_evidence[src])
        extra = set(rec.evidence) - allowed
        if extra:
            raise InductionMappingError(
                f"output[{pos}] cites evidence not present in its inputs: "
                f"{sorted(extra)[:10]}"
            )
        if not rec.evidence:
            raise InductionMappingError(f"output[{pos}] has no evidence")


def minority_markers(
    leaf_evidence: Sequence[Sequence[EvidenceKey]], limit: int = 20
) -> List[EvidenceKey]:
    """挑选「少数观点」标记：只由一条记录/一条评论支持的证据。

    确定性选取（按 note_id、index 排序），保证实验可复现。
    """
    counts: Dict[EvidenceKey, int] = {}
    for ev in leaf_evidence:
        for key in set(ev):
            counts[key] = counts.get(key, 0) + 1
    singles = sorted(k for k, c in counts.items() if c == 1)
    return singles[:limit]


def minority_survival(
    outputs: Sequence[InducedRecord], markers: Iterable[EvidenceKey]
) -> Dict[str, Any]:
    """检查每个少数观点标记是否仍出现在某一层输出的证据里。

    「仍存在」指某个输出的证据包含该标记；不要求它保持独立记录，
    但独立表达与否另由 :func:`minority_still_distinct` 判断。
    """
    pool: Set[EvidenceKey] = set()
    for rec in outputs:
        pool.update(rec.evidence)
    markers = list(markers)
    alive = [m for m in markers if m in pool]
    lost = [m for m in markers if m not in pool]
    return {
        "total": len(markers),
        "alive": len(alive),
        "lost": len(lost),
        "lost_markers": [{"note_id": n, "index": i} for n, i in lost],
    }


def minority_still_distinct(
    outputs: Sequence[InducedRecord], markers: Iterable[EvidenceKey]
) -> Dict[str, Any]:
    """少数观点是否仍**独立表达**（独占一条记录），而不是被并进大条目。"""
    owner: Dict[EvidenceKey, List[int]] = {}
    for pos, rec in enumerate(outputs):
        for key in set(rec.evidence):
            owner.setdefault(key, []).append(pos)
    absorbed: List[Dict[str, Any]] = []
    distinct = 0
    for key in markers:
        positions = owner.get(key) or []
        if not positions:
            continue
        rec = outputs[positions[0]]
        if rec.support_count <= 2:
            distinct += 1
        else:
            absorbed.append(
                {
                    "note_id": key[0],
                    "index": key[1],
                    "absorbed_into_support": rec.support_count,
                }
            )
    return {"distinct": distinct, "absorbed": len(absorbed), "absorbed_detail": absorbed}


def absorbed_minority_protection(
    outputs: Sequence[InducedRecord],
    input_records: Sequence[InducedRecord],
    markers: Iterable[EvidenceKey],
) -> List[Dict[str, Any]]:
    """检查被吸收的少数观点是否仍保留了自己的观点与证据。

    规则：单证据记录若被合并进大条目，其 observation 不得被吞掉，且证据必须仍在。
    返回问题列表（空表示通过）。
    """
    problems: List[Dict[str, Any]] = []
    owner: Dict[EvidenceKey, List[int]] = {}
    for pos, rec in enumerate(outputs):
        for key in set(rec.evidence):
            owner.setdefault(key, []).append(pos)

    for key in markers:
        positions = owner.get(key) or []
        if not positions:
            continue
        rec = outputs[positions[0]]
        if rec.support_count <= 2:
            continue  # 仍独立表达
        # 被吸收：其来源记录的观点文字必须能在输出中找到痕迹
        srcs = [input_records[i] for i in rec.merged_from if 0 <= i < len(input_records)]
        marker_src = next((s for s in srcs if key in s.evidence), None)
        if marker_src is None:
            problems.append(
                {"note_id": key[0], "index": key[1], "issue": "source record not in merged_from"}
            )
            continue
        if marker_src.observation and marker_src.observation[:12] not in rec.observation:
            problems.append(
                {
                    "note_id": key[0],
                    "index": key[1],
                    "issue": "absorbed observation text not preserved",
                    "source": marker_src.observation[:40],
                    "output": rec.observation[:40],
                }
            )
    return problems


def conflicts_preserved(
    outputs: Sequence[InducedRecord], input_records: Sequence[InducedRecord]
) -> List[Dict[str, Any]]:
    """冲突关系不得在中间层消失：输入中的 conflict 必须体现在输出里。

    允许两种体现：输出本身标为 conflict，或输出明确保留双方证据且 relation 非 merged-only。
    这里采用**严格判据**：输入 conflict 的来源记录，其证据必须出现在某个
    relation 为 conflict 的输出中。
    """
    conflict_inputs = [
        (i, r) for i, r in enumerate(input_records) if r.relation == "conflict"
    ]
    if not conflict_inputs:
        return []
    conflict_evidence = {
        k for r in outputs if r.relation == "conflict" for k in r.evidence
    }
    problems: List[Dict[str, Any]] = []
    for idx, rec in conflict_inputs:
        if not rec.evidence:
            continue
        if not (set(rec.evidence) & conflict_evidence):
            problems.append(
                {
                    "input_index": idx,
                    "evidence": [{"note_id": n, "index": i} for n, i in rec.evidence[:3]],
                    "issue": "conflict not carried into any conflict output",
                }
            )
    return problems


def layer_metrics(
    outputs: Sequence[InducedRecord],
    total_inputs: int,
    markers: Sequence[EvidenceKey],
    input_records: Optional[Sequence[InducedRecord]] = None,
) -> Dict[str, Any]:
    """单层汇总指标。"""
    out = {
        "inputs": total_inputs,
        "outputs": len(outputs),
        "evidence_total": len({k for r in outputs for k in r.evidence}),
        "single_evidence": sum(1 for r in outputs if r.support_count == 1),
        "conflicts": sum(1 for r in outputs if r.relation == "conflict"),
        "minority": minority_survival(outputs, markers),
        "minority_distinct": minority_still_distinct(outputs, markers),
    }
    if input_records is not None:
        out["minority_protection"] = absorbed_minority_protection(
            outputs, input_records, markers
        )
        out["conflicts_preserved"] = conflicts_preserved(outputs, input_records)
    return out
