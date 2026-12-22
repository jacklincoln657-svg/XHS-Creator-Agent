"""自有账号数据（Dataset）API（不接入 agent pipeline）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, Optional, Set

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from app.models.own_account import (
    AccountPerformanceDataset,
    OwnAccountBuildRequest,
    OwnAccountDatasetListResponse,
)
from app.services import own_account_csv_import as csv_import
from app.services import own_account_demo as demo_svc
from app.services import own_account_xlsx_import as xlsx_import
from app.services import own_account_dataset_service as svc
from app.services.own_account_store import list_datasets, load_dataset, new_id, save_dataset
from app.services.own_account_urls import UrlNotAllowed, parse_homepage_url
from app.services.own_account_opencli import utc_now_iso

router = APIRouter(prefix="/api/own-account", tags=["OwnAccount"])

_background: Dict[str, asyncio.Task] = {}
_active: Set[str] = set()


class BuildAccepted(BaseModel):
    dataset_id: str
    run_id: str
    status: str
    message: str = "已开始构建，请轮询 GET /api/own-account/datasets/{dataset_id}"


def _http_url_error(e: UrlNotAllowed) -> HTTPException:
    return HTTPException(status_code=400, detail=str(e))


async def _run_build(dataset_id: str, req: OwnAccountBuildRequest) -> None:
    _active.add(dataset_id)
    try:
        from app.services.own_account_dataset_service import build_dataset_into

        await build_dataset_into(dataset_id, req, pause_sec=3.0)
    except Exception as e:
        ds = load_dataset(dataset_id)
        if ds is not None:
            ds.status = "failed"
            ds.error = str(e)
            ds.updated_at = utc_now_iso()
            save_dataset(ds)
    finally:
        _active.discard(dataset_id)
        _background.pop(dataset_id, None)


@router.post("/datasets", response_model=BuildAccepted)
async def create_dataset(req: OwnAccountBuildRequest):
    try:
        homepage_canon, user_id = parse_homepage_url(req.homepage_url)
    except UrlNotAllowed as e:
        raise _http_url_error(e) from e

    if _active:
        raise HTTPException(
            status_code=409,
            detail="已有自有账号 Dataset 构建任务在跑，请稍后再试（本阶段限制并发=1）",
        )

    now = utc_now_iso()
    dataset_id = new_id("ds_")
    run_id = new_id("run_")
    role = req.account_role or "own"
    limits = list(svc.KNOWN_LIMITS) + (
        list(svc.EXTERNAL_LIMITS) if role == "external_public" else []
    )
    shell = AccountPerformanceDataset(
        dataset_id=dataset_id,
        run_id=run_id,
        account_user_id=user_id,
        account_role=role,
        display_label="外部测试语料" if role == "external_public" else "自有账号语料",
        homepage_url=homepage_canon,
        homepage_url_input=req.homepage_url.strip(),
        status="running",
        created_at=now,
        updated_at=now,
        max_notes=int(req.max_notes),
        comment_limit=int(req.comment_limit),
        known_limits=limits,
    )
    save_dataset(shell)
    task = asyncio.create_task(_run_build(dataset_id, req))
    _background[dataset_id] = task
    return BuildAccepted(dataset_id=dataset_id, run_id=run_id, status="running")


@router.get("/datasets", response_model=OwnAccountDatasetListResponse)
async def get_datasets(limit: int = 40):
    return OwnAccountDatasetListResponse(datasets=list_datasets(limit=limit))


@router.get("/datasets/{dataset_id}", response_model=AccountPerformanceDataset)
async def get_dataset(dataset_id: str):
    ds = load_dataset(dataset_id)
    if ds is None:
        raise HTTPException(status_code=404, detail="数据集不存在")
    return ds


class DatasetSummary(BaseModel):
    dataset_id: str
    status: str
    account_user_id: str
    whoami: Optional[str] = None
    match_summary: Dict[str, Any] = Field(default_factory=dict)
    works: list = Field(default_factory=list)
    source_results: list = Field(default_factory=list)
    known_limits: list = Field(default_factory=list)
    error: Optional[str] = None


@router.get("/datasets/{dataset_id}/summary", response_model=DatasetSummary)
async def get_dataset_summary(dataset_id: str):
    ds = load_dataset(dataset_id)
    if ds is None:
        raise HTTPException(status_code=404, detail="数据集不存在")
    work_rows = []
    for w in ds.works:
        work_rows.append(
            {
                "note_id": w.note_id,
                "title": w.title,
                "match_status": w.match_status,
                "match_method": w.match_method,
                "body_status": w.body_status,
                "body_error": w.body_error,
                "comments_status": w.comments_status,
                "comments_count_fetched": w.comments_count_fetched,
                "comments_error": w.comments_error,
                "metrics": [
                    {
                        "name": m.name,
                        "value": m.value,
                        "presence": m.presence,
                        "source": m.source,
                    }
                    for m in w.metrics
                ],
                "limitations": w.limitations,
                "public_url": w.public_url,
            }
        )
    return DatasetSummary(
        dataset_id=ds.dataset_id,
        status=ds.status,
        account_user_id=ds.account_user_id,
        whoami=ds.whoami,
        match_summary=ds.match_summary,
        works=work_rows,
        source_results=[s.model_dump(mode="json") for s in ds.source_results],
        known_limits=ds.known_limits,
        error=ds.error,
    )


# ----- CSV 表现指标导入（汇合进 own Dataset） -----


class ImportConfirmBody(BaseModel):
    preview_id: str
    mapping_overrides: Optional[Dict[str, Optional[str]]] = None


@router.get("/imports/synthetic-fixture")
async def get_synthetic_fixture_info():
    """返回模拟 CSV 路径说明（不伪装官方格式）。"""
    p = csv_import.synthetic_fixture_path()
    return {
        "path": str(p).replace("\\", "/"),
        "exists": p.is_file(),
        "declared_origin": "synthetic",
        "note": "仅用于验证导入链路；不得当作真实经营证据。",
    }


@router.post("/imports/preview", response_model=csv_import.ImportPreviewResult)
async def preview_metrics_csv(
    dataset_id: str = Form(...),
    declared_origin: str = Form("synthetic"),
    mapping_overrides_json: Optional[str] = Form(None),
    file: UploadFile = File(...),
):
    # ⚠️ 白名单与 app/models/own_account.py 的 DatasetImportMeta.declared_origin Literal 对齐。
    #    三个值各有独立语义，不可合并：
    #      - synthetic                 模拟数据；不得当作真实经营证据
    #      - creator_export_unverified  用户声明是真实导出，但**格式兼容性尚未对真实文件验证**
    #      - creator_export             真实导出且格式已验证
    if declared_origin not in ("synthetic", "creator_export_unverified", "creator_export"):
        raise HTTPException(
            400,
            detail="declared_origin 仅支持 synthetic | creator_export_unverified | creator_export",
        )
    overrides = None
    if mapping_overrides_json:
        try:
            overrides = json.loads(mapping_overrides_json)
        except json.JSONDecodeError as e:
            raise HTTPException(400, detail=f"mapping_overrides_json 无效: {e}") from e
    raw = await file.read()
    if not raw:
        raise HTTPException(400, detail="空文件")
    try:
        return csv_import.create_preview(
            dataset_id=dataset_id.strip(),
            file_name=file.filename or "upload.csv",
            raw_bytes=raw,
            mapping_overrides=overrides,
            declared_origin=declared_origin,
        )
    except FileNotFoundError as e:
        raise HTTPException(404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(400, detail=str(e)) from e


@router.post("/imports/confirm", response_model=csv_import.ImportConfirmResult)
async def confirm_metrics_csv(body: ImportConfirmBody):
    try:
        return csv_import.confirm_import(
            preview_id=body.preview_id.strip(),
            mapping_overrides=body.mapping_overrides,
        )
    except FileNotFoundError as e:
        raise HTTPException(404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(400, detail=str(e)) from e


@router.get("/datasets/{dataset_id}/capabilities")
async def dataset_capabilities(dataset_id: str):
    ds = load_dataset(dataset_id)
    if ds is None:
        raise HTTPException(404, detail="数据集不存在")
    csv_import.refresh_dataset_capability(ds)
    return {
        "dataset_id": ds.dataset_id,
        "account_role": ds.account_role,
        "performance_comparison_available": ds.performance_comparison_available,
        "analysis_capability_notes": ds.analysis_capability_notes,
        "import_meta": ds.import_meta.model_dump(mode="json") if ds.import_meta else None,
        "orphan_count": len(ds.metric_import_orphans or []),
        "work_count": len(ds.works or []),
    }


# ----- 真实 XLSX（创作者后台导出）导入 -----


@router.get("/imports/xlsx/detect")
async def detect_xlsx(file_name: str, path: str):
    """只读检测 XLSX 工作簿结构（不修改原文件）。"""
    p = Path(path)
    if not p.is_file():
        raise HTTPException(404, detail=f"文件不存在: {path}")
    try:
        return xlsx_import.detect_workbook(p)
    except Exception as e:
        raise HTTPException(400, detail=f"XLSX 解析失败: {e}") from e


@router.post("/imports/xlsx/preview", response_model=xlsx_import.XlsxPreviewResult)
async def preview_xlsx(
    dataset_id: str = Form(...),
    declared_origin: str = Form("synthetic"),
    path: str = Form(...),
):
    # ⚠️ 白名单与 CSV 路由、app/models/own_account.py 的 Literal 三方对齐。
    #    非法值必须 4xx —— 否则下游 own_account_xlsx_import.py:423 会把
    #    任何非 "synthetic" 的值静默当成 creator_backend（真实后台）。
    if declared_origin not in ("synthetic", "creator_export_unverified", "creator_export"):
        raise HTTPException(
            400,
            detail="declared_origin 仅支持 synthetic | creator_export_unverified | creator_export",
        )
    p = Path(path)
    if not p.is_file():
        raise HTTPException(404, detail=f"文件不存在: {path}")
    try:
        return xlsx_import.create_xlsx_preview(
            dataset_id=dataset_id.strip(),
            file_name=p.name,
            file_path=p,
            declared_origin=declared_origin,
        )
    except FileNotFoundError as e:
        raise HTTPException(404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(400, detail=str(e)) from e


@router.post("/imports/xlsx/confirm", response_model=csv_import.ImportConfirmResult)
async def confirm_xlsx(body: ImportConfirmBody):
    try:
        return xlsx_import.confirm_xlsx_import(preview_id=body.preview_id.strip())
    except FileNotFoundError as e:
        raise HTTPException(404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(400, detail=str(e)) from e


class OrphanBindBody(BaseModel):
    dataset_id: str
    assignments: list = Field(default_factory=list)


@router.post("/imports/bind-orphans", response_model=csv_import.OrphanBindResult)
async def bind_orphans(body: OrphanBindBody):
    """人工确认歧义/未匹配行归属到指定作品。"""
    try:
        return csv_import.bind_orphans(
            dataset_id=body.dataset_id.strip(),
            assignments=body.assignments or [],
        )
    except FileNotFoundError as e:
        raise HTTPException(404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(400, detail=str(e)) from e


# ----- 演示账号（公开语料 + 模拟后台指标）-----


@router.get("/demo/datasets")
async def list_demo():
    return {
        "demo_datasets": demo_svc.list_demo_datasets(),
        "public_sources": demo_svc.find_public_source_datasets(),
        "note": demo_svc.DEMO_ORIGIN_NOTE,
    }


class DemoBuildBody(BaseModel):
    source_dataset_id: str
    max_works: int = Field(10, ge=1, le=10)


@router.post("/demo/datasets", response_model=AccountPerformanceDataset)
async def build_demo_dataset(body: DemoBuildBody):
    try:
        return demo_svc.build_demo_dataset(
            source_dataset_id=body.source_dataset_id.strip(),
            max_works=body.max_works,
        )
    except FileNotFoundError as e:
        raise HTTPException(404, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(400, detail=str(e)) from e
