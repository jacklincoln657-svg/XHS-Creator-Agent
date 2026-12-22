"""洞察分批分析编排：保证每一条有效评论都被真正处理。

独立于 `comment_analyzer`，**不改动**它的任何全局限制。

## 为什么需要这一层

`comment_analyzer._normalize_comments` 末尾有 `min(max_comments, 50)` 的硬上限。
只要每批不超过它，就不会截断；但**截断是无声的** —— 若批大小被配大，
覆盖账本会显示「已分析 50 条」而实际发出 80 条，差额就此消失。
因此本层在发出前显式检查，超限直接报错（见 :func:`check_batch_fits`）。

## 批大小不是产品参数

批大小只是实验配置（默认见 :data:`DEFAULT_BATCH_SIZE`），不写进任何数据结构。
后续会根据实验结果单独评估分析器上限与批次策略。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from app.services.research.insight_corpus import CorpusNote

logger = logging.getLogger(__name__)

#: 现有分析器单次可处理的上限（`comment_analyzer._normalize_comments` 的硬上限）。
#: ⚠️ 这是**当前实现的约束**，不是产品设计。调整它需另行评估所有调用方。
ANALYZER_BATCH_LIMIT = 50

#: 实验默认批大小。仅为验证分批能力，**不是产品固定值**。
DEFAULT_BATCH_SIZE = 40

#: 单批最多尝试次数与退避基数（秒）：1s → 2s。
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BACKOFF_SEC = 1.0


class BatchTooLargeError(ValueError):
    """批大小超过分析器上限。抛错而不是让分析器静默截断。"""


class CoverageMismatchError(AssertionError):
    """覆盖账本不闭合：已分析 + 失败条数 != 总数。"""


def check_batch_fits(size: int, limit: int = ANALYZER_BATCH_LIMIT) -> None:
    """批大小超过分析器上限时抛 :class:`BatchTooLargeError`。

    宁可报错，也不接受「发出 80 条、只分析 50 条」这种无声差额。
    """
    if size > limit:
        raise BatchTooLargeError(
            f"batch size {size} exceeds analyzer limit {limit}; "
            "the analyzer would silently truncate it"
        )


@dataclass
class BatchOutcome:
    """一批的执行结果。"""

    note_id: str
    batch_index: int
    #: 本批在**该篇内**的位置索引（0 起），分批不重新编号。
    indices: List[int] = field(default_factory=list)
    status: str = "pending"  # ok | failed
    attempts: int = 0
    error: str = ""
    result: Any = None

    @property
    def size(self) -> int:
        return len(self.indices)


@dataclass
class NoteCoverage:
    """单篇覆盖账本。

    ⚠️ `analyzed` 只统计**成功**批次覆盖的条数；失败批次另记，
    绝不把失败算作已分析。
    """

    note_id: str
    total: int = 0
    analyzed: int = 0
    failed_batches: int = 0
    failed_comments: int = 0
    retries: int = 0
    ok_batches: int = 0

    @property
    def coverage(self) -> float:
        return (self.analyzed / self.total) if self.total else 0.0

    @property
    def complete(self) -> bool:
        return self.total > 0 and self.analyzed == self.total and self.failed_batches == 0

    def assert_balanced(self) -> None:
        """`analyzed + failed_comments == total` 必须成立。"""
        if self.analyzed + self.failed_comments != self.total:
            raise CoverageMismatchError(
                f"{self.note_id}: analyzed={self.analyzed} + "
                f"failed={self.failed_comments} != total={self.total}"
            )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "note_id": self.note_id,
            "total": self.total,
            "analyzed": self.analyzed,
            "failed_batches": self.failed_batches,
            "failed_comments": self.failed_comments,
            "retries": self.retries,
            "coverage": round(self.coverage, 4),
            "complete": self.complete,
        }


@dataclass
class BatchRun:
    """一篇的分批执行结果。"""

    coverage: NoteCoverage
    outcomes: List[BatchOutcome] = field(default_factory=list)

    @property
    def ok_results(self) -> List[Any]:
        """成功批次的结果，按批次顺序。"""
        return [o.result for o in self.outcomes if o.status == "ok"]


def _retry(
    invoke: Callable[[], Any],
    *,
    max_attempts: int,
    backoff_sec: float,
    sleep: Callable[[float], None],
    on_retry: Callable[[], None],
) -> Tuple[bool, Any, int, str]:
    """带指数退避的重试。返回 (成功, 结果, 尝试次数, 错误)。"""
    err = ""
    for attempt in range(1, max_attempts + 1):
        if attempt > 1:
            sleep(backoff_sec * (2 ** (attempt - 2)))
            on_retry()
        try:
            return True, invoke(), attempt, ""
        except Exception as exc:  # noqa: BLE001
            err = str(exc) or exc.__class__.__name__
            logger.warning("insight batch attempt %d failed err=%s", attempt, err)
    return False, None, max_attempts, err


def run_note_batches(
    note: CorpusNote,
    analyze_fn: Callable[[Sequence[str], str], Any],
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_sec: float = DEFAULT_BACKOFF_SEC,
    sleep: Callable[[float], None] = time.sleep,
    limit: int = ANALYZER_BATCH_LIMIT,
) -> BatchRun:
    """对一篇的全部有效评论分批分析。

    - 每批保留**篇内全局位置索引**，分批不重新编号。
    - 失败批次记为失败，**不静默跳过**；重试用尽后仍失败则保留失败状态。
    - `analyze_fn(texts, note_title)` 为注入的分析能力，便于测试与替换。
    """
    check_batch_fits(batch_size, limit)
    coverage = NoteCoverage(note_id=note.note_id, total=note.count)
    run = BatchRun(coverage=coverage)
    rows = note.indexed()
    batches = [rows[i : i + batch_size] for i in range(0, len(rows), batch_size)]

    for batch_index, batch in enumerate(batches):
        indices = [idx for idx, _ in batch]
        texts = [text for _, text in batch]

        def _invoke(texts=texts) -> Any:
            return analyze_fn(texts, note.title)

        ok, result, attempts, err = _retry(
            _invoke,
            max_attempts=max_attempts,
            backoff_sec=backoff_sec,
            sleep=sleep,
            on_retry=lambda: setattr(coverage, "retries", coverage.retries + 1),
        )
        outcome = BatchOutcome(
            note_id=note.note_id,
            batch_index=batch_index,
            indices=indices,
            status="ok" if ok else "failed",
            attempts=attempts,
            error=err,
            result=result,
        )
        run.outcomes.append(outcome)
        if ok:
            coverage.analyzed += len(indices)
            coverage.ok_batches += 1
        else:
            coverage.failed_batches += 1
            coverage.failed_comments += len(indices)

    coverage.assert_balanced()
    return run


def run_corpus_batches(
    notes: Sequence[CorpusNote],
    analyze_fn: Callable[[Sequence[str], str], Any],
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_sec: float = DEFAULT_BACKOFF_SEC,
    sleep: Callable[[float], None] = time.sleep,
    limit: int = ANALYZER_BATCH_LIMIT,
) -> List[BatchRun]:
    """对多篇依次分批分析。"""
    return [
        run_note_batches(
            note,
            analyze_fn,
            batch_size=batch_size,
            max_attempts=max_attempts,
            backoff_sec=backoff_sec,
            sleep=sleep,
            limit=limit,
        )
        for note in notes
    ]


def ledger_summary(runs: Sequence[BatchRun]) -> Dict[str, Any]:
    """汇总覆盖账本。`analyzed_total + failed_total == total` 必须成立。"""
    per_note = [r.coverage.to_dict() for r in runs]
    total = sum(r.coverage.total for r in runs)
    analyzed = sum(r.coverage.analyzed for r in runs)
    failed = sum(r.coverage.failed_comments for r in runs)
    if analyzed + failed != total:
        raise CoverageMismatchError(
            f"corpus: analyzed={analyzed} + failed={failed} != total={total}"
        )
    return {
        "notes": len(runs),
        "total_comments": total,
        "analyzed_comments": analyzed,
        "failed_comments": failed,
        "failed_batches": sum(r.coverage.failed_batches for r in runs),
        "retries": sum(r.coverage.retries for r in runs),
        "coverage": round((analyzed / total) if total else 0.0, 4),
        "all_complete": all(r.coverage.complete for r in runs),
        "per_note": per_note,
    }
