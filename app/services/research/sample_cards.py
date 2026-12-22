"""
摸底阅读卡：正文摘录 + 已有评论原话 + 现成 comment_snapshot。
评论 LLM 复用 comment_analyzer，不另造分析。
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.models.schemas import CommentAnalysisSnapshot, NoteBundle
from app.services.note_bundle_store import extract_note_id, load_bundle, write_comment_snapshot
from app.services.research.handoff_store import stable_item_id

logger = logging.getLogger(__name__)

# ── 评论快照补跑上限（阶段六 A6-11 统一）────────────────────────────────
#
# 此前三处各自硬编码，且与评论采集预算脱节：
#   · sample_cards.enrich_comment_snapshots_for_items 默认 4
#   · material_chat_service 调用点写死 max_analyze=4
#   · routes_research_session.sync_run_materials 写死 max_analyze=4
#   · writing_ammo.MAX_ON_DEMAND_ANALYZE = 3
#
# 结果：评论采集已经能拿到 20 篇（budget.max_comment_reads=20，
# 每篇 100 条），但**只有 4 篇会被 LLM 分析**，
# 其余 16 篇的 comments_raw 进不了 comment_snapshot，
# Writer 只能看到原话、看不到「讨论主题 / 共识 / 分歧 / 雷点 / 金句」。
#
# 现在统一为 **COMMENT_ANALYZE_MAX = 20**，与入选硬上限
# （MAX_SELECTION_CAP）和评论采集预算对齐：
#   采集多少篇 → 分析多少篇 → Writer 拿得到多少篇的评论洞察。
#
# 注意：分析是 LLM 调用且**并发 4**（见下方 ThreadPoolExecutor），
# 20 篇约 5 批。这是本轮唯一新增的成本项，
# 若需更短可下调本常量（不影响采集）。
COMMENT_ANALYZE_MAX = 20

_ORDINAL_RE = re.compile(r"^(?:#|第)?\s*(\d+)\s*(?:篇|条|个|款)?$")


def _clip(text: str, n: int = 280) -> str:
    s = " ".join(str(text or "").split())
    if len(s) <= n:
        return s
    return s[: n - 1] + "…"


def _engagement(item: Dict[str, Any], bundle: Optional[NoteBundle]) -> int:
    if bundle and bundle.meta_metrics:
        m = bundle.meta_metrics
        return int(m.likes or 0) + int(m.collects or 0) + int(m.comments or 0)
    return (
        int(item.get("likes") or 0)
        + int(item.get("favorites") or 0)
        + int(item.get("comments") or 0)
    )


def resolve_bundle_id(item: Dict[str, Any], fallback_id: str = "") -> str:
    """兼容 note_id / URL explore id；优先返回磁盘上能 load 到的 id。"""
    candidates: List[str] = []
    for raw in (
        fallback_id,
        item.get("_note_id"),
        item.get("note_id"),
        item.get("url"),
    ):
        s = str(raw or "").strip()
        if not s:
            continue
        if s not in candidates:
            candidates.append(s)
        extracted = extract_note_id(s, fallback="")
        if extracted and extracted not in ("", "unknown") and extracted not in candidates:
            candidates.append(extracted)
    for cid in candidates:
        if "#" in cid:
            continue
        if load_bundle(cid) is not None:
            return cid
    for cid in candidates:
        if cid and "#" not in cid and cid not in ("", "unknown"):
            return cid
    return str(fallback_id or "").strip()


def format_snapshot_line(snap: Optional[CommentAnalysisSnapshot]) -> str:
    if snap is None:
        return ""
    bits = []
    trend = str(snap.sentiment_trend or "").strip()
    consensus = str(snap.consensus or "").strip()
    controversy = str(snap.controversy or "").strip()
    if trend and "无有效信息" not in trend:
        bits.append("氛围：" + _clip(trend, 80))
    if consensus and "无有效信息" not in consensus:
        bits.append("共识：" + _clip(consensus, 80))
    if controversy and "无有效信息" not in controversy:
        bits.append("争议：" + _clip(controversy, 80))
    quotes = [str(q).strip() for q in (snap.golden_quotes or []) if str(q).strip()]
    if quotes:
        bits.append("金句：「" + "」「".join(_clip(q, 60) for q in quotes[:2]) + "」")
    return "；".join(bits)


def _snap_field_ok(text: str) -> bool:
    s = str(text or "").strip()
    return bool(s) and "无有效信息" not in s


def build_creation_hint(
    *,
    bundle: Optional[NoteBundle],
    has_comment_raw: bool,
) -> str:
    """规则一句创作参考；无评论原文 ≠ 创作价值低。"""
    snap = bundle.comment_snapshot if bundle else None
    if snap is not None:
        if _snap_field_ok(snap.controversy):
            return "可作为观点对照的参考。"
        if _snap_field_ok(snap.consensus):
            return "可参考受众认同的切入方式。"
    if has_comment_raw:
        return "可观察已采集评论中的具体反馈。"
    return "评论依据暂缺，可先参考正文内容和表达角度。"


def build_reading_card_dict(
    *,
    index: int,
    note_id: str,
    item: Dict[str, Any],
    bundle: Optional[NoteBundle] = None,
) -> Dict[str, Any]:
    """侧栏/API 用结构化阅读卡（只读组装，不触发 LLM）。"""
    title = str((bundle.title if bundle else "") or item.get("title") or "无标题")
    author = str((bundle.author if bundle else "") or item.get("author") or "")
    likes = int(item.get("likes") or (bundle.meta_metrics.likes if bundle else 0) or 0)
    fav = int(item.get("favorites") or (bundle.meta_metrics.collects if bundle else 0) or 0)
    comments_n = int(
        item.get("comments") or (bundle.meta_metrics.comments if bundle else 0) or 0
    )
    body = str((bundle.raw_content if bundle else "") or item.get("content") or "")
    raw_comments = [
        str(c).strip()
        for c in list((bundle.comments_raw if bundle else []) or [])
        if str(c).strip()
    ]
    quotes = [_clip(c, 70) for c in raw_comments[:3]]
    snap_line = format_snapshot_line(bundle.comment_snapshot if bundle else None)
    has_raw = bool(raw_comments)
    if snap_line:
        audience_line = snap_line
    elif has_raw:
        audience_line = "已有评论摘录，快照未出"
    else:
        audience_line = f"评论 {comments_n} · 当前未获取评论原文"
    display_id = (bundle.note_id if bundle else "") or note_id
    return {
        "note_id": display_id,
        "index": int(index),
        "title": title,
        "author": author,
        "likes": likes,
        "favorites": fav,
        "comments": comments_n,
        "url": str((bundle.url if bundle else "") or item.get("url") or "") or None,
        "body_excerpt": _clip(body, 220) or "",
        "comment_quotes": quotes,
        "comments_missing_raw": not has_raw,
        "audience_line": audience_line,
        "creation_hint": build_creation_hint(bundle=bundle, has_comment_raw=has_raw),
    }


def build_reading_cards_for_run(run_id: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """按 run 完整 items 组装阅读卡；只读落盘，不 enrich。"""
    from app.services.research.handoff_store import _load_run_items_indexed

    rid = str(run_id or "").strip()
    if not rid:
        return [], "run_id required"
    rows, err = _load_run_items_indexed(rid)
    if err:
        return [], err
    cards: List[Dict[str, Any]] = []
    for i, row in enumerate(rows, start=1):
        fallback = str(row.get("_note_id") or "").strip()
        nid = resolve_bundle_id(row, fallback)
        bundle = load_bundle(nid) if nid else None
        cards.append(
            build_reading_card_dict(
                index=i,
                note_id=nid or fallback or f"{rid}#{i - 1}",
                item=row,
                bundle=bundle,
            )
        )
    return cards, None


def build_reading_cards_for_runs(run_ids: Sequence[str]) -> List[Dict[str, Any]]:
    """多 run 合并；按 run 顺序拼接，index 全局递增。"""
    out: List[Dict[str, Any]] = []
    seen: set = set()
    idx = 1
    for rid in run_ids:
        cards, err = build_reading_cards_for_run(str(rid).strip())
        if err:
            continue
        for card in cards:
            nid = str(card.get("note_id") or "").strip()
            if nid and nid in seen:
                continue
            if nid:
                seen.add(nid)
            card = dict(card)
            card["index"] = idx
            idx += 1
            out.append(card)
    return out


def format_sample_card(
    *,
    index: int,
    note_id: str,
    item: Dict[str, Any],
    bundle: Optional[NoteBundle] = None,
) -> str:
    title = str((bundle.title if bundle else "") or item.get("title") or "无标题")
    author = str((bundle.author if bundle else "") or item.get("author") or "")
    likes = int(item.get("likes") or (bundle.meta_metrics.likes if bundle else 0) or 0)
    fav = int(item.get("favorites") or (bundle.meta_metrics.collects if bundle else 0) or 0)
    comments_n = int(item.get("comments") or (bundle.meta_metrics.comments if bundle else 0) or 0)
    body = str((bundle.raw_content if bundle else "") or item.get("content") or "")
    raw_comments = list((bundle.comments_raw if bundle else []) or [])
    quote_bits = [_clip(c, 70) for c in raw_comments[:4] if str(c).strip()]
    snap_line = format_snapshot_line(bundle.comment_snapshot if bundle else None)
    display_id = (bundle.note_id if bundle else "") or note_id

    lines = [
        f"[#{index} | note_id: {display_id}] {title}",
        f"   作者：{author or '未知'} · 赞 {likes} · 藏 {fav} · 评 {comments_n}",
        f"   正文摘要：{_clip(body, 280) or '（无正文）'}",
    ]
    if quote_bits:
        lines.append("   评论原话：" + " / ".join(quote_bits))
    if snap_line:
        lines.append("   评论风向：" + snap_line)
    elif raw_comments:
        lines.append("   评论风向：（已有原话，快照未出）")
    else:
        lines.append(f"   评论风向：（评论 {comments_n} · 当前未获取评论原文）")
    return "\n".join(lines)


def mentioned_sample_indices(user_message: str) -> List[int]:
    """从「第2条/第3篇」解析 1-based 序号。"""
    found = re.findall(r"第\s*(\d+)\s*[条篇个款]", user_message or "")
    out: List[int] = []
    for x in found:
        n = int(x)
        if n >= 1 and n not in out:
            out.append(n)
    return out


def normalize_kept_sample_note_ids(
    raw_ids: Sequence[Any],
    *,
    ordered_note_ids: Sequence[str],
    titles_by_id: Optional[Dict[str, str]] = None,
) -> List[str]:
    """把「2 / #3 / 第1篇 / 标题片段」收成真实 note_id。"""
    ordered = [str(x).strip() for x in ordered_note_ids if str(x).strip()]
    titles = titles_by_id or {}
    known = set(ordered) | set(titles.keys())
    out: List[str] = []
    seen = set()
    for raw in raw_ids or []:
        s = str(raw or "").strip()
        if not s:
            continue
        mapped = None
        if s in known:
            mapped = s
        if mapped is None:
            m = _ORDINAL_RE.match(s)
            if m:
                idx = int(m.group(1))
                if 1 <= idx <= len(ordered):
                    mapped = ordered[idx - 1]
        if mapped is None:
            needle = s.lower()
            for nid, title in titles.items():
                t = str(title or "").strip().lower()
                if not t:
                    continue
                if needle in t or t in needle:
                    mapped = nid
                    break
        if mapped and mapped not in seen:
            seen.add(mapped)
            out.append(mapped)
    return out


def enrich_comment_snapshots_for_items(
    items: Sequence[Dict[str, Any]],
    *,
    max_analyze: int = COMMENT_ANALYZE_MAX,
    analyze_fn=None,
    prioritize_ids: Optional[Sequence[str]] = None,
) -> Dict[str, int]:
    """
    对尚无 snapshot、但已有 comments_raw 的帖并发补跑 comment_analyzer，立刻写盘。
    点名 id 非空时只跑被点名的；否则取互动最高 Top N。

    ``max_analyze`` 默认 ``COMMENT_ANALYZE_MAX``（20，阶段六 A6-11 统一），
    与评论采集预算 / 入选硬上限对齐。
    """
    from app.services.comment.comment_analyzer import analyze_comments

    fn = analyze_fn or analyze_comments
    prefer = {str(x).strip() for x in (prioritize_ids or []) if str(x).strip()}
    ranked: List[Tuple[int, str, NoteBundle]] = []
    seen = set()
    with_comments = 0
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        nid = resolve_bundle_id(item, stable_item_id(item, index=i) or "")
        if not nid or nid in seen:
            continue
        bundle = load_bundle(nid)
        if bundle is None:
            continue
        if bundle.comments_raw:
            with_comments += 1
        if not (bundle.comments_raw or []):
            continue
        if bundle.comment_snapshot is not None:
            continue
        seen.add(nid)
        boost = 1_000_000 if nid in prefer else 0
        ranked.append((_engagement(item, bundle) + boost, nid, bundle))
    if prefer:
        ranked = [row for row in ranked if row[1] in prefer]
    ranked.sort(key=lambda x: x[0], reverse=True)
    cap = max(0, int(max_analyze))
    todo = ranked[:cap]
    logger.info(
        "sample_cards enrich: items=%s with_comments_raw=%s missing_snap=%s will_analyze=%s prefer=%s",
        len(items),
        with_comments,
        len(ranked),
        len(todo),
        bool(prefer),
    )

    analyzed = 0
    failed = 0

    def _run_one(nid: str, bundle: NoteBundle) -> str:
        snap = fn(bundle.comments_raw, note_title=bundle.title or "")
        write_comment_snapshot(nid, snap)
        return nid

    workers = min(4, max(1, len(todo)))
    if todo:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_run_one, nid, bundle) for _score, nid, bundle in todo]
            for fut in as_completed(futs):
                try:
                    fut.result()
                    analyzed += 1
                except Exception:
                    logger.exception("comment_analyzer enrich failed")
                    failed += 1
    skipped = max(0, len(ranked) - analyzed - failed)
    return {
        "candidates": len(ranked),
        "analyzed": analyzed,
        "failed": failed,
        "skipped": skipped,
        "with_comments_raw": with_comments,
    }
