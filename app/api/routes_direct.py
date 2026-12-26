"""
Direct（开始创作）任务 API。

与 /research-sessions、/local-crawl 并存；不修改选题对齐状态机。
采集仍走 submit_crawl_run_from_preview（preview 必须已绑定到本 task）。
"""

from __future__ import annotations

import traceback
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException

from app.models.schemas import (
    DirectAdjustAnglesRequest,
    DirectAngleCandidateModel,
    DirectAngleSnapshotModel,
    DirectConfirmAngleRequest,
    DirectCriticResponse,
    DirectCriticReviseRequest,
    DirectInsightsResponse,
    DirectResearchResultResponse,
    DirectResearchSnapshotModel,
    DirectResearchStatusResponse,
    DirectResultSnapshot,
    DirectTaskClarifyRequest,
    DirectTaskConfirmPlanRequest,
    DirectTaskCreateRequest,
    DirectTaskRecord,
    DirectNoteBrief,
    DirectExperienceActionsRequest,
    DirectWriteRequest,
    DirectWriteResponse,
    ResearchBrief,
)
from app.services.direct.critic_service import (
    DirectCriticError,
    adopt_direct_critic_draft,
    get_direct_critic_result,
    keep_direct_critic_draft,
    run_direct_critic_on_task,
)
from app.services.direct.insights_service import (
    DirectTaskInsightsError,
    adjust_direct_angles,
    confirm_direct_angle,
    get_direct_insights,
    prepare_direct_insights,
)
from app.services.direct.task_service import (
    DirectTaskError,
    analyze_direct_task,
    confirm_plan_and_start_crawl,
    create_and_analyze,
    create_direct_task,
    get_direct_research_result,
    get_direct_research_status,
    get_direct_task,
)
from app.services.direct.writer_service import (
    DirectWriterError,
    apply_experience_actions,
    get_direct_writer_result,
    run_direct_writer,
)

router = APIRouter(prefix="/direct", tags=["Direct Create"])


def _parse_research_snapshot(raw: Any) -> Optional[DirectResearchSnapshotModel]:
    if isinstance(raw, dict) and raw:
        try:
            return DirectResearchSnapshotModel.model_validate(raw)
        except Exception:
            return None
    return None


def _parse_angle_candidates(raw: Any) -> List[DirectAngleCandidateModel]:
    out: List[DirectAngleCandidateModel] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            out.append(DirectAngleCandidateModel.model_validate(item))
        except Exception:
            continue
    return out


def _parse_angle_snapshot(raw: Any) -> Optional[DirectAngleSnapshotModel]:
    if isinstance(raw, dict) and raw:
        try:
            return DirectAngleSnapshotModel.model_validate(raw)
        except Exception:
            return None
    return None


def _to_record(data: Dict[str, Any]) -> DirectTaskRecord:
    brief = data.get("research_brief")
    parsed = None
    if isinstance(brief, dict) and brief:
        try:
            parsed = ResearchBrief.model_validate(brief)
        except Exception:
            parsed = None
    snap = data.get("result_snapshot")
    snap_parsed = None
    if isinstance(snap, dict) and snap:
        try:
            snap_parsed = DirectResultSnapshot.model_validate(snap)
        except Exception:
            snap_parsed = None
    return DirectTaskRecord(
        task_id=data["task_id"],
        stage=data["stage"],
        subject=data.get("subject") or "",
        user_goal=data.get("user_goal") or "",
        content_angle=data.get("content_angle") or "",
        writing_constraints=data.get("writing_constraints") or "",
        creator_experience=data.get("creator_experience") or "",
        allow_fictional_experience=bool(
            True
            if data.get("allow_fictional_experience") is None
            else data.get("allow_fictional_experience")
        ),
        account_id=data.get("account_id"),
        # --- CreatorMemory（Stage 4 / P2）---
        use_creator_memory=bool(data.get("use_creator_memory")),
        current_direction_ids=list(data.get("current_direction_ids") or []),
        creator_reference_profile_id=data.get("creator_reference_profile_id"),
        creator_reference_version=data.get("creator_reference_version"),
        # 采集预算档位（用户在「开始创作」页选）
        crawl_depth=data.get("crawl_depth") or "standard",
        preview_id=data.get("preview_id"),
        scope_fingerprint=data.get("scope_fingerprint"),
        run_id=data.get("run_id"),
        research_brief=parsed,
        composed_query=data.get("composed_query") or "",
        effective_keywords=list(data.get("effective_keywords") or []),
        clarifying_question=data.get("clarifying_question") or "",
        assistant_reply=data.get("assistant_reply") or "",
        agent_clarify_count=int(data.get("agent_clarify_count") or 0),
        result_snapshot=snap_parsed,
        research_snapshot=_parse_research_snapshot(data.get("research_snapshot")),
        angle_candidates=_parse_angle_candidates(data.get("angle_candidates")),
        angle_snapshot=_parse_angle_snapshot(data.get("angle_snapshot")),
        angle_confirmed_at=data.get("angle_confirmed_at"),
        writer_status=data.get("writer_status"),
        writer_error=data.get("writer_error"),
        writer_completed_at=data.get("writer_completed_at"),
        has_writer_result=bool(data.get("has_writer_result") or data.get("writer_result")),
        experience_confirmation=(
            data.get("experience_confirmation")
            if isinstance(data.get("experience_confirmation"), dict)
            else None
        ),
        delivery_diag_status=(
            data.get("delivery_diag_status")
            if data.get("delivery_diag_status")
            in (
                "ok",
                "gaps",
                "conflict_unresolved",
                "not_applicable",
                "unavailable",
            )
            else None
        ),
        critic_status=str(data.get("critic_status") or "none"),
        critic_decision=data.get("critic_decision"),
        has_critic_result=bool(data.get("has_critic_result") or data.get("critic_result")),
        critic_updated_at=data.get("critic_updated_at"),
        error=data.get("error"),
        created_at=data.get("created_at"),
        updated_at=data.get("updated_at"),
    )


def _to_insights_response(data: Dict[str, Any]) -> DirectInsightsResponse:
    return DirectInsightsResponse(
        task=_to_record(data["task"]),
        research_snapshot=_parse_research_snapshot(data.get("research_snapshot")),
        angle_candidates=_parse_angle_candidates(data.get("angle_candidates")),
        angle_snapshot=_parse_angle_snapshot(data.get("angle_snapshot")),
        angle_confirmed_at=data.get("angle_confirmed_at"),
    )


def _http_from_direct_error(e: DirectTaskError) -> HTTPException:
    detail: Dict[str, Any] = {
        "error": e.code,
        "message": e.message,
    }
    if e.task:
        detail["task"] = e.task
    status = 404 if e.code == "task_not_found" else 400
    return HTTPException(status_code=status, detail=detail)


def _http_from_insights_error(e: DirectTaskInsightsError) -> HTTPException:
    detail: Dict[str, Any] = {
        "error": e.code,
        "message": e.message,
    }
    if e.task:
        detail["task"] = e.task
    status = 404 if e.code == "task_not_found" else 400
    return HTTPException(status_code=status, detail=detail)


def _http_from_writer_error(e: DirectWriterError) -> HTTPException:
    detail: Dict[str, Any] = {
        "error": e.code,
        "message": e.message,
    }
    if e.task:
        detail["task"] = e.task
    status = 404 if e.code == "task_not_found" else 400
    if e.code == "writer_failed":
        status = 500
    return HTTPException(status_code=status, detail=detail)


def _http_from_critic_error(e: DirectCriticError) -> HTTPException:
    detail: Dict[str, Any] = {
        "error": e.code,
        "message": e.message,
    }
    if e.task:
        detail["task"] = e.task
    status = 404 if e.code == "task_not_found" else 400
    if e.code == "save_failed":
        status = 500
    return HTTPException(status_code=status, detail=detail)


def _critic_response(data: Dict[str, Any], *, reused: bool = False) -> DirectCriticResponse:
    task = data.get("task") or {}
    if not isinstance(task, dict) or not task.get("task_id"):
        # get_* 已含 task；run_* persist 也含
        raise HTTPException(status_code=500, detail="critic response missing task")
    return DirectCriticResponse(
        task=_to_record(task),
        critic_status=str(data.get("critic_status") or task.get("critic_status") or "none"),
        critic_decision=data.get("critic_decision"),
        critic_result=data.get("critic_result"),
        critic_updated_at=data.get("critic_updated_at") or task.get("critic_updated_at"),
        writer_result=data.get("writer_result"),
        writer_result_pre_critic=data.get("writer_result_pre_critic"),
        experience_confirmation=data.get("experience_confirmation"),
        reused_existing=reused,
        mark=data.get("mark"),
    )


@router.post(
    "/tasks",
    response_model=DirectTaskRecord,
    summary="创建 Direct 任务（默认立即意图分析；不读全局 crawl 缓存）",
)
async def create_direct_task_endpoint(request: DirectTaskCreateRequest) -> DirectTaskRecord:
    try:
        if request.analyze_now:
            data = create_and_analyze(
                subject=request.subject,
                user_goal=request.user_goal,
                content_angle=request.content_angle,
                writing_constraints=request.writing_constraints,
                account_id=request.account_id,
                allow_fictional_experience=bool(
                    request.allow_fictional_experience
                ),
                use_creator_memory=bool(request.use_creator_memory),
                current_direction_ids=list(request.current_direction_ids or []),
                creator_reference_profile_id=request.creator_reference_profile_id,
                creator_reference_version=request.creator_reference_version,
                crawl_depth=request.crawl_depth,
            )
        else:
            data = create_direct_task(
                subject=request.subject,
                user_goal=request.user_goal,
                content_angle=request.content_angle,
                writing_constraints=request.writing_constraints,
                account_id=request.account_id,
                allow_fictional_experience=bool(
                    request.allow_fictional_experience
                ),
                use_creator_memory=bool(request.use_creator_memory),
                current_direction_ids=list(request.current_direction_ids or []),
                creator_reference_profile_id=request.creator_reference_profile_id,
                creator_reference_version=request.creator_reference_version,
                crawl_depth=request.crawl_depth,
            )
        return _to_record(data)
    except DirectTaskError as e:
        raise _http_from_direct_error(e) from e
    except Exception as e:
        print("\n===== DIRECT CREATE TASK ERROR =====")
        traceback.print_exc()
        print("====================================\n")
        raise HTTPException(status_code=500, detail=str(e) or "create direct task failed") from e


@router.get(
    "/tasks/{task_id}",
    response_model=DirectTaskRecord,
    summary="读取 Direct 任务状态",
)
async def get_direct_task_endpoint(task_id: str) -> DirectTaskRecord:
    try:
        return _to_record(get_direct_task(task_id))
    except DirectTaskError as e:
        raise _http_from_direct_error(e) from e


@router.post(
    "/tasks/{task_id}/analyze",
    response_model=DirectTaskRecord,
    summary="（重新）意图分析并生成研究预览",
)
async def analyze_direct_task_endpoint(task_id: str) -> DirectTaskRecord:
    try:
        return _to_record(analyze_direct_task(task_id))
    except DirectTaskError as e:
        raise _http_from_direct_error(e) from e
    except Exception as e:
        print("\n===== DIRECT ANALYZE ERROR =====")
        traceback.print_exc()
        print("================================\n")
        raise HTTPException(status_code=500, detail=str(e) or "analyze failed") from e


@router.post(
    "/tasks/{task_id}/clarify",
    response_model=DirectTaskRecord,
    summary="用户补充澄清后重新分析",
)
async def clarify_direct_task_endpoint(
    task_id: str, request: DirectTaskClarifyRequest
) -> DirectTaskRecord:
    try:
        return _to_record(
            analyze_direct_task(task_id, clarification=request.clarification)
        )
    except DirectTaskError as e:
        raise _http_from_direct_error(e) from e
    except Exception as e:
        print("\n===== DIRECT CLARIFY ERROR =====")
        traceback.print_exc()
        print("================================\n")
        raise HTTPException(status_code=500, detail=str(e) or "clarify failed") from e


@router.post(
    "/tasks/{task_id}/confirm-plan",
    response_model=DirectTaskRecord,
    summary="确认研究计划并启动本次采集（Batch1 入口；不 theme_only）",
)
async def confirm_direct_plan_endpoint(
    task_id: str, request: DirectTaskConfirmPlanRequest
) -> DirectTaskRecord:
    try:
        data = confirm_plan_and_start_crawl(
            task_id,
            preview_id=request.preview_id,
        )
        return _to_record(data)
    except DirectTaskError as e:
        raise _http_from_direct_error(e) from e
    except Exception as e:
        print("\n===== DIRECT CONFIRM PLAN ERROR =====")
        traceback.print_exc()
        print("=====================================\n")
        raise HTTPException(status_code=500, detail=str(e) or "confirm plan failed") from e


@router.get(
    "/tasks/{task_id}/research-status",
    response_model=DirectResearchStatusResponse,
    summary="同步并查询当前 Direct 任务绑定的采集进度（不可指定任意 run_id）",
)
async def direct_research_status_endpoint(task_id: str) -> DirectResearchStatusResponse:
    try:
        data = get_direct_research_status(task_id)
        return DirectResearchStatusResponse(
            task=_to_record(data["task"]),
            run_id=data.get("run_id"),
            run_status=data.get("run_status"),
            run_stage=data.get("run_stage"),
            run_error=data.get("run_error"),
            progress=data.get("progress"),
        )
    except DirectTaskError as e:
        raise _http_from_direct_error(e) from e


@router.get(
    "/tasks/{task_id}/research-result",
    response_model=DirectResearchResultResponse,
    summary="读取当前任务自己的研究结果摘要（Batch2A；完整 items 不交前端写稿）",
)
async def direct_research_result_endpoint(task_id: str) -> DirectResearchResultResponse:
    try:
        data = get_direct_research_result(task_id)
        notes = [
            DirectNoteBrief.model_validate(n) for n in (data.get("notes_brief") or [])
        ]
        snap = data.get("result_snapshot")
        snap_parsed = (
            DirectResultSnapshot.model_validate(snap)
            if isinstance(snap, dict)
            else None
        )
        return DirectResearchResultResponse(
            task=_to_record(data["task"]),
            run_id=data["run_id"],
            count=int(data.get("count") or 0),
            result_snapshot=snap_parsed,
            notes_brief=notes,
            items_for_client=False,
        )
    except DirectTaskError as e:
        raise _http_from_direct_error(e) from e
    except Exception as e:
        print("\n===== DIRECT RESEARCH RESULT ERROR =====")
        traceback.print_exc()
        print("========================================\n")
        raise HTTPException(status_code=500, detail=str(e) or "research result failed") from e


@router.get(
    "/tasks/{task_id}/insights",
    response_model=DirectInsightsResponse,
    summary="查询已保存的研究发现与选题状态（Batch2B）",
)
async def get_direct_insights_endpoint(task_id: str) -> DirectInsightsResponse:
    try:
        return _to_insights_response(get_direct_insights(task_id))
    except DirectTaskInsightsError as e:
        raise _http_from_insights_error(e) from e


@router.post(
    "/tasks/{task_id}/prepare-insights",
    response_model=DirectInsightsResponse,
    summary="整理研究发现并推荐最多三个创作选题（Batch2B）",
)
async def prepare_direct_insights_endpoint(task_id: str) -> DirectInsightsResponse:
    try:
        return _to_insights_response(prepare_direct_insights(task_id))
    except DirectTaskInsightsError as e:
        raise _http_from_insights_error(e) from e
    except Exception as e:
        print("\n===== DIRECT PREPARE INSIGHTS ERROR =====")
        traceback.print_exc()
        print("=========================================\n")
        raise HTTPException(status_code=500, detail=str(e) or "prepare insights failed") from e


@router.post(
    "/tasks/{task_id}/adjust-angles",
    response_model=DirectInsightsResponse,
    summary="按用户自然语言反馈调整选题（Batch2B；确认态失效）",
)
async def adjust_direct_angles_endpoint(
    task_id: str, request: DirectAdjustAnglesRequest
) -> DirectInsightsResponse:
    try:
        return _to_insights_response(
            adjust_direct_angles(task_id, feedback=request.feedback)
        )
    except DirectTaskInsightsError as e:
        raise _http_from_insights_error(e) from e
    except Exception as e:
        print("\n===== DIRECT ADJUST ANGLES ERROR =====")
        traceback.print_exc()
        print("======================================\n")
        raise HTTPException(status_code=500, detail=str(e) or "adjust angles failed") from e


@router.post(
    "/tasks/{task_id}/confirm-angle",
    response_model=DirectInsightsResponse,
    summary="确认最终创作选题（验证 angle 归属）",
)
async def confirm_direct_angle_endpoint(
    task_id: str, request: DirectConfirmAngleRequest
) -> DirectInsightsResponse:
    try:
        return _to_insights_response(
            confirm_direct_angle(
                task_id,
                angle_id=request.angle_id,
                custom_title=request.custom_title,
                custom_angle=request.custom_angle,
                user_note=request.user_note,
            )
        )
    except DirectTaskInsightsError as e:
        raise _http_from_insights_error(e) from e
    except Exception as e:
        print("\n===== DIRECT CONFIRM ANGLE ERROR =====")
        traceback.print_exc()
        print("======================================\n")
        raise HTTPException(status_code=500, detail=str(e) or "confirm angle failed") from e


@router.post(
    "/tasks/{task_id}/write",
    response_model=DirectWriteResponse,
    summary="angle_confirmed 后调用现有 Writer（阶段 B；不接 Critic）",
)
async def direct_write_endpoint(
    task_id: str, request: DirectWriteRequest
) -> DirectWriteResponse:
    try:
        data = await run_direct_writer(
            task_id,
            audience=request.audience,
            tone=request.tone,
            topic_count=request.topic_count,
            content_count_per_topic=request.content_count_per_topic,
            force=request.force,
            enable_external_research=request.enable_external_research,
            creator_experience=request.creator_experience,
        )
        return DirectWriteResponse(
            task=_to_record(data["task"]),
            writer_result=data.get("writer_result"),
            writer_status=data.get("writer_status"),
            writer_error=data.get("writer_error"),
            writer_input_trace=data.get("writer_input_trace"),
            writer_completed_at=(data.get("task") or {}).get("writer_completed_at"),
            experience_confirmation=data.get("experience_confirmation"),
            delivery_diag_status=data.get("delivery_diag_status")
            or (data.get("task") or {}).get("delivery_diag_status"),
            reused_existing=bool(data.get("reused_existing")),
        )
    except DirectWriterError as e:
        raise _http_from_writer_error(e) from e
    except Exception as e:
        print("\n===== DIRECT WRITE ERROR =====")
        traceback.print_exc()
        print("==============================\n")
        raise HTTPException(status_code=500, detail=str(e) or "direct write failed") from e


@router.get(
    "/tasks/{task_id}/write-result",
    response_model=DirectWriteResponse,
    summary="读取当前 Direct 任务已保存的写稿结果（刷新恢复）",
)
async def direct_write_result_endpoint(task_id: str) -> DirectWriteResponse:
    try:
        data = get_direct_writer_result(task_id)
        return DirectWriteResponse(
            task=_to_record(data["task"]),
            writer_result=data.get("writer_result"),
            writer_status=data.get("writer_status"),
            writer_error=data.get("writer_error"),
            writer_input_trace=data.get("writer_input_trace"),
            writer_completed_at=data.get("writer_completed_at"),
            experience_confirmation=data.get("experience_confirmation"),
            delivery_diag_status=data.get("delivery_diag_status")
            or (data.get("task") or {}).get("delivery_diag_status"),
            reused_existing=True,
        )
    except DirectWriterError as e:
        raise _http_from_writer_error(e) from e


@router.post(
    "/tasks/{task_id}/experience-actions",
    response_model=DirectWriteResponse,
    summary="处理待确认经历句（confirm/edit/delete），写回稿件并重检提示",
)
async def direct_experience_actions_endpoint(
    task_id: str, request: DirectExperienceActionsRequest
) -> DirectWriteResponse:
    try:
        actions = [a.model_dump(mode="json") for a in (request.actions or [])]
        data = apply_experience_actions(task_id, actions)
        return DirectWriteResponse(
            task=_to_record(data["task"]),
            writer_result=data.get("writer_result"),
            writer_status=data.get("writer_status"),
            writer_error=data.get("writer_error"),
            writer_input_trace=data.get("writer_input_trace"),
            writer_completed_at=data.get("writer_completed_at"),
            experience_confirmation=data.get("experience_confirmation"),
            delivery_diag_status=data.get("delivery_diag_status")
            or (data.get("task") or {}).get("delivery_diag_status"),
            applied_actions=data.get("applied_actions"),
            reused_existing=False,
        )
    except DirectWriterError as e:
        raise _http_from_writer_error(e) from e
    except Exception as e:
        print("\n===== DIRECT EXPERIENCE ACTIONS ERROR =====")
        traceback.print_exc()
        print("==========================================\n")
        raise HTTPException(
            status_code=500, detail=str(e) or "experience actions failed"
        ) from e


@router.post(
    "/tasks/{task_id}/critic-revise",
    response_model=DirectCriticResponse,
    summary="对当前 Direct 稿件发起 Critic 审稿（复用现有 critic_and_revise；不自动采用）",
)
async def direct_critic_revise_endpoint(
    task_id: str, request: DirectCriticReviseRequest
) -> DirectCriticResponse:
    try:
        if not request.force:
            existing = get_direct_critic_result(task_id)
            if isinstance(existing.get("critic_result"), dict) and existing.get(
                "critic_status"
            ) in ("ready", "blocked", "kept", "adopted", "strategy_review"):
                return _critic_response(existing, reused=True)
        data = run_direct_critic_on_task(
            task_id,
            # 受众缺省交由服务层从 Writer 运行入参取；此处不伪造受众。
            audience=request.audience or "",
            tone=request.tone or "真实分享",
            persist=True,
        )
        # 统一从 store 再读，保证 writer / pre_critic / status 完整
        stored = get_direct_critic_result(task_id)
        stored["mark"] = data.get("mark")
        return _critic_response(stored, reused=False)
    except DirectCriticError as e:
        raise _http_from_critic_error(e) from e
    except Exception as e:
        print("\n===== DIRECT CRITIC REVISE ERROR =====")
        traceback.print_exc()
        print("=====================================\n")
        raise HTTPException(status_code=500, detail=str(e) or "critic revise failed") from e


@router.get(
    "/tasks/{task_id}/critic-result",
    response_model=DirectCriticResponse,
    summary="读取当前 Direct 任务已保存的 Critic 结果（刷新恢复）",
)
async def direct_critic_result_endpoint(task_id: str) -> DirectCriticResponse:
    try:
        data = get_direct_critic_result(task_id)
        return _critic_response(data, reused=True)
    except DirectCriticError as e:
        raise _http_from_critic_error(e) from e


@router.post(
    "/tasks/{task_id}/critic-keep",
    response_model=DirectCriticResponse,
    summary="保留原稿 A（不覆盖 writer_result）",
)
async def direct_critic_keep_endpoint(task_id: str) -> DirectCriticResponse:
    try:
        data = keep_direct_critic_draft(task_id)
        return _critic_response(data, reused=False)
    except DirectCriticError as e:
        raise _http_from_critic_error(e) from e


@router.post(
    "/tasks/{task_id}/critic-adopt",
    response_model=DirectCriticResponse,
    summary="采用修订稿 B（写回稿件并重跑 B.1；保留 pre_critic 原稿）",
)
async def direct_critic_adopt_endpoint(task_id: str) -> DirectCriticResponse:
    try:
        data = adopt_direct_critic_draft(task_id)
        return _critic_response(data, reused=False)
    except DirectCriticError as e:
        raise _http_from_critic_error(e) from e
