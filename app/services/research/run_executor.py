"""
检索后台任务执行器（单进程 asyncio）。

意图门禁在提交时同步完成；后台只跑已 skip_intent_gate 的请求，避免重复 LLM。
"""

from __future__ import annotations

import asyncio
import traceback
from typing import Any, Callable, Dict, Optional, Awaitable

from app.models.schemas import SearchCrawlRequest, SearchCrawlResponse
from app.services.intent_analyzer import (
    IntentAnalysisError,
    RetrievalGateError,
    apply_brief_keywords_to_request,
    assert_brief_allows_retrieval,
    persist_brief_trace,
    resolve_research_brief_for_crawl,
)
from app.services.local_site_crawler_service import XHSCrawler
from app.services.note_bundle_store import extract_note_id
from app.services.research.run_store import (
    ACTIVE_STATUSES,
    create_run_record,
    load_run,
    new_run_id,
    save_result,
    update_run,
    _utc_now,
)

# 保留 Task 引用，防止被 GC；异常时落盘 failed
_background_tasks: Dict[str, asyncio.Task] = {}

CrawlFn = Callable[[SearchCrawlRequest], Awaitable[SearchCrawlResponse]]


class ClarificationRequired(Exception):
    """门禁要求澄清；携带 brief。"""

    def __init__(self, message: str, *, brief=None):
        super().__init__(message)
        self.brief = brief


def prepare_gated_request(request: SearchCrawlRequest) -> tuple[SearchCrawlRequest, Any, str]:
    """
    同步意图解析 + 门禁。通过后返回 (gated_request, brief, composed)。
    needs_clarification → ClarificationRequired
    其它意图错误 → IntentAnalysisError / RetrievalGateError
    """
    brief, composed = resolve_research_brief_for_crawl(request)
    try:
        assert_brief_allows_retrieval(brief)
    except RetrievalGateError as e:
        raise ClarificationRequired(str(e), brief=e.brief or brief) from e

    gated = apply_brief_keywords_to_request(request, brief)
    data = gated.model_dump()
    data["skip_intent_gate"] = True
    # `apply_brief_keywords_to_request` 会把 CreatorMemory 上下文写进 research_brief，
    # 这里必须保留**已注入**的那一份 —— 用未注入的 brief 覆盖会把注入结果丢掉。
    enriched_brief = getattr(gated, "research_brief", None) or brief
    data["research_brief"] = enriched_brief
    gated_req = SearchCrawlRequest.model_validate(data)
    persist_brief_trace(
        composed_query=composed,
        brief=enriched_brief,
        source="research_run_submit",
        effective_keywords=list(gated_req.keywords),
    )
    return gated_req, enriched_brief, composed


def create_research_preview(request: SearchCrawlRequest) -> Dict[str, Any]:
    """
    意图分析 + 门禁通过后写入预览（不启动检索）。
    同一轮只调用一次 LLM（关键词模式不调 LLM）。

    澄清轮：prepare_gated_request 在 assert 失败时抛 ClarificationRequired，
    **不会**执行到 create_preview_record，故无 preview JSON 落盘、也不污染
    既有 preview_id。路由层将 ClarificationRequired 转为 400 + brief。
    """
    from app.services.research.preview_store import (
        create_preview_record,
        scope_fingerprint,
    )

    # 门禁未通过则在此抛 ClarificationRequired，下方落盘不会执行
    gated_req, brief, composed = prepare_gated_request(request)
    fp = scope_fingerprint(request)
    # 指纹基于用户提交范围；gated_req 已清掉 user_query，故用原始 request
    record = create_preview_record(
        gated_request=gated_req,
        brief=brief.model_dump(mode="json"),
        composed_query=composed,
        scope_fp=fp,
    )
    return record


def _schedule_run(
    gated_req: SearchCrawlRequest,
    brief: Any,
    *,
    crawl_fn: Optional[CrawlFn] = None,
) -> Dict[str, Any]:
    run_id = new_run_id()
    brief_dump = (
        brief.model_dump(mode="json")
        if hasattr(brief, "model_dump")
        else (brief if isinstance(brief, dict) else None)
    )
    record = create_run_record(
        run_id=run_id,
        request_payload=gated_req.model_dump(mode="json"),
        research_brief=brief_dump,
        effective_keywords=list(gated_req.keywords or []),
        stage="queued",
    )

    task = asyncio.create_task(
        _execute_run(run_id, gated_req, crawl_fn=crawl_fn),
        name=f"crawl-run-{run_id}",
    )
    _background_tasks[run_id] = task

    def _cleanup(t: asyncio.Task) -> None:
        _background_tasks.pop(run_id, None)

    task.add_done_callback(_cleanup)
    return record


def submit_crawl_run(
    request: SearchCrawlRequest,
    *,
    crawl_fn: Optional[CrawlFn] = None,
) -> Dict[str, Any]:
    """
    直接创建任务（兼容测试/API）：会执行意图分析。
    工作台确认路径请用 submit_crawl_run_from_preview，避免重复 LLM。
    """
    gated_req, brief, _composed = prepare_gated_request(request)
    return _schedule_run(gated_req, brief, crawl_fn=crawl_fn)


def cancel_run(run_id: str, *, reason: str = "任务已取消") -> bool:
    """取消内存中的后台 Task（若有），并把仍为 queued/running 的磁盘状态标为 interrupted。"""
    rid = str(run_id or "").strip()
    if not rid:
        return False
    touched = False
    task = _background_tasks.get(rid)
    if task is not None and not task.done():
        task.cancel()
        touched = True
    rec = load_run(rid)
    if rec is not None and rec.get("status") in ACTIVE_STATUSES:
        update_run(
            rid,
            status="interrupted",
            stage="interrupted",
            error=reason,
            finished_at=_utc_now(),
        )
        touched = True
    return touched


def submit_crawl_run_from_preview(
    preview_id: str,
    *,
    scope_fingerprint: str,
    research_path: Optional[str] = None,
    crawl_fn: Optional[CrawlFn] = None,
) -> Dict[str, Any]:
    """
    用已确认预览创建任务：不再调用意图 LLM。
    预览一次性消费；指纹必须与创建预览时一致。

    ⚠️ 模块 C：`research_path` 用于校验路径一致（防跨路径消费预览）。
    传 `None` ⇒ 不校验（旧调用方行为完全不变）。
    """
    from app.services.research.preview_store import PreviewError, attach_run_id, consume_preview
    from app.models.schemas import ResearchBrief

    try:
        preview = consume_preview(
            preview_id, scope_fp=scope_fingerprint, research_path=research_path
        )
    except PreviewError:
        raise

    gated_raw = preview.get("gated_request") or {}
    gated_req = SearchCrawlRequest.model_validate(gated_raw)
    if not gated_req.skip_intent_gate:
        data = gated_req.model_dump()
        data["skip_intent_gate"] = True
        gated_req = SearchCrawlRequest.model_validate(data)

    brief_raw = preview.get("research_brief") or {}
    brief = ResearchBrief.model_validate(brief_raw)
    # 再次门禁：防止磁盘被篡改成非 ready
    try:
        assert_brief_allows_retrieval(brief)
    except RetrievalGateError as e:
        raise ClarificationRequired(str(e), brief=e.brief or brief) from e

    record = _schedule_run(gated_req, brief, crawl_fn=crawl_fn)
    attach_run_id(preview_id, record["run_id"])
    return record


async def _execute_run(
    run_id: str,
    gated_req: SearchCrawlRequest,
    *,
    crawl_fn: Optional[CrawlFn] = None,
) -> None:
    await asyncio.to_thread(
        update_run,
        run_id,
        status="running",
        stage="recall",
        started_at=_utc_now(),
    )

    comment_ok = 0
    comment_fail = 0
    note_ids: list[str] = []

    def _offload_status_write() -> None:
        """status.json 写入是同步磁盘 I/O（含 fsync + Windows 占用重试），
        放到工作线程执行，避免阻塞 FastAPI 事件循环导致 HTTP 假死。"""
        return None

    def on_progress(*args: Any, **kwargs: Any) -> None:
        stage = args[0] if args else kwargs.pop("stage", "")
        patch: Dict[str, Any] = {}
        if "recalled" in kwargs:
            patch["recalled"] = int(kwargs["recalled"] or 0)
        if "preranked" in kwargs:
            patch["preranked"] = int(kwargs["preranked"] or 0)
        if "deep_fetched" in kwargs:
            patch["deep_fetched"] = int(kwargs["deep_fetched"] or 0)
        if "deep_accepted" in kwargs:
            patch["deep_accepted"] = int(kwargs["deep_accepted"] or 0)
        # comment_ok/fail 仅接受单次增量（通常为 1）。
        # opencli_phase=end 的汇总字段使用 opencli_comment_*，不得再累加。
        if kwargs.get("opencli_phase") != "end":
            if kwargs.get("comment_ok"):
                comment_ok += int(kwargs["comment_ok"])
                patch["comment_ok"] = comment_ok
            if kwargs.get("comment_fail"):
                comment_fail += int(kwargs["comment_fail"])
                patch["comment_fail"] = comment_fail
        if "opencli_comment_ok" in kwargs:
            # 终态快照：与累计增量对齐写回，便于核对（不二次累加）
            patch["opencli_comment_ok"] = int(kwargs["opencli_comment_ok"] or 0)
            patch["opencli_comment_fail"] = int(kwargs.get("opencli_comment_fail") or 0)
        if "stage_timings_ms" in kwargs and isinstance(kwargs["stage_timings_ms"], dict):
            patch["stage_timings_ms"] = dict(kwargs["stage_timings_ms"])
        nid = kwargs.get("note_id")
        if nid:
            if nid not in note_ids:
                note_ids.append(str(nid))
            patch["note_ids"] = list(note_ids)
        try:
            update_run(run_id, stage=stage, progress=patch if patch else None)
        except Exception:
            pass

    try:
        if crawl_fn is not None:
            # 测试注入：仍尊重 skip_intent_gate 的 gated_req
            on_progress("deep_fetch")
            resp = await crawl_fn(gated_req)
        else:
            crawler = XHSCrawler(
                gated_req,
                run_id=run_id,
                on_progress=on_progress,
                on_blocking_io=_offload_status_write,
            )
            resp = await crawler.crawl()

        # 从结果补齐 note_ids
        for item in resp.items or []:
            nid = extract_note_id(getattr(item, "url", None) or "")
            if nid and nid != "unknown" and nid not in note_ids:
                note_ids.append(nid)

        on_progress(
            "saving",
            deep_accepted=len(resp.items or []),
            recalled=resp.recalled,
            preranked=resp.preranked,
            deep_fetched=resp.deep_fetched,
        )
        if note_ids:
            await asyncio.to_thread(update_run, run_id, progress={"note_ids": list(note_ids)})

        payload = resp.model_dump(mode="json")
        await asyncio.to_thread(save_result, run_id, payload)

        final_status = _map_final_status(resp)
        await asyncio.to_thread(
            update_run,
            run_id,
            status=final_status,
            stage="done",
            finished_at=_utc_now(),
            error=None if final_status != "failed" else (resp.research_message or "failed"),
            research_status=resp.research_status,
            research_message=resp.research_message,
            count=resp.count,
            progress={
                "recalled": resp.recalled,
                "preranked": resp.preranked,
                "deep_fetched": resp.deep_fetched,
                "deep_accepted": len(resp.items or []),
                "note_ids": list(note_ids),
                "comment_ok": comment_ok,
                "comment_fail": comment_fail,
                "stage_timings_ms": (resp.budget_used or {}).get("stage_timings_ms")
                if isinstance(resp.budget_used, dict)
                else None,
            },
        )
    except asyncio.CancelledError:
        await asyncio.to_thread(
            update_run,
            run_id,
            status="interrupted",
            stage="interrupted",
            error="任务被取消",
            finished_at=_utc_now(),
        )
        raise
    except Exception as e:
        traceback.print_exc()
        await asyncio.to_thread(
            update_run,
            run_id,
            status="failed",
            stage="failed",
            error=str(e) or e.__class__.__name__,
            finished_at=_utc_now(),
        )


def _map_final_status(resp: SearchCrawlResponse) -> str:
    """将 SearchCrawlResponse.research_status 映射为 run 终态。

    - succeeded: 正常完成（含「无合格样本」的 empty 成功结束）
    - partial: 有部分采集/证据不足（incomplete_data 等）
    - failed: 仅当响应明确失败码；OpenCLI 超时/评论缺失本身不判 failed
    """
    code = (resp.research_status or "").lower()
    count = int(resp.count or 0)
    deep = int(resp.deep_fetched or 0)

    if code in ("failed", "error", "fatal"):
        return "failed"
    if code in ("incomplete_data", "partial"):
        return "partial"
    if code == "ok" and count > 0:
        return "succeeded"
    if code in ("insufficient_candidates",) and count == 0:
        # 正常跑完但无有效样本：成功结束（空结果），不是采集崩溃
        return "succeeded"
    if count > 0 and code not in ("ok",):
        return "partial"
    if deep > 0 and count == 0:
        return "partial"
    if count > 0:
        return "succeeded"
    return "succeeded"