"""账号创作参考：任务与档案版本落盘（独立于选题 session / research_runs）。"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.models.schemas import CreatorReferenceJob, CreatorReferenceProfile
from app.services.research.run_store import atomic_write_json

JOBS_DIR = Path("data/raw/creator_reference_jobs")
PROFILES_DIR = Path("data/raw/creator_reference_profiles")
ACTIVE_JOB_STATUSES = frozenset({"queued", "running"})


def new_id() -> str:
    return uuid.uuid4().hex


def job_path(job_id: str) -> Path:
    return JOBS_DIR / f"{job_id}.json"


def profile_dir(profile_id: str) -> Path:
    return PROFILES_DIR / profile_id


def profile_meta_path(profile_id: str) -> Path:
    return profile_dir(profile_id) / "meta.json"


def profile_version_path(profile_id: str, version: int) -> Path:
    return profile_dir(profile_id) / "versions" / f"{int(version)}.json"


def save_job(job: CreatorReferenceJob | Dict[str, Any]) -> CreatorReferenceJob:
    if isinstance(job, dict):
        rec = CreatorReferenceJob.model_validate(job)
    else:
        rec = job
    atomic_write_json(job_path(rec.job_id), rec.model_dump(mode="json"))
    return rec


def load_job(job_id: str) -> Optional[CreatorReferenceJob]:
    path = job_path(job_id)
    if not path.is_file():
        return None
    try:
        return CreatorReferenceJob.model_validate(
            json.loads(path.read_text(encoding="utf-8"))
        )
    except Exception:
        return None


def list_jobs(*, limit: int = 40) -> List[CreatorReferenceJob]:
    if not JOBS_DIR.exists():
        return []
    rows: List[CreatorReferenceJob] = []
    for p in JOBS_DIR.glob("*.json"):
        try:
            rows.append(
                CreatorReferenceJob.model_validate(
                    json.loads(p.read_text(encoding="utf-8"))
                )
            )
        except Exception:
            continue
    rows.sort(key=lambda j: j.updated_at or j.created_at or "", reverse=True)
    return rows[: max(1, int(limit))]


def save_profile(
    profile: CreatorReferenceProfile,
    *,
    bump_version: bool = False,
) -> CreatorReferenceProfile:
    if bump_version:
        profile = profile.model_copy(update={"version": int(profile.version or 1) + 1})
    pid = profile.profile_id
    atomic_write_json(
        profile_version_path(pid, profile.version),
        profile.model_dump(mode="json"),
    )
    meta = {
        "profile_id": pid,
        "latest_version": profile.version,
        "status": profile.status,
        "profile_name": profile.profile_name,
        "creator_name": profile.creator_name,
        "homepage_url": profile.homepage_url,
        "updated_at": profile.updated_at,
        "confirmed_at": profile.confirmed_at,
    }
    atomic_write_json(profile_meta_path(pid), meta)
    return profile


def load_profile(
    profile_id: str, *, version: Optional[int] = None
) -> Optional[CreatorReferenceProfile]:
    meta_p = profile_meta_path(profile_id)
    if not meta_p.is_file():
        return None
    try:
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
    except Exception:
        return None
    ver = int(version if version is not None else meta.get("latest_version") or 1)
    vp = profile_version_path(profile_id, ver)
    if not vp.is_file():
        return None
    try:
        return CreatorReferenceProfile.model_validate(
            json.loads(vp.read_text(encoding="utf-8"))
        )
    except Exception:
        return None


def list_profiles(*, limit: int = 50) -> List[Dict[str, Any]]:
    if not PROFILES_DIR.exists():
        return []
    out: List[Dict[str, Any]] = []
    for child in PROFILES_DIR.iterdir():
        if not child.is_dir():
            continue
        mp = child / "meta.json"
        if not mp.is_file():
            continue
        try:
            out.append(json.loads(mp.read_text(encoding="utf-8")))
        except Exception:
            continue
    out.sort(key=lambda m: m.get("updated_at") or "", reverse=True)
    return out[: max(1, int(limit))]


def mark_stale_jobs_interrupted(reason: str = "服务重启，采集任务已中断") -> List[str]:
    if not JOBS_DIR.exists():
        return []
    touched: List[str] = []
    for p in JOBS_DIR.glob("*.json"):
        job = load_job(p.stem)
        if job is None or job.status not in ACTIVE_JOB_STATUSES:
            continue
        job.status = "interrupted"
        job.error = reason
        save_job(job)
        touched.append(job.job_id)
    return touched
