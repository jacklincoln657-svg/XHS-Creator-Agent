"""账号创作参考任务编排。不调用选题、Direct、Writer、handoff。"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from app.models.schemas import (
    CollectionEvidence,
    CreatorReferenceJob,
    CreatorReferenceProfile,
    CreatorSampleRef,
)
from app.services.comment.comment_analyzer import analyze_comments
from app.services.creator_reference_homepage import (
    fetch_note_via_playwright,
    recall_homepage_notes,
    try_fetch_comments,
)
from app.services.creator_reference_limits import (
    CREF_COMMENT_TIMEOUT_SEC,
    CREF_CONSEC_FAIL_LIMIT,
    CREF_FETCH_GAP_SEC,
    CREF_NOTE_TIMEOUT_SEC,
    CREF_TOTAL_WALL_SEC,
)
from app.services.creator_reference_store import (
    load_job,
    load_profile,
    mark_stale_jobs_interrupted,
    new_id,
    save_job,
    save_profile,
)
from app.services.creator_reference_urls import UrlNotAllowed, parse_homepage_url, parse_note_url
from app.services.note_bundle_store import extract_note_id, upsert_from_fetch, write_comment_snapshot
from app.services.style_analyst import build_profile

DEFAULT_MIN_BODY = 5
DEFAULT_MAX_URLS = 24
DEFAULT_MAX_DEEP = 12
DEFAULT_SCROLL = 4

_background: Dict[str, asyncio.Task] = {}

HomepageFn = Callable[..., Any]
FetchFn = Callable[..., Any]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _author_verified(note_author: Optional[str], creator_name: Optional[str]) -> bool:
    a = (note_author or "").strip().lower()
    c = (creator_name or "").strip().lower()
    if not a or not c:
        return False
    return a == c or a in c or c in a


def _usable_note_body(title: str, content: str) -> bool:
    """详情页打开成功但落到失效提示时，不能计为正文样本。"""
    text = f"{title or ''}\n{content or ''}"
    if not (content or "").strip():
        return False
    dead = ("你访问的页面不见了", "当前笔记暂时无法浏览", "内容不存在")
    return not any(s in text for s in dead)


def _is_risk_control(text: Optional[str]) -> bool:
    """是否命中平台风控 / 限流 / 签名失效。

    **复用**既有判定（`opencli_adapter.is_session_failure` 已包含
    `OPENCLI_RISK_CONTROL_ERROR_MARKERS`：security block / risk control / 风控 /
    xsec_token / captcha / too many requests / 访问频繁 …），
    不另建第二套风控关键词。
    """
    if not (text or "").strip():
        return False
    try:
        from app.services.research.adapters.opencli_adapter import is_session_failure

        return bool(is_session_failure(text))
    except Exception:
        return False


async def _fetch_with_timeout(
    fetch_fn: FetchFn, url: str, *, timeout_sec: float
) -> Dict[str, Any]:
    """单篇抓取加墙钟超时；超时返回失败结构，不抛给上层阻塞整轮。"""
    try:
        result = await asyncio.wait_for(fetch_fn(url), timeout=timeout_sec)
    except asyncio.TimeoutError:
        return {
            "success": False,
            "title": "",
            "content": "",
            "error": f"抓取超时（>{int(timeout_sec)}s）",
        }
    except Exception as e:
        return {
            "success": False,
            "title": "",
            "content": "",
            "error": str(e),
        }
    return (
        result
        if isinstance(result, dict)
        else {"success": False, "error": "抓取返回异常结构"}
    )


def create_job(
    homepage_url: str,
    *,
    min_body_notes: int = DEFAULT_MIN_BODY,
    max_urls: int = DEFAULT_MAX_URLS,
    max_deep_reads: int = DEFAULT_MAX_DEEP,
    scroll_rounds: int = DEFAULT_SCROLL,
) -> CreatorReferenceJob:
    canon, creator_id = parse_homepage_url(homepage_url)
    now = _utc_now()
    job = CreatorReferenceJob(
        job_id=new_id(),
        status="queued",
        homepage_url=canon,
        creator_id=creator_id,
        created_at=now,
        updated_at=now,
        min_body_notes=max(1, min(int(min_body_notes), 20)),
        scroll_rounds=max(1, min(int(scroll_rounds), 8)),
        collection=CollectionEvidence(
            max_urls=int(max_urls),
            max_deep_reads=int(max_deep_reads),
        ),
    )
    save_job(job)
    task = asyncio.create_task(_execute_job(job.job_id), name=f"cref-{job.job_id}")
    _background[job.job_id] = task
    task.add_done_callback(lambda _t, jid=job.job_id: _background.pop(jid, None))
    return job


def interrupt_job(job_id: str, *, reason: str = "任务已取消") -> Optional[CreatorReferenceJob]:
    job = load_job(job_id)
    if job is None:
        return None
    task = _background.get(job_id)
    if task is not None and not task.done():
        task.cancel()
    if job.status in ("queued", "running"):
        job.status = "interrupted"
        job.error = reason
        job.updated_at = _utc_now()
        save_job(job)
    return job


def _patch(job: CreatorReferenceJob, **kwargs) -> CreatorReferenceJob:
    data = job.model_dump(mode="json")
    data.update(kwargs)
    data["updated_at"] = _utc_now()
    rec = CreatorReferenceJob.model_validate(data)
    save_job(rec)
    return rec


def _min_body(job: CreatorReferenceJob) -> int:
    try:
        return max(1, min(int(job.min_body_notes or DEFAULT_MIN_BODY), 20))
    except (TypeError, ValueError):
        return DEFAULT_MIN_BODY


async def _execute_job(
    job_id: str,
    *,
    homepage_fn: HomepageFn | None = None,
    fetch_fn: FetchFn | None = None,
) -> None:
    homepage_fn = homepage_fn or recall_homepage_notes
    fetch_fn = fetch_fn or fetch_note_via_playwright
    job = load_job(job_id)
    if job is None:
        return
    job = _patch(job, status="running")
    try:
        dumped = job.model_dump(mode="json")
        home = await homepage_fn(
            job.homepage_url,
            scroll_rounds=int(dumped.get("scroll_rounds") or DEFAULT_SCROLL),
            max_urls=int(job.collection.max_urls or DEFAULT_MAX_URLS),
        )
        visit = home.get("homepage_visit") or "failed"
        listing = home.get("list_extract") or "not_attempted"
        notes = home.get("notes") or []
        coll = job.collection.model_copy(
            update={
                "homepage_visit": visit,
                "list_extract": listing,
                "urls_extracted": len(notes),
                "scroll_rounds_used": int(home.get("scroll_rounds_used") or 0),
                "sample_source": "homepage_list",
                "max_urls": job.collection.max_urls or DEFAULT_MAX_URLS,
                "max_deep_reads": job.collection.max_deep_reads or DEFAULT_MAX_DEEP,
            }
        )
        job = _patch(
            job,
            homepage_visit=visit,
            list_extract=listing,
            creator_name=home.get("creator_name") or job.creator_name,
            creator_id=home.get("creator_id") or job.creator_id,
            error=home.get("error"),
            collection=coll,
        )
        if visit in ("login_wall", "unreachable", "failed"):
            _patch(job, status="failed", error=home.get("error") or "主页采集失败")
            return
        if listing != "extracted" or not notes:
            _patch(
                job,
                status="awaiting_url_supplement",
                error=home.get("error") or "主页列表为空，请补笔记 URL",
            )
            return
        await _deep_read_and_maybe_analyze(
            job.job_id,
            extra_notes=notes,
            source="homepage_list",
            fetch_fn=fetch_fn,
        )
    except asyncio.CancelledError:
        cur = load_job(job_id)
        if cur and cur.status == "running":
            _patch(cur, status="interrupted", error="任务已取消")
        raise
    except Exception as e:
        cur = load_job(job_id)
        if cur:
            _patch(cur, status="failed", error=str(e))


async def _deep_read_and_maybe_analyze(
    job_id: str,
    *,
    extra_notes: List[dict],
    source: str,
    fetch_fn: FetchFn,
) -> None:
    job = load_job(job_id)
    if job is None:
        return
    existing_ids = {s.note_id for s in job.samples}
    max_deep = int(job.collection.max_deep_reads or DEFAULT_MAX_DEEP)
    pending = []
    for n in extra_notes:
        nid = n.get("note_id") or extract_note_id(n.get("url") or "")
        url = n.get("url")
        if not nid or not url or nid in existing_ids:
            continue
        pending.append({"note_id": nid, "url": url})
        existing_ids.add(nid)
        # 补样按本轮新增条数封顶，避免首页已用尽 max_deep 后无法再补。
        if len(pending) >= max_deep:
            break

    samples = list(job.samples)
    body_ok = job.collection.body_ok
    body_fail = job.collection.body_fail
    comments_ok = job.collection.comments_ok
    comments_fail = job.collection.comments_fail
    verified = job.collection.author_verified_count
    unverified = job.collection.author_unverified_count
    creator_name = job.creator_name

    # ── 采集限流保护 ─────────────────────────────────────────────
    # 复用既有风控判定 + 每篇独立 context + 5s 间隔（实测有效配置）。
    # 触发风控 / 连续失败 / 墙钟触顶时**立即停止剩余采集**，
    # 交由尾部既有逻辑落到 `awaiting_url_supplement`（走已有补样流程），
    # **不新增任务状态**，也不把失败伪装成"采集完成"。
    t0 = time.monotonic()
    consec_fail = 0
    stop_reason: Optional[str] = None
    stop_detail = ""

    for idx, item in enumerate(pending):
        # 请求间隔：每篇之间留 5s（首篇不等待）
        if idx > 0:
            await asyncio.sleep(CREF_FETCH_GAP_SEC)

        # 整体墙钟预算：不足下一篇的最小耗时就不再启动
        if time.monotonic() - t0 > CREF_TOTAL_WALL_SEC:
            stop_reason = "wall_budget"
            stop_detail = f"达到整轮墙钟预算 {int(CREF_TOTAL_WALL_SEC)}s，剩余 {len(pending) - idx} 篇未采集"
            break

        detail = await _fetch_with_timeout(
            fetch_fn, item["url"], timeout_sec=CREF_NOTE_TIMEOUT_SEC
        )
        ok = bool(detail.get("success")) and _usable_note_body(
            str(detail.get("title") or ""),
            str(detail.get("content") or ""),
        )
        err_text = str(detail.get("error") or "")

        # 风控 / 限流命中 → 立刻停止剩余采集（同一 session 后续请求会连坐失败）
        if _is_risk_control(err_text):
            stop_reason = "risk_control"
            stop_detail = f"命中平台风控，已停止剩余采集（{len(pending) - idx - 1} 篇未采集）：{err_text[:160]}"
            consec_fail = CREF_CONSEC_FAIL_LIMIT
            break

        author = detail.get("author")
        is_v = _author_verified(author, creator_name)
        comments = []
        c_ok = False
        if ok:
            try:
                comments = await asyncio.wait_for(
                    try_fetch_comments(item["url"]),
                    timeout=CREF_COMMENT_TIMEOUT_SEC,
                )
            except asyncio.TimeoutError:
                comments = []
            except Exception:
                comments = []
            c_ok = bool(comments)
            try:
                bundle = upsert_from_fetch(
                    url=detail.get("url") or item["url"],
                    title=detail.get("title") or "",
                    raw_content=detail.get("content") or "",
                    likes=int(detail.get("likes") or 0),
                    collects=int(detail.get("collects") or 0),
                    comments_count=int(detail.get("comments_count") or 0),
                    author=author,
                    comments=comments or None,
                    note_id=item["note_id"],
                )
                if comments:
                    try:
                        snap = analyze_comments(
                            comments, note_title=detail.get("title") or ""
                        )
                        write_comment_snapshot(bundle.note_id, snap)
                    except Exception:
                        c_ok = False
            except Exception:
                ok = False
        if ok:
            body_ok += 1
        else:
            body_fail += 1
        if c_ok:
            comments_ok += 1
        else:
            comments_fail += 1
        if is_v:
            verified += 1
        else:
            unverified += 1
        samples.append(
            CreatorSampleRef(
                note_id=item["note_id"],
                url=item["url"],
                title=(detail.get("title") or "") if ok else "",
                author=author,
                publish_time=detail.get("publish_time"),
                source=source,  # type: ignore[arg-type]
                author_verified=is_v,
                body_ok=ok,
                comments_ok=c_ok,
                usable_as_strong_evidence=ok and is_v,
            )
        )

        # 连续失败熔断：连续 N 篇拿不到正文 → 判定被限流，停止剩余采集。
        # 与实验脚本 exp_collect_reference_notes.py 的 CONSEC_FAIL_LIMIT 一致。
        if ok:
            consec_fail = 0
        else:
            consec_fail += 1
            if consec_fail >= CREF_CONSEC_FAIL_LIMIT:
                stop_reason = "consecutive_fail"
                stop_detail = (
                    f"连续 {consec_fail} 篇抓取失败，判定被限流，已停止剩余采集"
                    f"（剩余 {len(pending) - idx - 1} 篇未采集）"
                )
                break

    src_kinds = {s.source for s in samples}
    sample_source = "mixed" if src_kinds == {"homepage_list", "user_supplement"} else (
        "user_supplement" if src_kinds == {"user_supplement"} else "homepage_list"
    )
    coverage = (
        f"正文成功 {body_ok}，失败 {body_fail}；评论有文本 {comments_ok}。"
        " Playwright 详情默认无评论文本。"
    )
    if stop_reason:
        # 截断必须**如实记录**，不能让档案看起来像"完整采集"。
        coverage += f" ⚠️ 采集被提前停止（{stop_reason}）：{stop_detail}"
    coll = job.collection.model_copy(
        update={
            "body_ok": body_ok,
            "body_fail": body_fail,
            "comments_ok": comments_ok,
            "comments_fail": comments_fail,
            "author_verified_count": verified,
            "author_unverified_count": unverified,
            "sample_source": sample_source,
            "coverage_notes": coverage,
        }
    )
    job = _patch(job, samples=samples, collection=coll, creator_name=creator_name)

    # 触发限流保护 → 走**既有**补样流程（awaiting_url_supplement），
    # 不新增任务状态，也不把失败伪装成"采集完成"。
    if stop_reason:
        _patch(
            job,
            status="awaiting_url_supplement",
            error=(
                f"{stop_detail}。"
                "可稍后重试，或粘贴该账号下的笔记 URL 补样。"
            ),
        )
        return

    min_body = _min_body(job)
    if body_ok < min_body:
        _patch(
            job,
            status="awaiting_url_supplement",
            error=f"正文可用样本 {body_ok} < 阈值 {min_body}，请补笔记 URL 或强制分析（低置信）",
        )
        return
    await _run_analyst(job.job_id)


async def _run_analyst(job_id: str) -> None:
    job = load_job(job_id)
    if job is None:
        return
    from app.services.note_bundle_store import load_bundle

    bodies = {}
    for s in job.samples:
        if not s.body_ok:
            continue
        b = load_bundle(s.note_id)
        if b:
            bodies[s.note_id] = b.raw_content or ""
    pid = job.confirmed_profile_id or new_id()
    profile = build_profile(
        profile_id=pid,
        homepage_url=job.homepage_url,
        creator_id=job.creator_id,
        creator_name=job.creator_name,
        samples=job.samples,
        collection=job.collection,
        bodies=bodies,
        profile_name=(job.creator_name or "") + " 参考卡" if job.creator_name else "",
    )
    _patch(
        job,
        status="awaiting_confirmation",
        draft_profile=profile,
        error=None,
    )


def supplement_urls(
    job_id: str,
    note_urls: List[str],
    *,
    force_analyze: bool = False,
) -> CreatorReferenceJob:
    job = load_job(job_id)
    if job is None:
        raise FileNotFoundError(job_id)
    if job.status not in ("awaiting_url_supplement", "awaiting_confirmation", "failed"):
        raise ValueError(f"当前状态 {job.status} 不能补 URL")
    parsed = []
    errors = []
    for raw in note_urls:
        try:
            url, nid = parse_note_url(raw)
            parsed.append({"url": url, "note_id": nid})
        except UrlNotAllowed as e:
            errors.append(f"{raw}: {e}")
    if not parsed and not force_analyze:
        raise ValueError("没有合法笔记 URL。" + (" " + "; ".join(errors) if errors else ""))
    job = _patch(job, status="running", error="; ".join(errors) if errors else None)

    async def _go():
        if parsed:
            await _deep_read_and_maybe_analyze(
                job_id,
                extra_notes=parsed,
                source="user_supplement",
                fetch_fn=fetch_note_via_playwright,
            )
        cur = load_job(job_id)
        if (
            force_analyze
            and cur
            and cur.status in ("running", "awaiting_url_supplement")
        ):
            await _run_analyst(job_id)

    task = asyncio.create_task(_go(), name=f"cref-sup-{job_id}")
    _background[job_id] = task
    task.add_done_callback(lambda _t, jid=job_id: _background.pop(jid, None))
    return load_job(job_id) or job


# 用户可改的策略字段；采集证据 / id / 版本不能从编辑器覆盖。
_USER_EDIT_KEYS = frozenset(
    {
        "profile_name",
        "creator_name",
        "domain",
        "niche",
        "audience",
        "content_types",
        "recurring_topics",
        "research_lens",
        "retrieval_preferences",
        "narrative_patterns",
        "tone_and_style",
        "discussion_signals",
        "anti_copy",
        "overall_confidence",
        "overall_confidence_reason",
        "unknowns",
    }
)


def apply_user_edits(base: dict, patch: Optional[dict]) -> dict:
    out = dict(base or {})
    for key, val in (patch or {}).items():
        if key in _USER_EDIT_KEYS:
            out[key] = val
    return out


def confirm_profile(
    job_id: str,
    *,
    profile_name: Optional[str] = None,
    profile_override: Optional[dict] = None,
) -> CreatorReferenceProfile:
    job = load_job(job_id)
    if job is None:
        raise FileNotFoundError(job_id)
    if job.draft_profile is None:
        raise ValueError("还没有可确认的草稿档案")
    data = apply_user_edits(
        job.draft_profile.model_dump(mode="json"), profile_override
    )
    if profile_name:
        data["profile_name"] = profile_name.strip()
    data["status"] = "confirmed"
    data["confirmed_at"] = _utc_now()
    data["updated_at"] = _utc_now()
    if not data.get("profile_id"):
        data["profile_id"] = new_id()
    profile = CreatorReferenceProfile.model_validate(data)
    profile = save_profile(profile, bump_version=False)
    _patch(
        job,
        status="succeeded",
        confirmed_profile_id=profile.profile_id,
        draft_profile=profile,
    )
    return profile


def update_confirmed_profile(
    profile_id: str,
    patch: dict,
    *,
    profile_name: Optional[str] = None,
) -> CreatorReferenceProfile:
    cur = load_profile(profile_id)
    if cur is None:
        raise FileNotFoundError(profile_id)
    data = apply_user_edits(cur.model_dump(mode="json"), patch)
    if profile_name:
        data["profile_name"] = profile_name.strip()
    data["profile_id"] = profile_id
    data["updated_at"] = _utc_now()
    profile = CreatorReferenceProfile.model_validate(data)
    return save_profile(profile, bump_version=True)


def rename_profile(profile_id: str, profile_name: str) -> CreatorReferenceProfile:
    return update_confirmed_profile(profile_id, {}, profile_name=profile_name)


def startup_interrupt() -> List[str]:
    return mark_stale_jobs_interrupted()
