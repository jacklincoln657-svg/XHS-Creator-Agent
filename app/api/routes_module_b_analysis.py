"""账号表现分析 API（独立于 agent_service.run_agent_pipeline）。"""

from __future__ import annotations

import asyncio
from typing import Dict, Set

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.models.module_b_analysis import ModuleBAnalysisRun, ModuleBAnalyzeRequest
from app.services import module_b_analysis_service as ansvc
from app.services.module_b_analysis_store import (
    list_analyses,
    load_analysis,
    new_analysis_id,
    save_analysis,
)
from app.services.own_account_opencli import utc_now_iso
from app.services.own_account_store import load_dataset

router = APIRouter(prefix="/api/module-b-analysis", tags=["ModuleBAnalysis"])

_background: Dict[str, asyncio.Task] = {}
_active: Set[str] = set()


class AnalyzeAccepted(BaseModel):
    analysis_id: str
    dataset_id: str
    status: str
    message: str = "分析已开始，请轮询 GET /api/module-b-analysis/runs/{analysis_id}"


class FollowupRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=500)


class FollowupResponse(BaseModel):
    answer: str
    used_existing_evidence_only: bool = True
    needs_new_data: bool = False


@router.post("/runs", response_model=AnalyzeAccepted)
async def start_analysis(req: ModuleBAnalyzeRequest):
    ds = load_dataset(req.dataset_id)
    if ds is None:
        raise HTTPException(status_code=404, detail="Dataset 不存在")
    if _active:
        raise HTTPException(status_code=409, detail="已有分析任务在跑（并发=1）")

    analysis_id = new_analysis_id()
    ansvc.refresh_dataset_capability(ds)
    shell = ModuleBAnalysisRun(
        analysis_id=analysis_id,
        dataset_id=ds.dataset_id,
        account_role=ds.account_role,
        display_label=ds.display_label or ansvc._default_label(ds.account_role),
        status="running",
        created_at=utc_now_iso(),
        updated_at=utc_now_iso(),
        known_limits=list(ansvc.KNOWN),
        performance_comparison_available=bool(ds.performance_comparison_available),
        analysis_capability_notes=list(ds.analysis_capability_notes or []),
    )
    save_analysis(shell)

    async def _wrapped():
        _active.add(analysis_id)
        try:
            await asyncio.to_thread(
                lambda: ansvc.run_analysis(req, analysis_id=analysis_id)
            )
        except Exception as e:
            rec = load_analysis(analysis_id)
            if rec:
                rec.status = "failed"
                rec.error = str(e)
                rec.updated_at = utc_now_iso()
                save_analysis(rec)
        finally:
            _active.discard(analysis_id)
            _background.pop(analysis_id, None)

    _background[analysis_id] = asyncio.create_task(_wrapped())
    return AnalyzeAccepted(
        analysis_id=analysis_id, dataset_id=req.dataset_id, status="running"
    )


@router.get("/runs")
async def get_runs(limit: int = 40):
    return {"analyses": list_analyses(limit=limit)}


@router.get("/runs/{analysis_id}", response_model=ModuleBAnalysisRun)
async def get_run(analysis_id: str):
    rec = load_analysis(analysis_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="分析不存在")
    return rec


@router.post("/runs/{analysis_id}/followup", response_model=FollowupResponse)
async def followup(analysis_id: str, req: FollowupRequest):
    rec = load_analysis(analysis_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="分析不存在")
    q = req.question.strip().lower()
    blobs: list[str] = []
    for s in rec.single_note:
        blobs.append(
            f"[{s.note_id}] {s.discussion_topic} | {s.agreement} | {s.disagreement}"
        )
    for c in rec.cross_work:
        blobs.append(f"[cross] {c.observation} | boundary={c.conclusion_boundary}")
    for e in rec.experience_candidates:
        blobs.append(f"[cand] {e.conclusion} | conf={e.confidence}")
    toks = [t for t in q.replace("？", " ").replace("?", " ").split() if len(t) > 1]
    hits = [b for b in blobs if any(tok in b.lower() for tok in toks)] if toks else []
    if not hits:
        return FollowupResponse(
            answer=(
                "现有分析证据中找不到与该问题直接相关的段落。"
                "若需新作品或新评论，请重新构建 Dataset（needs_new_data）。"
            ),
            needs_new_data=True,
        )
    return FollowupResponse(
        answer="基于已有证据（未爬取新数据）：\n- " + "\n- ".join(hits[:5]),
        needs_new_data=False,
    )
