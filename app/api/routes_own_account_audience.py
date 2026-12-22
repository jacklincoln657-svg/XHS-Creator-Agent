"""自有账号受众报告 API。

路由
----
- ``POST /api/own-account/audience-report/run``    跑完整链路（M1→M5），含自动清理
- ``POST /api/own-account/audience-report/analyze`` 只跑 M4/M5（复用已有汇总文件，零采集成本）
- ``GET  /api/own-account/audience-report/{dataset_id}``  取报告

设计要点
--------
- 采集产物写入 ``audience_tmp/{run_id}/``，**无论成功失败都在 finally 里删除**。
- 汇总文件与最终报告**保留**，供换角度分析复用与创作者查阅。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services.own_account_audience_digest import load_digest
from app.services.own_account_audience_report import (
    AudienceAnalysisError,
    analyze_audience,
    load_report,
    render_markdown,
    report_paths,
    save_report,
)
from app.services.own_account_audience_service import (
    analyze_collected,
    build_digest_from_collected,
    cleanup_tmp_dir,
    collect_comments,
    new_run_id,
    stage_comments_from_dataset,
)
from app.services.own_account_store import load_dataset

router = APIRouter(prefix="/api/own-account/audience-report", tags=["OwnAccountAudience"])

#: 他人公开账号的归属声明（external_public 角色必加）
EXTERNAL_IDENTITY_NOTICE = (
    "本报告基于【{label}】公开账号的评论区分析。"
    "该账号为公开可见的他人创作者账号，非本项目运营方自有账号。"
    "评论区样本不代表该账号全部粉丝，仅反映主动留言者的倾向。"
)


class RunRequest(BaseModel):
    """跑完整链路。

    **两种模式**（二选一）：

    - **一步模式**（推荐）：给 ``homepage_url`` + ``account_role``，
      内部自动建 dataset → 采集 → 分析 → 报告，一次调用出结果。
    - **两步模式**：给 ``dataset_id``，复用已有数据集，只跑评论链路。
    """

    # ---- 一步模式
    homepage_url: str = ""
    account_role: str = "external_public"
    max_notes: int = Field(10, ge=1, le=10)
    only_text_notes: bool = True
    fetch_body: bool = False

    # ---- 两步模式
    dataset_id: str = ""

    # ---- 通用参数
    comment_limit: int = Field(80, ge=0, le=80)
    max_works: Optional[int] = Field(10, ge=1, le=10)
    concurrency: int = Field(4, ge=1, le=8)
    max_comments_per_note: int = Field(50, ge=10, le=50)
    max_comments_per_work: int = Field(60, ge=10, le=200)
    skip_collect: bool = False  # 复用已有临时目录/汇总文件，不重新采集


class AnalyzeRequest(BaseModel):
    dataset_id: str
    max_comments_per_work: int = Field(60, ge=10, le=200)


def _account_name(dataset: Any) -> str:
    """账号真实显示名（如「谈亦默」）。

    ``display_label`` 可能是「外部测试语料」这类角色标签，
    真实账号名在 ``works[].author``。
    """
    names = set()
    for w in getattr(dataset, "works", []) or []:
        a = (getattr(w, "author", "") or "").strip()
        if a:
            names.add(a)
    if len(names) == 1:
        return next(iter(names))
    return getattr(dataset, "display_label", "") or ""


def _identity_notice(dataset: Any, label: str) -> str:
    role = getattr(dataset, "account_role", "") or ""
    if role in ("external_public", "demo_account", "simulated"):
        return EXTERNAL_IDENTITY_NOTICE.format(label=label or "该公开账号")
    return ""


def _source_note(dataset: Any) -> str:
    role = getattr(dataset, "account_role", "") or ""
    label = _account_name(dataset)
    if role == "external_public":
        return (
            f"本数据集为【{label}】公开账号的评论区语料"
            f"（account_role={role}），非本项目运营方自有账号。"
        )
    if role == "demo_account":
        return f"本数据集为演示账号【{label}】的公开语料，结论仅用于验证分析流程。"
    if role == "simulated":
        return f"本数据集为内部模拟身份【{label}】的语料，不得当作真实账号运营经验。"
    return f"本数据集为自有账号【{label}】的评论区语料。"


@router.post("/run")
async def run_audience_report(req: RunRequest):
    """跑完整链路：采集 → 单篇分析 → 汇总 → 账号级分析 → 报告 → 清理。

    **一步模式**（给 ``homepage_url``）：内部自动建 dataset 再跑全链路。
    **两步模式**（给 ``dataset_id``）：复用已有数据集。
    """
    # ---- 解析 dataset（一步模式：先建）
    created_dataset_id = ""
    if req.homepage_url:
        ds, created_dataset_id = await _ensure_dataset(req)
    else:
        if not req.dataset_id:
            raise HTTPException(
                status_code=422,
                detail="必须提供 homepage_url（一步模式）或 dataset_id（两步模式）",
            )
        ds = load_dataset(req.dataset_id)
        if ds is None:
            raise HTTPException(status_code=404, detail="Dataset 不存在")

    run_id = new_run_id()
    cleanup_info: Dict[str, Any] = {}
    payload: Optional[Dict[str, Any]] = None

    try:
        # ---- M1 采集
        if not req.skip_collect:
            if created_dataset_id:
                # 一步模式：build_dataset 已采过评论，直接复用（不重复联网）
                outcome = await stage_comments_from_dataset(
                    ds, run_id=run_id, max_works=req.max_works
                )
            else:
                # 两步模式：重新采一次评论（dataset 里的可能已过期）
                outcome = await collect_comments(
                    ds,
                    run_id=run_id,
                    comment_limit=req.comment_limit,
                    max_works=req.max_works,
                )
            if outcome.works_collected == 0:
                raise HTTPException(
                    status_code=502,
                    detail=f"采集未获得任何评论：{'; '.join(outcome.errors[:3])}",
                )
        else:
            outcome = None
        # ---- M2 单篇分析
        analyses = await analyze_collected(
            (await _tmp_dir(run_id)) if not req.skip_collect else _latest_tmp_dir(),
            dataset=ds,
            concurrency=req.concurrency,
            max_comments=req.max_comments_per_note,
        )

        # 全部单篇都失败 → 多半是 LLM 不可用，给明确提示而不是往下走
        if analyses and all(r.status != "present" for r in analyses.values()):
            first_err = next(
                (r.error for r in analyses.values() if r.error), "未知原因"
            )
            raise HTTPException(
                status_code=502,
                detail=f"单篇评论分析全部失败（{len(analyses)} 篇）：{first_err}",
            )

        # ---- M3 汇总
        digest = build_digest_from_collected(
            ds,
            analyses,
            source_note=_source_note(ds),
            max_works=req.max_works,
        )
        if digest.reader_comment_count == 0:
            raise HTTPException(status_code=422, detail="没有可纳入分析的读者评论")

        from app.services.own_account_audience_digest import save_digest

        save_digest(digest)

        # ---- M4 账号级分析
        try:
            report = analyze_audience(
                digest, max_comments_per_work=req.max_comments_per_work
            )
        except AudienceAnalysisError as e:
            raise HTTPException(status_code=502, detail=str(e)) from e
        report.identity_notice = _identity_notice(ds, digest.account_label)

        # ---- M5 报告
        md_path, json_path = save_report(report)

        payload = {
            "dataset_id": req.dataset_id or created_dataset_id,
            "created_dataset_id": created_dataset_id,
            "run_id": run_id,
            "report_md_path": str(md_path),
            "report_json_path": str(json_path),
            "scope": report.analysis_scope,
            "collect": outcome.to_dict() if outcome else None,
            "cleanup": {},
            "report": report.model_dump(mode="json"),
        }
    finally:
        # ★ 无论成功失败都清理采集产物
        # （先清理再组装响应，保证 cleanup 字段有值）
        res = cleanup_tmp_dir(run_id)
        cleanup_info = res.to_dict()

    if payload is not None:
        payload["cleanup"] = cleanup_info
    return payload


@router.post("/analyze")
async def analyze_existing(req: AnalyzeRequest):
    """只跑 M4/M5：复用已有汇总文件，零采集成本。"""
    ds = load_dataset(req.dataset_id)
    if ds is None:
        raise HTTPException(status_code=404, detail="Dataset 不存在")

    digest = load_digest(req.dataset_id)
    if digest is None:
        raise HTTPException(status_code=404, detail="汇总文件不存在，请先跑 /run")

    try:
        report = analyze_audience(digest, max_comments_per_work=req.max_comments_per_work)
    except AudienceAnalysisError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    report.identity_notice = _identity_notice(ds, digest.account_label)
    md_path, json_path = save_report(report)

    return {
        "dataset_id": req.dataset_id,
        "report_md_path": str(md_path),
        "report_json_path": str(json_path),
        "report": report.model_dump(mode="json"),
    }


@router.get("/list")
async def list_audience_reports():
    """列出已有报告（只读）。

    注意：本端点必须声明在 ``/{dataset_id}`` **之前**，
    否则 ``/list`` 会被当成 dataset_id 匹配掉。
    """
    from app.services.own_account_audience_report import REPORT_DIR

    items: list[dict] = []
    if REPORT_DIR.exists():
        for json_path in sorted(REPORT_DIR.glob("*.json")):
            dataset_id = json_path.stem
            try:
                payload = json.loads(json_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 —— 坏文件跳过，不让整个列表挂掉
                continue
            scope = payload.get("analysis_scope") or {}
            items.append(
                {
                    "dataset_id": dataset_id,
                    # 账号名/角色在**顶层**；analysis_scope 里是作品与评论计数
                    "account_label": payload.get("account_label") or "",
                    "account_role": payload.get("account_role") or "",
                    "work_count": scope.get("works_with_comments")
                    or scope.get("works_total"),
                    "reader_comment_count": scope.get("reader_comments"),
                    "generated_at": payload.get("generated_at") or "",
                    "homepage_url": payload.get("homepage_url") or "",
                }
            )
    items.sort(key=lambda x: x.get("generated_at") or "", reverse=True)
    return {"datasets": items}


@router.get("/{dataset_id}")
async def get_audience_report(dataset_id: str):
    """取已有报告。"""
    report = load_report(dataset_id)
    if report is None:
        raise HTTPException(status_code=404, detail="报告不存在")
    md_path, _ = report_paths(dataset_id)
    return {
        "dataset_id": dataset_id,
        "markdown_path": str(md_path),
        "report": report.model_dump(mode="json"),
    }


@router.get("/{dataset_id}/markdown")
async def get_audience_report_markdown(dataset_id: str):
    """取报告的 Markdown 原文（前端直接渲染）。"""
    md_path, _ = report_paths(dataset_id)
    if not md_path.exists():
        raise HTTPException(status_code=404, detail="报告不存在")
    return {"dataset_id": dataset_id, "markdown": md_path.read_text(encoding="utf-8")}


# ---------------------------------------------------------------- 内部工具


async def _ensure_dataset(req: RunRequest):
    """一步模式：用主页 URL 建 Dataset，返回 (dataset, dataset_id)。

    只采作品列表 + 评论，不深读正文、不取后台数据（受众分析不需要正文）。
    ``external_public`` 角色不会触碰 creator-notes（由 dataset_service 层保证）。
    """
    from app.models.own_account import OwnAccountBuildRequest
    from app.services.own_account_dataset_service import build_dataset

    role = req.account_role or "external_public"
    if role not in ("own", "external_public", "demo_account", "simulated"):
        raise HTTPException(status_code=422, detail=f"不支持的 account_role：{role}")

    build_req = OwnAccountBuildRequest(
        homepage_url=req.homepage_url,
        account_role=role,
        max_notes=req.max_notes,
        comment_limit=req.comment_limit,
        fetch_body=req.fetch_body,
        fetch_comments=True,
        fetch_creator_detail=False,  # external_public 本就禁止；own 也不需要
        only_text_notes=req.only_text_notes,
    )

    try:
        ds = await build_dataset(build_req)
    except ValueError as e:
        # 参数/角色不合法（如 external_public + fetch_creator_detail）
        raise HTTPException(status_code=422, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001 —— 采集失败
        raise HTTPException(
            status_code=502, detail=f"采集失败（{type(e).__name__}）：{e}"
        ) from e

    if ds is None:
        raise HTTPException(status_code=502, detail="采集未生成 Dataset")

    return ds, getattr(ds, "dataset_id", "") or ""


async def _tmp_dir(run_id: str):
    from app.services.own_account_audience_service import tmp_dir_for

    return tmp_dir_for(run_id)


def _latest_tmp_dir():
    """取最近的临时目录（skip_collect 模式用）。"""
    from app.services.own_account_audience_service import TMP_ROOT

    if not TMP_ROOT.exists():
        return TMP_ROOT / "__none__"
    dirs = sorted([p for p in TMP_ROOT.iterdir() if p.is_dir()])
    return dirs[-1] if dirs else TMP_ROOT / "__none__"
