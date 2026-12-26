"""
Direct（开始创作）任务编排：意图分析 → 澄清 → 计划确认 → 启动采集。

复用 intent / preview / submit_crawl_run_from_preview；
不依赖 ResearchSession / handoff / xhs_crawl_result。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.models.schemas import ResearchBrief, SearchCrawlRequest
from app.services.direct.task_store import (
    MAX_AGENT_CLARIFY_ROUNDS,
    _normalize_crawl_depth,
    append_conversation_turn,
    build_conversation_context,
    create_task_record,
    load_task,
    save_task,
    update_task,
)
from app.services.research.material_limits import depth_target_count as _depth_target_count
from app.services.research.preview_store import PreviewError, scope_fingerprint
from app.services.research.run_executor import (
    ClarificationRequired,
    create_research_preview,
    submit_crawl_run_from_preview,
)
from app.services.research.run_store import load_result, load_run


class DirectTaskError(Exception):
    def __init__(self, code: str, message: str, *, task: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.task = task


def compose_direct_user_query(
    *,
    subject: str,
    user_goal: str = "",
    content_angle: str = "",
    writing_constraints: str = "",
) -> str:
    parts = []
    s = (subject or "").strip()
    g = (user_goal or "").strip()
    a = (content_angle or "").strip()
    c = (writing_constraints or "").strip()
    if s:
        parts.append(f"主题：{s}")
    if g:
        parts.append(f"想写成：{g}")
    if a:
        parts.append(f"切入角度：{a}")
    if c:
        parts.append(f"写稿要求：{c}")
    if not parts:
        raise DirectTaskError("empty_subject", "请先填写主题或创作目标")
    return "\n".join(parts)


def _public_task(rec: Dict[str, Any]) -> Dict[str, Any]:
    """对外返回的任务快照（不含过大内部字段可裁剪）。"""
    from app.services.creator_experience_utils import coerce_allow_fictional_experience

    brief = rec.get("research_brief")
    return {
        "task_id": rec.get("task_id"),
        "stage": rec.get("stage"),
        "subject": rec.get("subject") or "",
        "user_goal": rec.get("user_goal") or "",
        "content_angle": rec.get("content_angle") or "",
        "writing_constraints": rec.get("writing_constraints") or "",
        "creator_experience": rec.get("creator_experience") or "",
        "allow_fictional_experience": coerce_allow_fictional_experience(
            rec.get("allow_fictional_experience"), default=True
        ),
        "account_id": rec.get("account_id"),
        # --- CreatorMemory（Stage 4 / P2）---
        # 默认 False：未开启则 Writer 完全不注入任何 CreatorMemory。
        "use_creator_memory": bool(rec.get("use_creator_memory")),
        # 内容方向 id（来自真实分析结果）；空 → 方向级经验不注入。
        "current_direction_ids": list(rec.get("current_direction_ids") or []),
        # --- CreatorReference（外部参考创作者档案）---
        # 空 → Writer 完全不读取、不注入任何参考创作指导。
        "creator_reference_profile_id": rec.get("creator_reference_profile_id"),
        "creator_reference_version": rec.get("creator_reference_version"),
        # 采集预算档位（用户在「开始创作」页选；存量任务缺字段 → standard）
        "crawl_depth": _normalize_crawl_depth(rec.get("crawl_depth")),
        "preview_id": rec.get("preview_id"),
        "scope_fingerprint": rec.get("scope_fingerprint"),
        "run_id": rec.get("run_id"),
        "research_brief": brief,
        "composed_query": rec.get("composed_query") or "",
        "effective_keywords": list(rec.get("effective_keywords") or []),
        "clarifying_question": rec.get("clarifying_question") or "",
        "assistant_reply": rec.get("assistant_reply") or "",
        "agent_clarify_count": int(rec.get("agent_clarify_count") or 0),
        "result_snapshot": rec.get("result_snapshot"),
        "research_snapshot": rec.get("research_snapshot"),
        "angle_candidates": list(rec.get("angle_candidates") or []),
        "angle_snapshot": rec.get("angle_snapshot"),
        "angle_confirmed_at": rec.get("angle_confirmed_at"),
        "writer_status": rec.get("writer_status"),
        "writer_error": rec.get("writer_error"),
        "writer_completed_at": rec.get("writer_completed_at"),
        "has_writer_result": bool(rec.get("writer_result")),
        "experience_confirmation": rec.get("experience_confirmation"),
        "delivery_diag_status": rec.get("delivery_diag_status"),
        "critic_status": rec.get("critic_status") or "none",
        "critic_decision": rec.get("critic_decision"),
        "has_critic_result": bool(rec.get("critic_result")),
        "critic_updated_at": rec.get("critic_updated_at"),
        "writer_runs": list(rec.get("writer_runs") or []),
        "error": rec.get("error"),
        "created_at": rec.get("created_at"),
        "updated_at": rec.get("updated_at"),
    }


# 采集完成后的下游阶段：sync 不得倒退
_POST_RESULTS_STAGES = frozenset(
    {
        "results_ready",
        "insights_ready",
        "angle_selection",
        "angle_confirmed",
        "writing",
        "done",
    }
)


_RUN_SUCCESS = frozenset({"succeeded", "partial"})
_RUN_FAILED = frozenset({"failed", "interrupted"})
_RUN_ACTIVE = frozenset({"queued", "running"})


def _build_result_snapshot(result_payload: Dict[str, Any], *, run_status: str) -> Dict[str, Any]:
    """轻量快照：条数 + 少量标题，不复制全文材料。"""
    items = result_payload.get("items") or []
    if not isinstance(items, list):
        items = []
    titles = []
    for it in items[:5]:
        if isinstance(it, dict):
            t = (it.get("title") or "").strip()
            if t:
                titles.append(t[:80])
    return {
        "count": int(result_payload.get("count") or len(items) or 0),
        "research_status": result_payload.get("research_status"),
        "research_message": result_payload.get("research_message"),
        "sample_titles": titles,
        "run_status": run_status,
        "has_items": len(items) > 0,
    }


def sync_direct_task_run(task_id: str) -> Dict[str, Any]:
    """
    用任务绑定的 run_id 同步采集状态。
    - 前端不得传入任意 run_id；只读 DirectTask.run_id
    - 成功且有材料 → results_ready + result_snapshot
    - 空结果 / 失败 → failed（不可伪装完成，不可 Writer）
    """
    rec = load_task(task_id)
    if not rec:
        raise DirectTaskError("task_not_found", "Direct 任务不存在或 id 无效")

    run_id = (rec.get("run_id") or "").strip()
    if not run_id:
        raise DirectTaskError(
            "run_missing",
            "当前任务还没有绑定采集 run，请先确认研究计划并启动采集",
            task=_public_task(rec),
        )

    stage = rec.get("stage")
    # 已进入后续阶段：只返回，不倒退（2B/2C 会继续用）
    if stage in _POST_RESULTS_STAGES:
        return _public_task(rec)

    run = load_run(run_id)
    if not run:
        rec["stage"] = "failed"
        rec["error"] = "绑定的采集任务找不到了，请重新确认研究计划后再试。"
        rec["result_snapshot"] = None
        save_task(rec)
        raise DirectTaskError("run_not_found", rec["error"], task=_public_task(rec))

    # 归属：run_id 必须等于任务记录（已由加载路径保证）；额外确认 status 记录存在
    if (run.get("run_id") or "").strip() and (run.get("run_id") or "").strip() != run_id:
        rec["stage"] = "failed"
        rec["error"] = "采集任务归属校验失败，已阻止读取其他任务材料。"
        save_task(rec)
        raise DirectTaskError("run_task_mismatch", rec["error"], task=_public_task(rec))

    status = (run.get("status") or "").strip()

    if status in _RUN_ACTIVE:
        # 保持 crawling；附带进度到 error 字段不合适，由 API 另返回 run 进度
        if stage != "crawling":
            rec["stage"] = "crawling"
            save_task(rec)
        return _public_task(rec)

    if status in _RUN_FAILED:
        rec["stage"] = "failed"
        rec["error"] = (
            run.get("error")
            or f"本次采集未成功（status={status}）。可以改写主题后重新分析，或调整研究范围后再试。"
        )
        rec["result_snapshot"] = None
        save_task(rec)
        return _public_task(rec)

    if status not in _RUN_SUCCESS:
        rec["stage"] = "failed"
        rec["error"] = f"采集状态异常（status={status or 'unknown'}），不能当作研究完成。"
        rec["result_snapshot"] = None
        save_task(rec)
        return _public_task(rec)

    if not run.get("result_available"):
        # 终态但结果文件未标记可用
        rec["stage"] = "failed"
        rec["error"] = "采集已结束，但还没有可用结果文件。请稍后重试或重新开始研究。"
        rec["result_snapshot"] = None
        save_task(rec)
        return _public_task(rec)

    payload = load_result(run_id)
    if not payload:
        rec["stage"] = "failed"
        rec["error"] = "采集结果文件缺失，无法继续。请重新开始研究。"
        rec["result_snapshot"] = None
        save_task(rec)
        return _public_task(rec)

    snap = _build_result_snapshot(payload, run_status=status)
    if not snap.get("has_items") or int(snap.get("count") or 0) <= 0:
        rec["stage"] = "failed"
        rec["result_snapshot"] = snap
        rec["error"] = (
            "这次检索没有找到可用的参考笔记。"
            "可以换个说法补充主题后再分析，或缩小/调整关注点后重试。"
        )
        save_task(rec)
        return _public_task(rec)

    rec["stage"] = "results_ready"
    rec["result_snapshot"] = snap
    rec["error"] = None
    save_task(rec)
    return _public_task(rec)


def get_direct_research_status(task_id: str) -> Dict[str, Any]:
    """同步 run 并返回任务 + 进度（不含完整 items）。"""
    # 先取任务；无 run 时 sync 会报错——对 idle/plan 等阶段允许只返回任务
    rec = load_task(task_id)
    if not rec:
        raise DirectTaskError("task_not_found", "Direct 任务不存在或 id 无效")

    run_progress = None
    run_status = None
    run_stage = None
    run_error = None
    run_id = (rec.get("run_id") or "").strip()

    if run_id and rec.get("stage") in (
        "crawling",
        "failed",
        "results_ready",
        "insights_ready",
        "angle_selection",
        "angle_confirmed",
        "writing",
        "done",
    ):
        task_pub = sync_direct_task_run(task_id)
        run = load_run(run_id)
        if run:
            run_status = run.get("status")
            run_stage = run.get("stage")
            run_error = run.get("error")
            run_progress = run.get("progress") or {}
        return {
            "task": task_pub,
            "run_id": run_id,
            "run_status": run_status,
            "run_stage": run_stage,
            "run_error": run_error,
            "progress": run_progress,
        }

    return {
        "task": _public_task(rec),
        "run_id": run_id or None,
        "run_status": None,
        "run_stage": None,
        "run_error": None,
        "progress": None,
    }


def get_direct_research_result(task_id: str) -> Dict[str, Any]:
    """
    读取当前任务自己的研究结果（权威 run_id）。
    Batch2A：返回快照 + 可追溯的 note 摘要列表（供 2B 整理）；仍校验归属。
    """
    rec = load_task(task_id)
    if not rec:
        raise DirectTaskError("task_not_found", "Direct 任务不存在或 id 无效")

    # 先同步
    if rec.get("stage") == "crawling" or (
        rec.get("run_id") and rec.get("stage") not in _POST_RESULTS_STAGES
    ):
        pub = sync_direct_task_run(task_id)
        rec = load_task(task_id) or rec
    else:
        pub = _public_task(rec)

    if pub.get("stage") == "crawling":
        raise DirectTaskError(
            "result_not_ready",
            "采集还在进行中，请稍后再看研究结果。",
            task=pub,
        )
    if pub.get("stage") == "failed":
        raise DirectTaskError(
            "research_failed",
            pub.get("error") or "本次研究失败，不能进入写稿。",
            task=pub,
        )
    if pub.get("stage") not in _POST_RESULTS_STAGES:
        raise DirectTaskError(
            "invalid_stage",
            f"当前阶段 {pub.get('stage')} 还没有可展示的研究结果。",
            task=pub,
        )

    run_id = (rec.get("run_id") or "").strip()
    if not run_id:
        raise DirectTaskError("run_missing", "任务缺少 run_id，无法读取材料", task=pub)

    run = load_run(run_id)
    if not run:
        raise DirectTaskError("run_not_found", "绑定的采集任务不存在", task=pub)

    payload = load_result(run_id)
    if not payload:
        raise DirectTaskError("result_missing", "结果文件缺失", task=pub)

    items = payload.get("items") or []
    if not isinstance(items, list) or not items:
        raise DirectTaskError(
            "empty_result",
            "没有可用参考笔记，不能当作研究完成。",
            task=pub,
        )

    # 摘要条：给前端/2B 用，不全文灌屏
    notes_brief = []
    for it in items[:30]:
        if not isinstance(it, dict):
            continue
        notes_brief.append(
            {
                "title": (it.get("title") or "")[:120],
                "likes": it.get("likes") or 0,
                "comments": it.get("comments") or 0,
                "url": it.get("url") or "",
                "keyword_used": it.get("keyword_used") or "",
                "content_preview": ((it.get("content") or "").strip()[:160]),
            }
        )

    return {
        "task": pub,
        "run_id": run_id,
        "count": int(payload.get("count") or len(items)),
        "result_snapshot": rec.get("result_snapshot") or _build_result_snapshot(payload, run_status=run.get("status") or ""),
        "notes_brief": notes_brief,
        # 明确：完整 items 不由此接口随意外泄给写稿前端；Writer 门禁在 2C 服务端装载
        "items_for_client": False,
    }


def create_direct_task(
    *,
    subject: str,
    user_goal: str = "",
    content_angle: str = "",
    writing_constraints: str = "",
    account_id: Optional[str] = None,
    allow_fictional_experience: bool = True,
    use_creator_memory: bool = False,
    current_direction_ids: Optional[List[str]] = None,
    creator_reference_profile_id: Optional[str] = None,
    creator_reference_version: Optional[int] = None,
    crawl_depth: str = "standard",
) -> Dict[str, Any]:
    """新建空任务；不继承任何旧 preview / run / 全局缓存。"""
    if not (subject or "").strip() and not (user_goal or "").strip():
        raise DirectTaskError("empty_subject", "请先填写主题或创作目标")
    rec = create_task_record(
        subject=subject,
        user_goal=user_goal,
        content_angle=content_angle,
        writing_constraints=writing_constraints,
        account_id=account_id,
        allow_fictional_experience=bool(allow_fictional_experience),
        use_creator_memory=bool(use_creator_memory),
        current_direction_ids=list(current_direction_ids or []),
        creator_reference_profile_id=creator_reference_profile_id,
        creator_reference_version=creator_reference_version,
        crawl_depth=crawl_depth,
    )
    # 首轮用户意图写入对话，供澄清上下文
    q = compose_direct_user_query(
        subject=rec["subject"],
        user_goal=rec["user_goal"],
        content_angle=rec["content_angle"],
        writing_constraints=rec["writing_constraints"],
    )
    append_conversation_turn(rec, role="user", text=q)
    save_task(rec)
    return _public_task(rec)


def get_direct_task(task_id: str) -> Dict[str, Any]:
    rec = load_task(task_id)
    if not rec:
        raise DirectTaskError("task_not_found", "Direct 任务不存在或 id 无效")
    return _public_task(rec)


def _build_search_request(rec: Dict[str, Any], *, clarification: Optional[str] = None) -> SearchCrawlRequest:
    user_query = compose_direct_user_query(
        subject=rec.get("subject") or "",
        user_goal=rec.get("user_goal") or "",
        content_angle=rec.get("content_angle") or "",
        writing_constraints=rec.get("writing_constraints") or "",
    )
    ctx = build_conversation_context(rec)
    # ⭐ 采集预算档位：跟随本 task 记录的 `crawl_depth`（用户在「开始创作」页选）。
    #    ⚠️ 存量 task 没有该字段 → `_normalize_crawl_depth` 回落 standard（行为不变）。
    depth = _normalize_crawl_depth(rec.get("crawl_depth"))
    return SearchCrawlRequest(
        user_query=user_query,
        clarification=(clarification or "").strip() or None,
        conversation_context=ctx or None,
        account_id=rec.get("account_id"),
        crawl_depth=depth,
        target_count=_depth_target_count(depth),
        budget_tier="standard",
    )


def _apply_clarification_brief(rec: Dict[str, Any], brief: Any) -> None:
    dumped = brief.model_dump(mode="json") if hasattr(brief, "model_dump") else dict(brief or {})
    rec["research_brief"] = dumped
    rec["stage"] = "needs_clarification"
    rec["preview_id"] = None
    rec["scope_fingerprint"] = None
    rec["run_id"] = None
    rec["clarifying_question"] = (dumped.get("clarifying_question") or "").strip()
    rec["assistant_reply"] = (dumped.get("assistant_reply") or "").strip()
    rec["error"] = None
    rec["agent_clarify_count"] = int(rec.get("agent_clarify_count") or 0) + 1
    reply = rec["assistant_reply"] or rec["clarifying_question"]
    if reply:
        append_conversation_turn(rec, role="assistant", text=reply)


def _apply_ready_preview(rec: Dict[str, Any], preview: Dict[str, Any]) -> None:
    brief_raw = preview.get("research_brief") or {}
    rec["stage"] = "plan_ready"
    rec["preview_id"] = preview.get("preview_id")
    rec["scope_fingerprint"] = preview.get("scope_fingerprint")
    rec["run_id"] = None
    rec["research_brief"] = brief_raw
    rec["composed_query"] = preview.get("composed_query") or ""
    rec["effective_keywords"] = list(preview.get("effective_keywords") or [])
    rec["clarifying_question"] = ""
    rec["assistant_reply"] = (
        (brief_raw.get("assistant_reply") or "").strip() if isinstance(brief_raw, dict) else ""
    )
    rec["error"] = None
    if rec["assistant_reply"]:
        append_conversation_turn(rec, role="assistant", text=rec["assistant_reply"])


def analyze_direct_task(
    task_id: str,
    *,
    clarification: Optional[str] = None,
) -> Dict[str, Any]:
    """
    对当前任务做意图分析并生成 preview（ready）或进入 needs_clarification。
    新任务不继承旧 preview_id / run_id（本函数会覆盖绑定）。
    """
    rec = load_task(task_id)
    if not rec:
        raise DirectTaskError("task_not_found", "Direct 任务不存在或 id 无效")

    if rec.get("stage") in (
        "crawling",
        "results_ready",
        "insights_ready",
        "angle_selection",
        "angle_confirmed",
        "writing",
        "done",
    ):
        raise DirectTaskError(
            "invalid_stage",
            f"当前阶段 {rec.get('stage')} 不可重新分析",
            task=_public_task(rec),
        )

    clar = (clarification or "").strip()
    if clar:
        append_conversation_turn(rec, role="user", text=clar)

    # 主动澄清已达上限且本次又没有用户补充 → 拒绝空转追问
    if (
        not clar
        and int(rec.get("agent_clarify_count") or 0) >= MAX_AGENT_CLARIFY_ROUNDS
        and rec.get("stage") == "needs_clarification"
    ):
        rec["stage"] = "failed"
        rec["error"] = (
            f"澄清轮次已达上限（{MAX_AGENT_CLARIFY_ROUNDS}）。"
            "请改写主题后新建任务，或主动补充更具体的说明后再试。"
        )
        save_task(rec)
        raise DirectTaskError("clarify_limit", rec["error"], task=_public_task(rec))

    rec["stage"] = "analyzing"
    rec["error"] = None
    # 分析前断开旧绑定，防止串任务
    rec["preview_id"] = None
    rec["scope_fingerprint"] = None
    rec["run_id"] = None
    save_task(rec)

    req = _build_search_request(rec, clarification=clar or None)
    try:
        preview = create_research_preview(req)
    except ClarificationRequired as e:
        _apply_clarification_brief(rec, e.brief)
        if int(rec.get("agent_clarify_count") or 0) > MAX_AGENT_CLARIFY_ROUNDS:
            rec["stage"] = "failed"
            rec["error"] = (
                f"澄清轮次已达上限（{MAX_AGENT_CLARIFY_ROUNDS}）。"
                "请改写主题后新建任务。"
            )
            save_task(rec)
            raise DirectTaskError("clarify_limit", rec["error"], task=_public_task(rec)) from e
        save_task(rec)
        return _public_task(rec)
    except Exception as e:
        rec["stage"] = "failed"
        rec["error"] = f"意图分析失败：{e}"
        save_task(rec)
        raise DirectTaskError("analyze_failed", rec["error"], task=_public_task(rec)) from e

    brief_raw = preview.get("research_brief") or {}
    status = brief_raw.get("status") if isinstance(brief_raw, dict) else None
    if status != "ready":
        # 防御：preview 落盘但 brief 非 ready —— 当作需澄清，不启动采集
        try:
            brief_obj = ResearchBrief.model_validate(brief_raw)
        except Exception:
            brief_obj = brief_raw
        _apply_clarification_brief(rec, brief_obj)
        save_task(rec)
        return _public_task(rec)

    _apply_ready_preview(rec, preview)
    # 用创建 preview 时同一套 request 校验指纹可复算
    try:
        rec["scope_fingerprint"] = preview.get("scope_fingerprint") or scope_fingerprint(req)
    except Exception:
        rec["scope_fingerprint"] = preview.get("scope_fingerprint")
    save_task(rec)
    return _public_task(rec)


def create_and_analyze(
    *,
    subject: str,
    user_goal: str = "",
    content_angle: str = "",
    writing_constraints: str = "",
    account_id: Optional[str] = None,
    allow_fictional_experience: bool = True,
    use_creator_memory: bool = False,
    current_direction_ids: Optional[List[str]] = None,
    creator_reference_profile_id: Optional[str] = None,
    creator_reference_version: Optional[int] = None,
    crawl_depth: str = "standard",
) -> Dict[str, Any]:
    """创建全新 task 并立即分析（不继承任何旧材料）。"""
    created = create_direct_task(
        subject=subject,
        user_goal=user_goal,
        content_angle=content_angle,
        writing_constraints=writing_constraints,
        account_id=account_id,
        allow_fictional_experience=bool(allow_fictional_experience),
        use_creator_memory=bool(use_creator_memory),
        current_direction_ids=list(current_direction_ids or []),
        creator_reference_profile_id=creator_reference_profile_id,
        creator_reference_version=creator_reference_version,
        crawl_depth=crawl_depth,
    )
    return analyze_direct_task(created["task_id"])


def confirm_plan_and_start_crawl(
    task_id: str,
    *,
    preview_id: Optional[str] = None,
    crawl_fn=None,
) -> Dict[str, Any]:
    """
    用户确认研究计划后启动采集。
    - 仅 plan_ready 可确认
    - preview 必须属于本 task
    - 失败 → failed，绝不 theme_only
    """
    rec = load_task(task_id)
    if not rec:
        raise DirectTaskError("task_not_found", "Direct 任务不存在或 id 无效")

    if rec.get("stage") == "needs_clarification":
        raise DirectTaskError(
            "needs_clarification",
            "意图尚未澄清，不能启动采集",
            task=_public_task(rec),
        )
    if rec.get("stage") != "plan_ready":
        raise DirectTaskError(
            "invalid_stage",
            f"当前阶段 {rec.get('stage')} 不能确认研究计划并启动采集",
            task=_public_task(rec),
        )

    bound_preview = (rec.get("preview_id") or "").strip()
    if not bound_preview:
        raise DirectTaskError(
            "preview_missing",
            "当前任务没有可确认的研究预览，请先完成意图分析",
            task=_public_task(rec),
        )

    req_preview = (preview_id or "").strip()
    if req_preview and req_preview != bound_preview:
        raise DirectTaskError(
            "preview_task_mismatch",
            "该预览不属于当前 Direct 任务，已拒绝启动采集",
            task=_public_task(rec),
        )

    scope_fp = (rec.get("scope_fingerprint") or "").strip()
    if not scope_fp:
        raise DirectTaskError(
            "scope_missing",
            "缺少研究范围指纹，请重新分析后再确认",
            task=_public_task(rec),
        )

    brief = rec.get("research_brief") or {}
    if isinstance(brief, dict) and brief.get("status") != "ready":
        raise DirectTaskError(
            "preview_not_ready",
            "研究简报未处于 ready，不能启动采集",
            task=_public_task(rec),
        )

    try:
        run_record = submit_crawl_run_from_preview(
            bound_preview,
            scope_fingerprint=scope_fp,
            crawl_fn=crawl_fn,
        )
    except PreviewError as e:
        rec["stage"] = "failed"
        rec["error"] = f"启动采集失败：{e.message}"
        save_task(rec)
        raise DirectTaskError(e.code, rec["error"], task=_public_task(rec)) from e
    except ClarificationRequired as e:
        rec["stage"] = "failed"
        rec["error"] = f"启动采集失败：{e}"
        save_task(rec)
        raise DirectTaskError("retrieval_gated", rec["error"], task=_public_task(rec)) from e
    except Exception as e:
        rec["stage"] = "failed"
        rec["error"] = f"启动采集失败：{e}"
        save_task(rec)
        raise DirectTaskError("crawl_start_failed", rec["error"], task=_public_task(rec)) from e

    run_id = (run_record or {}).get("run_id")
    if not run_id:
        rec["stage"] = "failed"
        rec["error"] = "启动采集失败：未返回 run_id"
        save_task(rec)
        raise DirectTaskError("crawl_start_failed", rec["error"], task=_public_task(rec))

    # 绑定：本 task 独占此 run_id
    rec["run_id"] = run_id
    rec["stage"] = "crawling"
    rec["error"] = None
    save_task(rec)
    return _public_task(rec)
