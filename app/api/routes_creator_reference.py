from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.models.schemas import (
    CreatorReferenceConfirmRequest,
    CreatorReferenceCreateRequest,
    CreatorReferenceJob,
    CreatorReferenceProfile,
    CreatorReferenceRenameRequest,
    CreatorReferenceSupplementRequest,
    CreatorReferenceUpdateRequest,
)
from app.services.creator_reference_store import list_jobs, list_profiles, load_job, load_profile
from app.services.creator_reference_urls import UrlNotAllowed
from app.services import creator_reference_service as cref

router = APIRouter(prefix="/api/creator-reference", tags=["CreatorReference"])


class JobListResponse(BaseModel):
    jobs: List[CreatorReferenceJob] = Field(default_factory=list)


class ProfileListResponse(BaseModel):
    profiles: List[Dict[str, Any]] = Field(default_factory=list)


def _http_url_error(e: UrlNotAllowed) -> HTTPException:
    return HTTPException(status_code=400, detail=str(e))


@router.post("/jobs", response_model=CreatorReferenceJob)
async def create_job(
    req: CreatorReferenceCreateRequest,
    min_body_notes: int = Query(5, ge=1, le=20),
    max_urls: int = Query(24, ge=3, le=40),
    max_deep_reads: int = Query(12, ge=1, le=24),
    scroll_rounds: int = Query(4, ge=1, le=8),
):
    try:
        return cref.create_job(
            req.homepage_url,
            min_body_notes=min_body_notes,
            max_urls=max_urls,
            max_deep_reads=max_deep_reads,
            scroll_rounds=scroll_rounds,
        )
    except UrlNotAllowed as e:
        raise _http_url_error(e) from e


@router.get("/jobs", response_model=JobListResponse)
async def get_jobs(limit: int = Query(40, ge=1, le=100)):
    return JobListResponse(jobs=list_jobs(limit=limit))


@router.get("/jobs/{job_id}", response_model=CreatorReferenceJob)
async def get_job(job_id: str):
    job = load_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


@router.post("/jobs/{job_id}/interrupt", response_model=CreatorReferenceJob)
async def interrupt_job(job_id: str):
    job = cref.interrupt_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


@router.post("/jobs/{job_id}/supplement", response_model=CreatorReferenceJob)
async def supplement(job_id: str, req: CreatorReferenceSupplementRequest):
    try:
        return cref.supplement_urls(
            job_id, req.note_urls, force_analyze=bool(req.force_analyze)
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="任务不存在")
    except UrlNotAllowed as e:
        raise _http_url_error(e) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/jobs/{job_id}/confirm", response_model=CreatorReferenceProfile)
async def confirm(job_id: str, req: CreatorReferenceConfirmRequest):
    try:
        return cref.confirm_profile(
            job_id,
            profile_name=req.profile_name,
            profile_override=req.profile,
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="任务不存在")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.get("/profiles", response_model=ProfileListResponse)
async def get_profiles(limit: int = Query(50, ge=1, le=100)):
    return ProfileListResponse(profiles=list_profiles(limit=limit))


@router.get("/profiles/{profile_id}", response_model=CreatorReferenceProfile)
async def get_profile(profile_id: str, version: Optional[int] = None):
    rec = load_profile(profile_id, version=version)
    if rec is None:
        raise HTTPException(status_code=404, detail="档案不存在")
    return rec


@router.post("/profiles/{profile_id}/rename", response_model=CreatorReferenceProfile)
async def rename(profile_id: str, req: CreatorReferenceRenameRequest):
    name = (req.profile_name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="profile_name 不能为空")
    try:
        return cref.rename_profile(profile_id, name)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="档案不存在")


@router.post("/profiles/{profile_id}", response_model=CreatorReferenceProfile)
async def update_profile(profile_id: str, req: CreatorReferenceUpdateRequest):
    try:
        return cref.update_confirmed_profile(
            profile_id, req.profile or {}, profile_name=req.profile_name
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="档案不存在")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
