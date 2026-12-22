"""自有账号 Dataset 构建：独立于 run_agent_pipeline / CreatorReference。"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

from app.models.own_account import (
    AccountPerformanceDataset,
    OwnAccountBuildRequest,
    OwnCommentRecord,
    OwnWorkRecord,
    SourceRunResult,
    SourcedMetric,
)
from app.services.own_account_match import (
    assert_comment_belongs,
    join_public_and_creator,
    summarize_matches,
)
from app.services.module_b_corpus_gate import evaluate_corpus_gate
from app.services.own_account_opencli import (
    OwnAccountOpenCLI,
    creator_list_metrics,
    parse_creator_detail_metrics,
    public_list_metrics,
    utc_now_iso,
)
from app.services.own_account_store import new_id, save_dataset
from app.services.own_account_synthetic import (
    build_synthetic_creator_row,
    synthetic_advanced_metrics,
    synthetic_list_metrics,
)
from app.services.own_account_urls import (
    UrlNotAllowed,
    keep_fetch_note_url,
    parse_homepage_url,
)

KNOWN_LIMITS = [
    "公开 likes 与后台 views 分源存放，不可直接比较。",
    "深读/评论必须使用主页 profile 签名 URL，禁止改写成 explore。",
    "高级后台指标（曝光/CTR/时长/涨粉）可能为 missing/unavailable。",
    "本模块不写入 CreatorMemory / CreatorReferenceProfile。",
]
EXTERNAL_LIMITS = [
    "account_role=external_public：外部测试语料，非登录用户自有作品。",
    "禁止对该账号调用 creator-notes / creator-note-detail。",
    "创作者后台指标均为 SYNTHETIC，不得当作真实表现证据。",
    "经验候选只能引用真实正文与可归属评论。",
]

# 只采纯文字作品时，主页拉取窗口相对 max_notes 的放大倍数。
# 实测（谈亦默 5fd21d45000000000101fcb4）：前 30 条里 normal 仅 9 篇（30%），
# 前 60 条里 normal 15 篇（25%），故按 4 倍窗口拉取并本地筛选。
_TEXT_ONLY_FETCH_FACTOR = 4


def _comment_text(row: Dict[str, Any]) -> str:
    for k in ("text", "content", "comment", "desc"):
        v = row.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


async def build_dataset(
    req: OwnAccountBuildRequest,
    *,
    client: Optional[OwnAccountOpenCLI] = None,
    pause_sec: float = 3.0,
) -> AccountPerformanceDataset:
    """构建并落盘 Dataset。单篇失败不丢弃其它作品。"""
    return await build_dataset_into(None, req, client=client, pause_sec=pause_sec)


async def build_dataset_into(
    dataset_id: Optional[str],
    req: OwnAccountBuildRequest,
    *,
    client: Optional[OwnAccountOpenCLI] = None,
    pause_sec: float = 3.0,
    run_id: Optional[str] = None,
) -> AccountPerformanceDataset:
    """构建并落盘 Dataset。若传入 dataset_id 则写入已有壳记录。"""
    homepage_canon, user_id = parse_homepage_url(req.homepage_url)
    now = utc_now_iso()
    role = req.account_role or "own"
    is_external = role == "external_public"
    if is_external and req.fetch_creator_detail:
        raise ValueError(
            "external_public 禁止 fetch_creator_detail（不得调用 creator-note-detail）"
        )
    limits = list(KNOWN_LIMITS) + (list(EXTERNAL_LIMITS) if is_external else [])
    # 账号昵称：采集时从作品作者名回填（外部账号也能显示真实昵称，
    # 而不是笼统的"外部测试语料"）。采不到时留空，报告层再按角色降级。
    label = ""
    from app.services.own_account_store import load_dataset

    existing = load_dataset(dataset_id) if dataset_id else None
    if existing is not None:
        ds = existing
        ds.account_user_id = user_id
        ds.account_role = role
        ds.display_label = label or ""
        ds.homepage_url = homepage_canon
        ds.homepage_url_input = req.homepage_url.strip()
        ds.status = "running"
        ds.max_notes = int(req.max_notes)
        ds.comment_limit = int(req.comment_limit)
        ds.known_limits = limits
        ds.works = []
        ds.source_results = []
        ds.match_summary = {}
        ds.corpus_gate = None
        ds.error = None
        ds.updated_at = now
        if not ds.created_at:
            ds.created_at = now
    else:
        ds = AccountPerformanceDataset(
            dataset_id=dataset_id or new_id("ds_"),
            run_id=run_id or new_id("run_"),
            account_user_id=user_id,
            account_role=role,
            display_label=label or "",
            homepage_url=homepage_canon,
            homepage_url_input=req.homepage_url.strip(),
            status="running",
            created_at=now,
            updated_at=now,
            max_notes=int(req.max_notes),
            comment_limit=int(req.comment_limit),
            known_limits=limits,
        )
    save_dataset(ds)

    own = client or OwnAccountOpenCLI()
    owns_client = client is None
    public_rows: List[Dict[str, Any]] = []
    creator_rows: List[Dict[str, Any]] = []
    import time as _time

    wall_t0 = _time.monotonic()
    wall_budget = float(getattr(req, "wall_budget_sec", 900.0) or 900.0)

    def _wall_exceeded() -> bool:
        return (_time.monotonic() - wall_t0) >= wall_budget

    try:
        # whoami（可选，失败不阻断）
        src = SourceRunResult(source="whoami", status="pending", started_at=utc_now_iso())
        try:
            info = await own.whoami()
            ds.whoami = str(info.get("username") or "") or None
            src.status = "success"
            src.item_count = 1
            src.detail = {"username": ds.whoami, "logged_in": info.get("logged_in")}
        except Exception as e:
            src.status = "failed"
            src.error = str(e)
        src.finished_at = utc_now_iso()
        ds.source_results.append(src)
        ds.updated_at = utc_now_iso()
        save_dataset(ds)

        # 公开主页列表
        src = SourceRunResult(
            source="public_homepage", status="pending", started_at=utc_now_iso()
        )
        try:
            # 只采纯文字作品时：主页里图文占比可能很低，需放大拉取窗口再本地筛选，
            # 否则前 N 条几乎全是视频作品，名额被浪费。
            fetch_limit = int(req.max_notes)
            note_type: Optional[str] = None
            if getattr(req, "only_text_notes", False):
                note_type = "normal"
                fetch_limit = max(int(req.max_notes) * _TEXT_ONLY_FETCH_FACTOR, int(req.max_notes))
            public_rows = await own.list_public_notes(
                user_id, limit=fetch_limit, note_type=note_type
            )
            # 规范化保留 profile URL
            normalized: List[Dict[str, Any]] = []
            for row in public_rows:
                url = str(row.get("url") or "")
                try:
                    fetch_url, nid = keep_fetch_note_url(url)
                except UrlNotAllowed:
                    nid = str(row.get("id") or row.get("note_id") or "")
                    fetch_url = url
                if not nid:
                    continue
                item = dict(row)
                item["note_id"] = nid
                item["id"] = nid
                item["url"] = fetch_url
                normalized.append(item)
            public_rows = normalized
            src.status = "success" if public_rows else "partial"
            src.item_count = len(public_rows)
            if not public_rows:
                src.error = "主页未返回公开笔记"
        except Exception as e:
            src.status = "failed"
            src.error = str(e)
        src.finished_at = utc_now_iso()
        ds.source_results.append(src)
        ds.updated_at = utc_now_iso()
        save_dataset(ds)

        if pause_sec > 0:
            await asyncio.sleep(pause_sec)

        # 创作者后台：自有走 OpenCLI；外部强制 SYNTHETIC，禁止 creator-* API
        if is_external:
            src = SourceRunResult(
                source="SYNTHETIC_creator_notes",
                status="pending",
                started_at=utc_now_iso(),
            )
            creator_rows = []
            for prow in public_rows:
                nid = str(prow.get("note_id") or prow.get("id") or "")
                if not nid:
                    continue
                likes = _safe_int(prow.get("likes") if prow.get("likes") is not None else prow.get("liked"))
                creator_rows.append(
                    build_synthetic_creator_row(
                        note_id=nid,
                        title=str(prow.get("title") or "") or None,
                        public_likes=likes,
                    )
                )
            src.status = "success"
            src.item_count = len(creator_rows)
            src.detail = {
                "blocked_apis": ["creator-notes", "creator-note-detail"],
                "fixture": "own_account_synthetic",
            }
            src.finished_at = utc_now_iso()
            ds.source_results.append(src)
        else:
            src = SourceRunResult(
                source="creator_notes", status="pending", started_at=utc_now_iso()
            )
            try:
                creator_rows = await own.list_creator_notes(limit=req.max_notes)
                for row in creator_rows:
                    nid = str(row.get("id") or row.get("note_id") or "")
                    if nid:
                        row["note_id"] = nid
                src.status = "success" if creator_rows else "partial"
                src.item_count = len(creator_rows)
                if not creator_rows:
                    src.error = "创作者后台未返回作品列表"
            except Exception as e:
                src.status = "failed"
                src.error = str(e)
            src.finished_at = utc_now_iso()
            ds.source_results.append(src)

        joined = join_public_and_creator(public_rows, creator_rows)
        # 外部 SYNTHETIC 关联：方法名改写，避免误读为真实后台
        if is_external:
            for j in joined:
                if j.get("match_status") == "MATCHED" and (j.get("creator") or {}).get(
                    "_synthetic"
                ):
                    j["match_method"] = "synthetic_note_id"
        ds.match_summary = summarize_matches(joined)
        ds.updated_at = utc_now_iso()
        save_dataset(ds)

        # 深读范围：优先已匹配且有公开 URL 的作品，其次 PUBLIC_ONLY
        candidates = [
            j
            for j in joined
            if j.get("public") and (j.get("public") or {}).get("url")
        ][: int(req.max_notes)]

        body_src = SourceRunResult(
            source="public_note_body",
            status="skipped" if not req.fetch_body else "pending",
            started_at=utc_now_iso(),
        )
        comment_src = SourceRunResult(
            source="public_note_comments",
            status="skipped" if not req.fetch_comments else "pending",
            started_at=utc_now_iso(),
        )
        body_ok = 0
        comment_ok = 0

        works: List[OwnWorkRecord] = []
        for idx, row in enumerate(candidates):
            nid = str(row["note_id"])
            pub = row.get("public") or {}
            cre = row.get("creator")
            read_at = utc_now_iso()
            public_url = str(pub.get("url") or "") or None
            work = OwnWorkRecord(
                note_id=nid,
                public_url=public_url,
                title=(pub.get("title") or (cre or {}).get("title") or None) or None,
                published_at=(cre or {}).get("date") or None,
                content_type=(
                    "图文" if str(pub.get("type") or "").strip().lower() == "normal"
                    else ("视频" if str(pub.get("type") or "").strip().lower() == "video"
                          else None)
                ),
                match_status=row.get("match_status") or "UNMATCHED",
                match_method=row.get("match_method"),
                sources_seen=[],
            )
            if pub:
                work.sources_seen.append("public_homepage")
                work.metrics.extend(
                    SourcedMetric.model_validate(m)
                    for m in public_list_metrics(pub, read_at=read_at)
                )
            if cre:
                if is_external or cre.get("_synthetic"):
                    work.sources_seen.append("SYNTHETIC")
                    work.metrics.extend(
                        SourcedMetric.model_validate(m)
                        for m in synthetic_list_metrics(cre, read_at=read_at)
                    )
                    work.metrics.extend(
                        SourcedMetric.model_validate(m)
                        for m in synthetic_advanced_metrics(nid, read_at=read_at)
                    )
                    work.limitations.append(
                        "含 SYNTHETIC 后台指标，不可当作真实创作者中心数据"
                    )
                    # 不把 SYNTHETIC-日期写入 published_at 冒充真实发布时间
                else:
                    work.sources_seen.append("creator_notes")
                    work.metrics.extend(
                        SourcedMetric.model_validate(m)
                        for m in creator_list_metrics(cre, read_at=read_at)
                    )
                    if cre.get("date") and not work.published_at:
                        work.published_at = str(cre.get("date"))

            # 作者名 / 账号昵称：主页列表不返回昵称，只有单篇笔记接口才有。
            # 每篇取一次作者名：作品记录用 works[].author（报告层据此回落账号名），
            # 第一篇顺带回填 dataset.display_label（真实昵称，而非角色标签）。
            # 取不到不影响后续采集（失败返回空串）。
            if public_url and not work.author:
                author = await own.fetch_note_author(public_url)
                if author:
                    work.author = author
                    if not label:
                        label = author
                        ds.display_label = author
                        ds.updated_at = utc_now_iso()
                        save_dataset(ds)

            # 正文
            if req.fetch_body and public_url:
                if _wall_exceeded():
                    work.body_status = "skipped"
                    work.body_error = "wall_budget_exceeded"
                    work.limitations.append("墙钟预算耗尽，跳过后续深读")
                    works.append(work)
                    ds.works = works
                    save_dataset(ds)
                    break
                if idx > 0 and pause_sec > 0:
                    await asyncio.sleep(pause_sec)
                detail = await own.fetch_note(public_url)
                work.body_fetched_at = utc_now_iso()
                if detail.get("success"):
                    work.body_status = "success"
                    work.content = str(detail.get("content") or "") or None
                    if detail.get("title"):
                        work.title = str(detail.get("title")) or work.title
                    work.author = detail.get("author")
                    work.sources_seen.append("opencli_note")
                    body_ok += 1
                    # 公开详情互动另源记录
                    for name, key in (
                        ("likes", "likes"),
                        ("collects", "collects"),
                        ("comments", "comments"),
                    ):
                        work.metrics.append(
                            SourcedMetric.model_validate(
                                {
                                    "name": name,
                                    "value": float(detail[key])
                                    if detail.get(key) is not None
                                    else None,
                                    "value_raw": None
                                    if detail.get(key) is None
                                    else str(detail.get(key)),
                                    "source": "opencli_note",
                                    "read_at": work.body_fetched_at,
                                    "presence": "present"
                                    if detail.get(key) is not None
                                    else "missing",
                                }
                            )
                        )
                else:
                    work.body_status = "failed"
                    work.body_error = detail.get("error") or "note_fetch_failed"
                    work.limitations.append("正文读取失败")
            elif not req.fetch_body:
                work.body_status = "skipped"
            else:
                work.body_status = "failed"
                work.body_error = "missing_public_url"

            # 评论
            if req.fetch_comments and public_url and req.comment_limit > 0:
                if pause_sec > 0:
                    await asyncio.sleep(pause_sec)
                cres = await own.fetch_comments(public_url, limit=req.comment_limit)
                work.comments_fetched_at = utc_now_iso()
                if cres.get("success"):
                    kept: List[OwnCommentRecord] = []
                    for c in cres.get("comments") or []:
                        ok, reason = assert_comment_belongs(
                            requested_note_id=nid, comment=c
                        )
                        text = _comment_text(c)
                        if not text:
                            continue
                        kept.append(
                            OwnCommentRecord(
                                note_id=nid,
                                comment_id=str(c.get("id") or c.get("comment_id") or "")
                                or None,
                                author=str(c.get("author") or "") or None,
                                author_id=str(c.get("userId") or c.get("user_id") or "")
                                or None,
                                text=text,
                                likes=_safe_int(c.get("likes")),
                                time_text=str(c.get("time") or "") or None,
                                is_reply=bool(c.get("is_reply")),
                                source="opencli_comments",
                                fetched_at=work.comments_fetched_at or "",
                                attribution_ok=ok,
                                attribution_notes=reason if ok else reason,
                            )
                        )
                    # 归属失败的不进入确定性证据
                    work.comments = [c for c in kept if c.attribution_ok]
                    rejected = sum(1 for c in kept if not c.attribution_ok)
                    work.comments_count_fetched = len(work.comments)
                    work.comments_status = "success"
                    work.sources_seen.append("opencli_comments")
                    comment_ok += 1
                    if rejected:
                        work.limitations.append(
                            f"丢弃归属失败评论 {rejected} 条"
                        )
                else:
                    work.comments_status = "failed"
                    work.comments_error = cres.get("error") or "comments_fetch_failed"
                    work.limitations.append("评论读取失败；其它字段保留")
            elif not req.fetch_comments or req.comment_limit <= 0:
                work.comments_status = "skipped"
            else:
                work.comments_status = "failed"
                work.comments_error = "missing_public_url"

            # 可选单篇后台详情（仅自有；外部已在请求层禁止）
            if req.fetch_creator_detail and cre and not is_external:
                if pause_sec > 0:
                    await asyncio.sleep(pause_sec)
                det = await own.creator_note_detail(nid)
                if det.get("success"):
                    meta, mets = parse_creator_detail_metrics(
                        det.get("rows") or [], read_at=utc_now_iso()
                    )
                    if meta.get("title") and not work.title:
                        work.title = str(meta.get("title"))
                    if meta.get("published_at"):
                        work.published_at = str(meta.get("published_at"))
                    work.metrics.extend(SourcedMetric.model_validate(m) for m in mets)
                    work.sources_seen.append("creator_note_detail")

            works.append(work)
            # 增量落盘：部分失败也不丢
            ds.works = works
            ds.updated_at = utc_now_iso()
            save_dataset(ds)

        # CREATOR_ONLY / 无 URL 的也写入摘要行
        seen_ids = {w.note_id for w in works}
        for row in joined:
            nid = str(row["note_id"])
            if nid in seen_ids:
                continue
            cre = row.get("creator")
            pub = row.get("public")
            read_at = utc_now_iso()
            work = OwnWorkRecord(
                note_id=nid,
                public_url=(pub or {}).get("url") if pub else None,
                title=(pub or cre or {}).get("title") if (pub or cre) else None,
                published_at=(cre or {}).get("date") if cre else None,
                match_status=row.get("match_status") or "UNMATCHED",
                match_method=row.get("match_method"),
                body_status="skipped",
                comments_status="skipped",
                sources_seen=[],
                limitations=["未纳入正文/评论深读范围或缺少公开 URL"],
            )
            if pub:
                work.sources_seen.append("public_homepage")
                work.metrics.extend(
                    SourcedMetric.model_validate(m)
                    for m in public_list_metrics(pub, read_at=read_at)
                )
            if cre:
                if is_external or cre.get("_synthetic"):
                    work.sources_seen.append("SYNTHETIC")
                    work.metrics.extend(
                        SourcedMetric.model_validate(m)
                        for m in synthetic_list_metrics(cre, read_at=read_at)
                    )
                else:
                    work.sources_seen.append("creator_notes")
                    work.metrics.extend(
                        SourcedMetric.model_validate(m)
                        for m in creator_list_metrics(cre, read_at=read_at)
                    )
            works.append(work)

        ds.works = works
        if req.fetch_body:
            body_src.status = "success" if body_ok else "failed"
            body_src.item_count = body_ok
            if body_ok == 0 and candidates:
                body_src.error = "全部正文读取失败"
            elif body_ok < len(candidates):
                body_src.status = "partial"
        body_src.finished_at = utc_now_iso()
        ds.source_results.append(body_src)

        if req.fetch_comments:
            comment_src.status = "success" if comment_ok else "failed"
            comment_src.item_count = comment_ok
            if comment_ok == 0 and candidates and req.comment_limit > 0:
                comment_src.error = "全部评论读取失败"
            elif comment_ok < len(candidates):
                comment_src.status = "partial"
        comment_src.finished_at = utc_now_iso()
        ds.source_results.append(comment_src)

        # 语料门禁（跨作品门槛）
        ds.corpus_gate = evaluate_corpus_gate(ds)

        # 总状态
        if not works:
            ds.status = "failed"
            ds.error = "未得到任何作品记录"
        elif any(
            w.body_status == "failed" or w.comments_status == "failed" for w in works
        ):
            ds.status = "partial"
        else:
            ds.status = "completed"
        ds.updated_at = utc_now_iso()
        return save_dataset(ds)
    except UrlNotAllowed:
        raise
    except Exception as e:
        ds.status = "failed"
        ds.error = str(e)
        ds.updated_at = utc_now_iso()
        save_dataset(ds)
        raise
    finally:
        if owns_client:
            await own.aclose()


def _safe_int(v: Any) -> Optional[int]:
    if v is None or v == "":
        return None
    try:
        return int(float(str(v).replace(",", "")))
    except Exception:
        return None
