"""创作实验建议 API。

独立于 `routes_module_b_analysis`（分析链路不受影响）。
生成走后台任务 + 轮询（沿用 Stage 2 的并发=1 范式）。
"""

from __future__ import annotations

import asyncio
import json
from typing import Dict, List, Optional, Set

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.models.module_b_experiment import CreationExperiment
from app.services import module_b_experiment_store as store
from app.services.module_b_analysis_store import load_analysis
from app.services.own_account_opencli import utc_now_iso
from app.services.own_account_store import load_dataset

router = APIRouter(prefix="/api/module-b-experiments", tags=["ModuleBExperiment"])

_background: Dict[str, asyncio.Task] = {}
_active: Set[str] = set()


class GenerateRequest(BaseModel):
    analysis_id: str
    # official=正式模式（synthetic 不得参与表现向结论）
    # simulation=模拟测试模式（允许模拟后台基线，全程标注模拟）
    mode: str = "official"


class GenerateAccepted(BaseModel):
    analysis_id: str
    status: str
    message: str = "实验建议生成已开始，请轮询 GET /api/module-b-experiments?analysis_id=..."


class ReviewRequest(BaseModel):
    action: str = Field(..., description="accept | reject | edit")
    note: str = ""
    # edit 时的内容更新
    title: Optional[str] = None
    hypothesis: Optional[str] = None
    change_plan: Optional[str] = None
    pass_condition: Optional[str] = None
    fail_condition: Optional[str] = None


class ExecutionRequest(BaseModel):
    status: str = Field(..., description="in_progress | completed | evaluated")
    adopted_change: str = ""
    followup_note_ids: List[str] = Field(default_factory=list)
    observed_metrics: List[dict] = Field(default_factory=list)
    conclusion: Optional[str] = None
    conclusion_note: str = ""
    recorded_by: str = ""
    note: str = ""


class GenerateResult(BaseModel):
    analysis_id: str
    mode: str
    experiment_count: int = 0
    experiments: List[CreationExperiment] = Field(default_factory=list)
    diagnostics: List[str] = Field(default_factory=list)


@router.post("/generate", response_model=GenerateAccepted)
async def generate_experiments(req: GenerateRequest):
    rec = load_analysis(req.analysis_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="分析不存在")
    mode = (req.mode or "official").strip().lower()
    if mode not in ("official", "simulation"):
        raise HTTPException(400, detail="mode 仅支持 official | simulation")
    if _active:
        raise HTTPException(status_code=409, detail="已有实验生成任务在跑（并发=1）")

    async def _wrapped():
        _active.add(req.analysis_id)
        try:
            await asyncio.to_thread(_run_generate, req.analysis_id, mode)
        finally:
            _active.discard(req.analysis_id)
            _background.pop(req.analysis_id, None)

    _background[req.analysis_id] = asyncio.create_task(_wrapped())
    return GenerateAccepted(analysis_id=req.analysis_id, status="running")


def _run_generate(analysis_id: str, mode: str) -> GenerateResult:
    from app.services.module_b_experiments import build_experiments

    run = load_analysis(analysis_id)
    if run is None:
        return GenerateResult(analysis_id=analysis_id, mode=mode)
    ds = load_dataset(run.dataset_id)
    if ds is None:
        return GenerateResult(analysis_id=analysis_id, mode=mode)

    now = utc_now_iso()
    experiments, diagnostics = build_experiments(run, ds, mode=mode, now=now)
    store.delete_experiments_by_analysis(analysis_id)
    for exp in experiments:
        store.save_experiment(exp)
    return GenerateResult(
        analysis_id=analysis_id,
        mode=mode,
        experiment_count=len(experiments),
        experiments=experiments,
        diagnostics=diagnostics,
    )


@router.get("", response_model=GenerateResult)
async def get_experiments(analysis_id: str = "", limit: int = 100):
    rows = store.list_experiments(analysis_id=analysis_id, limit=limit)
    return GenerateResult(
        analysis_id=analysis_id,
        mode="",
        experiment_count=len(rows),
        experiments=rows,
        diagnostics=[],
    )


@router.get("/{experiment_id}", response_model=CreationExperiment)
async def get_experiment(experiment_id: str):
    rec = store.load_experiment(experiment_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="实验建议不存在")
    return rec


@router.post("/{experiment_id}/review", response_model=CreationExperiment)
async def review_experiment(experiment_id: str, req: ReviewRequest):
    rec = store.load_experiment(experiment_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="实验建议不存在")

    action = (req.action or "").strip().lower()
    now = utc_now_iso()
    try:
        if action == "accept":
            out = store.apply_transition(
                rec, target="accepted", note=req.note, updated_at=now
            )
        elif action == "reject":
            out = store.apply_transition(
                rec, target="rejected", note=req.note, updated_at=now
            )
        elif action == "edit":
            out = store.apply_transition(
                rec,
                target="edit",
                note=req.note,
                updated_at=now,
                content_updates={
                    "title": req.title or "",
                    "hypothesis": req.hypothesis or "",
                    "change_plan": req.change_plan or "",
                    "pass_condition": req.pass_condition or "",
                    "fail_condition": req.fail_condition or "",
                },
            )
        else:
            raise HTTPException(400, detail="action 仅支持 accept | reject | edit")
    except store.ExperimentTransitionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return out


@router.post("/{experiment_id}/execution", response_model=CreationExperiment)
async def record_execution(experiment_id: str, req: ExecutionRequest):
    rec = store.load_experiment(experiment_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="实验建议不存在")

    target = (req.status or "").strip().lower()
    now = utc_now_iso()
    try:
        out = store.apply_transition(
            rec,
            target=target,
            adopted_change=req.adopted_change,
            followup_note_ids=req.followup_note_ids,
            observed_metrics=req.observed_metrics,
            conclusion=req.conclusion,
            conclusion_note=req.conclusion_note,
            note=req.note,
            recorded_by=req.recorded_by,
            updated_at=now,
        )
    except store.ExperimentTransitionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return out
