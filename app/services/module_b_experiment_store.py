"""创作实验建议落盘 + 状态机校验。

落盘位置：data/raw/module_b_experiments/{experiment_id}.json

状态机
------
    proposed → accepted → in_progress → completed → evaluated
       └──────→ rejected（拒绝分支；rejected / evaluated 为终态）

流转规则（程序强制）
--------------------
- `proposed → accepted`：采纳建议。
- `accepted → in_progress`：开始执行，**必须**已记录 `adopted_change`。
- `in_progress → completed`：作品已发布，**必须**已记录 `followup_note_ids`。
- `completed → evaluated`：写结论，**必须**已记录 `conclusion`。
- 任意未进入 `accepted` 的状态可直接 `rejected`（含 `proposed`/`accepted`/`in_progress`）。
- `rejected` 与 `evaluated` 为终态，不可再流转。

**结论只做人工记录**：系统不自动推断因果，不自动计算显著性。
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.models.module_b_experiment import (
    CreationExperiment,
    ExperimentConclusion,
    can_transition,
)
from app.services.research.run_store import atomic_write_json

EXPERIMENTS_DIR = Path("data/raw/module_b_experiments")

# 合法结论集合
VALID_CONCLUSIONS = (
    "effective",
    "no_change",
    "ineffective",
    "insufficient_evidence",
)


class ExperimentTransitionError(ValueError):
    """非法状态流转。"""


def new_experiment_id() -> str:
    return "exp_" + uuid.uuid4().hex[:10]


def experiment_path(experiment_id: str) -> Path:
    safe = re.sub(r"[^\w\-]", "_", experiment_id)[:120]
    return EXPERIMENTS_DIR / f"{safe}.json"


def save_experiment(
    exp: CreationExperiment | Dict[str, Any],
) -> CreationExperiment:
    if isinstance(exp, dict):
        rec = CreationExperiment.model_validate(exp)
    else:
        rec = exp
    atomic_write_json(experiment_path(rec.experiment_id), rec.model_dump(mode="json"))
    return rec


def load_experiment(experiment_id: str) -> Optional[CreationExperiment]:
    path = experiment_path(experiment_id)
    if not path.is_file():
        return None
    try:
        return CreationExperiment.model_validate(
            json.loads(path.read_text(encoding="utf-8"))
        )
    except Exception:
        return None


def list_experiments(
    *,
    analysis_id: str = "",
    dataset_id: str = "",
    limit: int = 100,
) -> List[CreationExperiment]:
    if not EXPERIMENTS_DIR.exists():
        return []
    rows: List[CreationExperiment] = []
    for p in EXPERIMENTS_DIR.glob("*.json"):
        try:
            rec = CreationExperiment.model_validate(
                json.loads(p.read_text(encoding="utf-8"))
            )
        except Exception:
            continue
        if analysis_id and rec.analysis_id != analysis_id:
            continue
        if dataset_id and rec.dataset_id != dataset_id:
            continue
        rows.append(rec)
    rows.sort(key=lambda e: e.updated_at or e.created_at or "", reverse=True)
    return rows[: max(1, int(limit))]


def delete_experiments_by_analysis(analysis_id: str) -> int:
    """删除某次分析下的全部实验（重新生成前调用）。"""
    n = 0
    for rec in list_experiments(analysis_id=analysis_id, limit=100000):
        try:
            experiment_path(rec.experiment_id).unlink()
            n += 1
        except OSError:
            continue
    return n


# ─────────────────────────── 状态机 ───────────────────────────

def _validate_execution_payload(
    target: str,
    *,
    adopted_change: str,
    followup_note_ids: List[str],
    conclusion: Optional[str],
) -> Optional[str]:
    """返回错误原因；None 表示通过。"""
    if target == "in_progress" and not (adopted_change or "").strip():
        return "in_progress 需要已实际采用的内容调整（adopted_change）"
    if target == "completed" and not followup_note_ids:
        return "completed 需要至少一个后续作品 ID（followup_note_ids）"
    if target == "evaluated":
        if not conclusion:
            return "evaluated 需要实验结论（conclusion）"
        if conclusion not in VALID_CONCLUSIONS:
            return (
                f"conclusion 非法：{conclusion}；"
                f"仅支持 {', '.join(VALID_CONCLUSIONS)}"
            )
    return None


def apply_transition(
    rec: CreationExperiment,
    *,
    target: str,
    adopted_change: str = "",
    followup_note_ids: Optional[List[str]] = None,
    observed_metrics: Optional[List[Dict[str, Any]]] = None,
    conclusion: Optional[str] = None,
    conclusion_note: str = "",
    note: str = "",
    recorded_by: str = "",
    updated_at: str = "",
    content_updates: Optional[Dict[str, str]] = None,
) -> CreationExperiment:
    """执行一次状态流转 + 记录。非法流转抛 `ExperimentTransitionError`。

    `target="edit"`：仅更新内容（title / hypothesis / change_plan /
    pass_condition / fail_condition）与备注，**不改变状态**。
    """
    followup_note_ids = list(followup_note_ids or [])

    if target == "edit":
        data = rec.model_dump()
        for field, value in (content_updates or {}).items():
            if field in (
                "title",
                "hypothesis",
                "change_plan",
                "pass_condition",
                "fail_condition",
            ) and isinstance(value, str):
                data[field] = value
        data["review_note"] = note or rec.review_note
        if updated_at:
            data["updated_at"] = updated_at
        return save_experiment(CreationExperiment.model_validate(data))

    if not can_transition(rec.status, target):
        raise ExperimentTransitionError(
            f"非法状态流转：{rec.status} → {target}"
            f"（当前状态允许流转到 {list(_allowed_from(rec.status))}）"
        )

    err = _validate_execution_payload(
        target,
        adopted_change=adopted_change,
        followup_note_ids=followup_note_ids,
        conclusion=conclusion,
    )
    if err:
        raise ExperimentTransitionError(err)

    execution = rec.execution.model_copy(deep=True) if rec.execution else None
    if execution is None:
        from app.models.module_b_experiment import ExperimentExecution

        execution = ExperimentExecution()

    if adopted_change.strip():
        execution.adopted_change = adopted_change.strip()
    if followup_note_ids:
        execution.followup_note_ids = followup_note_ids
    if observed_metrics:
        from app.models.module_b_experiment import ObservedValue

        execution.observed_metrics = [
            ObservedValue.model_validate(m) if isinstance(m, dict) else m
            for m in observed_metrics
        ]
    if conclusion:
        execution.conclusion = conclusion  # type: ignore[assignment]
    if conclusion_note:
        execution.conclusion_note = conclusion_note
    if recorded_by:
        execution.recorded_by = recorded_by
    if target in ("in_progress", "completed", "evaluated"):
        execution.recorded_at = updated_at or execution.recorded_at

    rec.execution = execution
    rec.status = target  # type: ignore[assignment]
    if note:
        rec.review_note = note
    if updated_at:
        rec.updated_at = updated_at
    return save_experiment(rec)


def _allowed_from(status: str) -> Tuple[str, ...]:
    from app.models.module_b_experiment import ALLOWED_TRANSITIONS

    return ALLOWED_TRANSITIONS.get(status, ())


__all__ = [
    "EXPERIMENTS_DIR",
    "ExperimentTransitionError",
    "VALID_CONCLUSIONS",
    "apply_transition",
    "delete_experiments_by_analysis",
    "experiment_path",
    "list_experiments",
    "load_experiment",
    "new_experiment_id",
    "save_experiment",
]
