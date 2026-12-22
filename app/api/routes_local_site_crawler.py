import traceback
from typing import Union

from fastapi import APIRouter, HTTPException

from app.models.schemas import (
    CrawlPreviewResponse,
    CrawlRunCreateRequest,
    CrawlRunCreateResponse,
    CrawlRunProgress,
    CrawlRunStatusResponse,
    IntentAnalyzeRequest,
    IntentAnalyzeResponse,
    ResearchBrief,
    SearchCrawlRequest,
    SearchCrawlResponse,
)
from app.services.intent_analyzer import (
    IntentAnalysisError,
    RetrievalGateError,
    analyze_intent,
    brief_allows_retrieval,
    compose_intent_query,
)
from app.services.research.preview_store import PreviewError, scope_fingerprint
from app.services.research.research_path_guard import strip_creation_context
from app.services.research.run_executor import (
    ClarificationRequired,
    create_research_preview,
    submit_crawl_run,
    submit_crawl_run_from_preview,
)
from app.services.research.run_store import load_result, load_run

router = APIRouter(prefix="/local-crawl", tags=["Local Crawl"])


def _gated_http_detail(e: Union[RetrievalGateError, ClarificationRequired]) -> dict:
    brief = getattr(e, "brief", None)
    detail = {
        "error": "retrieval_gated",
        "message": str(e),
    }
    if brief is not None:
        dumped = brief.model_dump() if hasattr(brief, "model_dump") else brief
        detail["brief"] = dumped
        detail["status"] = dumped.get("status") if isinstance(dumped, dict) else getattr(brief, "status", None)
        detail["clarifying_question"] = (
            dumped.get("clarifying_question")
            if isinstance(dumped, dict)
            else getattr(brief, "clarifying_question", None)
        )
        detail["assistant_reply"] = (
            dumped.get("assistant_reply")
            if isinstance(dumped, dict)
            else getattr(brief, "assistant_reply", None)
        )
    return detail


def _preview_http_detail(e: PreviewError) -> dict:
    return {"error": e.code, "message": e.message}


def _record_to_create_response(record: dict) -> CrawlRunCreateResponse:
    brief = None
    raw_brief = record.get("research_brief")
    if isinstance(raw_brief, dict):
        try:
            brief = ResearchBrief.model_validate(raw_brief)
        except Exception:
            brief = None
    return CrawlRunCreateResponse(
        run_id=record["run_id"],
        status=record["status"],
        stage=record.get("stage") or "queued",
        research_brief=brief,
        effective_keywords=list(record.get("effective_keywords") or []),
    )


@router.post(
    "/analyze-intent",
    response_model=IntentAnalyzeResponse,
    summary="仅意图分析（不检索）；澄清后可再调本接口或 /previews",
)
async def analyze_intent_endpoint(request: IntentAnalyzeRequest) -> IntentAnalyzeResponse:
    try:
        composed = compose_intent_query(request.user_query, request.clarification)
        brief = analyze_intent(
            composed,
            account_id=request.account_id,
            conversation_context=request.conversation_context,
        )
        return IntentAnalyzeResponse(
            brief=brief,
            composed_query=composed,
            allows_retrieval=brief_allows_retrieval(brief),
        )
    except IntentAnalysisError as e:
        raise HTTPException(
            status_code=400,
            detail={"error": "intent_failed", "message": str(e)},
        ) from e
    except Exception as e:
        print("\n===== INTENT ANALYZE ERROR =====")
        traceback.print_exc()
        print("================================\n")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/previews",
    response_model=CrawlPreviewResponse,
    summary="分析意图并生成可确认的研究方向预览（不启动检索）",
)
async def create_preview(request: SearchCrawlRequest) -> CrawlPreviewResponse:
    # ⚠️ 模块 C：洞察路径 ⇒ 服务端强制剥离创作参考档案（决策 6）。
    #    创作路径 ⇒ 本函数**不做任何改动**（指纹与行为完全不变）。
    strip_creation_context(request)
    try:
        record = create_research_preview(request)
    except ClarificationRequired as e:
        raise HTTPException(status_code=400, detail=_gated_http_detail(e)) from e
    except RetrievalGateError as e:
        raise HTTPException(status_code=400, detail=_gated_http_detail(e)) from e
    except IntentAnalysisError as e:
        raise HTTPException(
            status_code=400,
            detail={"error": "intent_failed", "message": str(e)},
        ) from e
    except Exception as e:
        print("\n===== CREATE PREVIEW ERROR =====")
        traceback.print_exc()
        print("================================\n")
        raise HTTPException(status_code=500, detail=str(e) or "Create preview failed") from e

    brief = ResearchBrief.model_validate(record["research_brief"])
    return CrawlPreviewResponse(
        preview_id=record["preview_id"],
        status=record.get("status") or "pending",
        scope_fingerprint=record["scope_fingerprint"],
        composed_query=record.get("composed_query") or "",
        research_brief=brief,
        effective_keywords=list(record.get("effective_keywords") or []),
        expires_at=record.get("expires_at"),
    )


# ⚠️ 原 `POST /local-crawl/search`（同步全量采集）已于 2026-12-06 随旧版「自动化全流程」一起删除。
#    理由：它只有已废弃的旧版页面在调，正式采集流程走 `/local-crawl/previews` → `/local-crawl/runs`。
#    ⚠️ **底层采集服务 `crawl_local_site_notes()` 保留不动** —— 它仍被测试直接调用（`crawl_fn` 注入），
#       也仍是 `/previews` + `/runs` 链路下的采集实现。不要因为删了一个 API 就重构采集服务。


@router.post(
    "/runs",
    response_model=CrawlRunCreateResponse,
    summary="创建后台检索任务；优先用 preview_id 确认路径（不再次意图分析）",
)
async def create_crawl_run(request: CrawlRunCreateRequest) -> CrawlRunCreateResponse:
    # ⚠️ 模块 C：洞察路径 ⇒ 服务端强制剥离创作参考档案（决策 6）。
    #    创作路径 ⇒ **不做任何改动**（指纹与行为完全不变）。
    strip_creation_context(request)
    try:
        if (request.preview_id or "").strip():
            # skip_intent_gate：仅用于构造指纹，避免空输入校验干扰确认路径
            scope_req = SearchCrawlRequest(
                user_query=request.user_query,
                clarification=request.clarification,
                keywords=list(request.keywords or []),
                topic_words=list(request.topic_words or []),
                min_comments=request.min_comments,
                min_likes=request.min_likes,
                min_favorites=request.min_favorites,
                target_count=request.target_count,
                budget_tier=request.budget_tier,
                crawl_depth=request.crawl_depth,
                recall_backend=request.recall_backend,
                account_id=request.account_id,
                creator_reference_profile_id=request.creator_reference_profile_id,
                creator_reference_version=request.creator_reference_version,
                research_path=request.research_path,
                skip_intent_gate=True,
            )
            fp = (request.scope_fingerprint or "").strip() or scope_fingerprint(scope_req)
            record = submit_crawl_run_from_preview(
                request.preview_id.strip(),
                scope_fingerprint=fp,
                # ⚠️ 模块 C：路径绑定校验（防洞察消费创作预览）
                research_path=request.research_path,
            )
        else:
            legacy = SearchCrawlRequest(
                user_query=request.user_query,
                clarification=request.clarification,
                keywords=list(request.keywords or []),
                topic_words=list(request.topic_words or []),
                min_comments=request.min_comments,
                min_likes=request.min_likes,
                min_favorites=request.min_favorites,
                target_count=request.target_count,
                budget_tier=request.budget_tier,
                crawl_depth=request.crawl_depth,
                recall_backend=request.recall_backend,
                account_id=request.account_id,
                creator_reference_profile_id=request.creator_reference_profile_id,
                creator_reference_version=request.creator_reference_version,
                research_path=request.research_path,
                # CreatorMemory（Stage 4）：用户主动开启才注入
                use_creator_memory=bool(request.use_creator_memory),
                selected_memory_ids=list(request.selected_memory_ids or []) or None,
                current_direction_ids=list(request.current_direction_ids or []) or None,
            )
            record = submit_crawl_run(legacy)
    except PreviewError as e:
        raise HTTPException(status_code=400, detail=_preview_http_detail(e)) from e
    except ClarificationRequired as e:
        raise HTTPException(status_code=400, detail=_gated_http_detail(e)) from e
    except RetrievalGateError as e:
        raise HTTPException(status_code=400, detail=_gated_http_detail(e)) from e
    except IntentAnalysisError as e:
        raise HTTPException(
            status_code=400,
            detail={"error": "intent_failed", "message": str(e)},
        ) from e
    except Exception as e:
        print("\n===== CREATE CRAWL RUN ERROR =====")
        traceback.print_exc()
        print("=================================\n")
        raise HTTPException(status_code=500, detail=str(e) or "Create run failed") from e

    return _record_to_create_response(record)


@router.get(
    "/runs/{run_id}",
    response_model=CrawlRunStatusResponse,
    summary="查询后台检索任务状态与进度",
)
async def get_crawl_run(run_id: str) -> CrawlRunStatusResponse:
    record = load_run(run_id)
    if not record:
        raise HTTPException(status_code=404, detail=f"run not found: {run_id}")

    brief = None
    raw_brief = record.get("research_brief")
    if isinstance(raw_brief, dict):
        try:
            brief = ResearchBrief.model_validate(raw_brief)
        except Exception:
            brief = None

    prog = record.get("progress") or {}
    return CrawlRunStatusResponse(
        run_id=record["run_id"],
        status=record.get("status") or "unknown",
        stage=record.get("stage") or "unknown",
        created_at=record.get("created_at"),
        started_at=record.get("started_at"),
        updated_at=record.get("updated_at"),
        finished_at=record.get("finished_at"),
        research_brief=brief,
        effective_keywords=list(record.get("effective_keywords") or []),
        progress=CrawlRunProgress.model_validate(prog),
        error=record.get("error"),
        result_available=bool(record.get("result_available")),
        research_status=record.get("research_status"),
        research_message=record.get("research_message"),
        count=record.get("count"),
    )


@router.get(
    "/runs/{run_id}/result",
    response_model=SearchCrawlResponse,
    summary="读取已完成任务的持久化结果",
)
async def get_crawl_run_result(run_id: str) -> SearchCrawlResponse:
    record = load_run(run_id)
    if not record:
        raise HTTPException(status_code=404, detail=f"run not found: {run_id}")
    if not record.get("result_available"):
        raise HTTPException(
            status_code=409,
            detail={
                "error": "result_not_ready",
                "message": f"任务尚未产生结果（status={record.get('status')}）",
                "status": record.get("status"),
                "stage": record.get("stage"),
            },
        )
    payload = load_result(run_id)
    if not payload:
        raise HTTPException(status_code=404, detail="result file missing")
    return SearchCrawlResponse.model_validate(payload)
