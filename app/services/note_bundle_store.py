"""
情报胶囊 NoteBundle 落盘：一帖一 JSON（data/raw/notes/{note_id}.json）。

旁路沉淀，不参与写稿主链路；评论 LLM 只应读 title + comments_raw。
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union
from urllib.parse import urlparse

from app.models.schemas import (
    CommentAnalysisSnapshot,
    NoteBodyAnalysis,
    NoteBundle,
    NoteMetaMetrics,
)

NOTES_DIR = Path("data/raw/notes")

_TAG_RE = re.compile(r"<[^>]+>")
_NOTE_ID_RE = re.compile(
    r"(?:explore|discovery/item|search_result)/([a-zA-Z0-9]+)",
    re.IGNORECASE,
)


def sanitize_raw_content(text: str) -> str:
    """轻量清洗：去 HTML 标签、反转义实体、归一空白；保留全文语义。"""
    if not text:
        return ""
    s = html.unescape(str(text))
    s = _TAG_RE.sub("", s)
    s = s.replace("\xa0", " ").replace("\u3000", " ")
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def sanitize_title(title: str, raw_content: str) -> str:
    """清洗 Bundle 标题：**剔除被正文顶替的假标题**（阶段六 A6-9 修正）。

    背景（实测全库 755 篇中 3 篇命中）：
    采集侧 ``_fetch_note_detail`` 用 ``page.title()`` 取标题；小红书详情页
    拿不到真标题时，``<title>`` 会落到**正文首行**。于是 Bundle 出现
    ``title == raw_content``（完全相同）的脏数据。

    为什么必须在**写入侧**挡（而不是改采集器）：
    - 采集器改动会牵连正文/标题抽取，风险高；
    - 脏数据的危害只在 ``title`` 字段（正文本身是对的）。

    判定与处置：
    - ``title`` 清洗后为空 → 返回空串；
    - ``title`` 与正文清洗后**完全相同** → 视为「没有真标题」，返回空串；
    - ``title`` 是正文的**前缀**（正文以标题开头，常见于「正文首行即标题」）→
      这是**合法**的（真标题 + 正文重复开头），**保留**；
    - 其余 → 原样返回。

    ⚠ **不做 HTML 反转义**：标题里的 ``&amp;`` 等实体是**字面内容**，
    反转义会把 ``&amp;`` 变成 ``&``，属于**改动标题**（实测会误伤 8 篇）。
    因此本函数只做「相等判定 + strip」，不调用 ``sanitize_raw_content``。
    比较时对两侧都做**轻量归一**（去首尾空白 + 压缩内部空白），
    但**不**反转义、不删标签。

    注意：``title`` 置空**不影响** v7 的正文输入（v7 读 ``raw_content``），
    也不影响 ``has_real_body``（它比对的是 body==title，title 为空时仍按正文判）。
    """
    t = (title or "").strip()
    if not t:
        return ""
    body = (raw_content or "").strip()
    if not body:
        return t

    def _norm(s: str) -> str:
        return re.sub(r"\s+", " ", s).strip()

    # 完全相同 → 假标题（正文顶替），丢弃
    if _norm(t) == _norm(body):
        return ""
    return t


def extract_note_id(url_or_id: Optional[str], *, fallback: str = "") -> str:
    """从笔记 URL 或纯 id 抽出 note_id；失败则用 fallback / hash。"""
    raw = (url_or_id or "").strip()
    if not raw:
        return fallback or "unknown"
    if re.fullmatch(r"[a-zA-Z0-9]{16,}", raw):
        return raw
    m = _NOTE_ID_RE.search(raw)
    if m:
        return m.group(1)
    try:
        path = urlparse(raw).path.strip("/")
        last = path.split("/")[-1] if path else ""
        if re.fullmatch(r"[a-zA-Z0-9]{16,}", last):
            return last
    except Exception:
        pass
    if fallback:
        return fallback
    return str(abs(hash(raw)))


def note_path(note_id: str) -> Path:
    safe = re.sub(r"[^\w\-]", "_", note_id)[:120]
    return NOTES_DIR / f"{safe}.json"


def load_bundle(note_id: str) -> Optional[NoteBundle]:
    path = note_path(note_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return NoteBundle.model_validate(data)
    except Exception:
        return None


def save_bundle(bundle: NoteBundle) -> Path:
    NOTES_DIR.mkdir(parents=True, exist_ok=True)
    path = note_path(bundle.note_id)
    payload = bundle.model_dump(mode="json")
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def has_real_body(bundle: Optional[NoteBundle]) -> bool:
    """该 Bundle 是否含**真实正文**（阶段六 A6-3 正文复用判据）。

    与 v7 的 ``material_gate._is_blank`` 语义保持一致：**仅空白字符**视为无正文。

    注意（阶段六 A6-9 修正）：本函数**不**把纯标签正文（如 ``#龙珠 #卡卡罗特``）
    判为「无真实正文」—— 标签流笔记**算有正文**（内容极少但存在），
    会照常送 v7 判断。（此处曾长期写错为「仅空白/纯标签」，与实现不符。）

    以下**不算**「已有真实正文」（必须重新采集）：
    - ``raw_content`` 为空或只有空白字符
    - 只有互动数据 / 评论，没有正文
    - 正文其实只是标题兜底（正文 == 标题）

    标题兜底的识别：正文清洗后与标题相同 → 视为**无真实正文**
    （阶段五 A3 已确立「Bundle 只写 real_body」的语义，此处做防御性判断）。
    """
    if bundle is None:
        return False
    body = sanitize_raw_content(getattr(bundle, "raw_content", "") or "")
    if not body.strip():
        return False
    title = sanitize_raw_content(getattr(bundle, "title", "") or "")
    # 标题兜底：正文与标题完全一致 → 不算真实正文
    if title and body == title:
        return False
    return True


def load_bundle_real_body(url_or_id: Optional[str]) -> Optional[str]:
    """按 URL / note_id 取 Bundle 中的真实正文（无真实正文返回 None）。

    阶段六 A6-3：正文采集前复用判据的便捷入口。
    """
    nid = extract_note_id(url_or_id, fallback="")
    if not nid or nid == "unknown":
        return None
    try:
        bundle = load_bundle(nid)
    except Exception:
        return None
    if not has_real_body(bundle):
        return None
    return sanitize_raw_content(getattr(bundle, "raw_content", "") or "")


def _normalize_comment_texts(
    comments: Sequence[Union[str, dict]],
    *,
    max_comments: int = 50,
) -> List[str]:
    rows: List[tuple[str, int]] = []
    for item in comments:
        if isinstance(item, str):
            text, likes = item.strip(), 0
        elif isinstance(item, dict):
            text = str(
                item.get("text")
                or item.get("content")
                or item.get("comment")
                or ""
            ).strip()
            try:
                likes = int(item.get("likes") or item.get("like_count") or 0)
            except (TypeError, ValueError):
                likes = 0
        else:
            continue
        if text:
            rows.append((text, likes))
    if any(likes for _, likes in rows):
        rows.sort(key=lambda x: x[1], reverse=True)
    # ⚠️ 这里**不再有硬编码的 50 上限**。
    #
    # 历史：此处曾写死 `min(int(max_comments), 50)`，导致上游
    # `hybrid_comment_fetcher` 明确传入的 `limit_per_note`（= 100）
    # 被静默改写成 50 —— 上游的决定被存储层推翻，采集到的评论白白丢失。
    #
    # ⚠️ 本层**不设业务上限**：存多少条不影响产出（Writer 只读
    # `research_synthesis._MAX_COMMENTS_SHOWN` = 12 条；
    # 送 LLM 的条数另由 `comment_analyzer` 决定）。
    # 存储条数由**采集层**的 `limit_per_note` 单点决定。
    return [t for t, _ in rows[: max(1, int(max_comments))]]


def upsert_from_fetch(
    *,
    url: Optional[str],
    title: str,
    raw_content: str,
    likes: int = 0,
    collects: int = 0,
    comments_count: int = 0,
    author: Optional[str] = None,
    keyword_used: Optional[str] = None,
    comments: Optional[Sequence[Union[str, dict]]] = None,
    note_id: Optional[str] = None,
    max_comments: int = 50,
    keep_existing_snapshot: bool = True,
    metrics_known: Optional[bool] = None,
) -> NoteBundle:
    """
    详情+评论抓完后调用：生成/更新 NoteBundle。
    默认保留已有 comment_snapshot（避免重抓冲掉分析）。

    `metrics_known`（阶段五 A4 新增）：
    - ``True``  → 本次抓取到了三项完整可信的真实互动计数
    - ``False`` → 本次**未**拿到可信计数 → 三项均为未知，**不得**当作真实 0
    - ``None``  → 本次未声明（默认，兼容既有调用）：
      有旧 Bundle → 沿用旧标记与旧数值；无旧 Bundle → 沿用历史行为（None 标记）

    背景：`upsert_from_fetch` 的历史行为是「无条件写入 likes/collects/comments，
    三项缺失时写 0」，会把「未知」伪装成「真实 0」。阶段五 A4 起，采集入口
    必须显式声明本次是否拿到了可信计数。
    """
    nid = extract_note_id(note_id or url, fallback="")
    if not nid or nid == "unknown":
        nid = extract_note_id(url) or str(abs(hash(f"{title}:{url}")))

    existing = load_bundle(nid)
    if metrics_known is None and existing is not None:
        # 未声明且已有 Bundle → 沿用旧标记（不重置历史语义）
        metrics_known = getattr(existing, "metrics_known", None)
    comments_raw = (
        _normalize_comment_texts(comments, max_comments=max_comments)
        if comments is not None
        else (existing.comments_raw if existing else [])
    )
    snapshot = (
        existing.comment_snapshot
        if (keep_existing_snapshot and existing and existing.comment_snapshot)
        else None
    )
    # 正文分析结果一并保留：正文是否变化由 content_fingerprint 判定
    # （指纹不匹配时 is_reusable() 会拒绝复用并触发重算），因此这里保留是安全的。
    body_analysis = existing.body_analysis if existing else None

    # 阶段五 A3：**正文为空时不得清空已有正文**。
    # 背景：`_fetch_note_detail` 现在只把**真实正文**写入 Bundle
    # （标题兜底不再写入，避免 v7 把标题当正文判断）。
    # 若本次抓取没拿到正文（`raw_content` 为空），直接覆盖会抹掉历史已存的正文。
    # 语义：空正文 = 「本次没取到」，不等于「这篇没有正文」。
    cleaned_content = sanitize_raw_content(raw_content)
    if not cleaned_content and existing is not None and existing.raw_content:
        cleaned_content = existing.raw_content

    # 阶段六 A6-9：**先解析** title（保留「本次为空则沿用旧值」的兜底语义），
    # **再**做 sanitize_title（剔除被正文顶替的假标题）。
    # 注意：不能直接 `sanitize_title(title or existing.title or "", ...)` ——
    # 那会把「本次传入空标题」误当成「假标题」而清空旧标题。
    _resolved_title = (title or (existing.title if existing else "") or "").strip()

    bundle = NoteBundle(
        note_id=nid,
        title=sanitize_title(_resolved_title, cleaned_content),
        url=url or (existing.url if existing else None),
        author=author if author is not None else (existing.author if existing else None),
        keyword_used=keyword_used
        if keyword_used is not None
        else (existing.keyword_used if existing else None),
        meta_metrics=NoteMetaMetrics(
            likes=int(likes or 0),
            collects=int(collects or 0),
            comments=int(comments_count or 0),
        ),
        raw_content=cleaned_content,
        comments_raw=comments_raw,
        comment_snapshot=snapshot,
        body_analysis=body_analysis,
        metrics_known=metrics_known,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )
    save_bundle(bundle)
    return bundle


def upsert_body_only(
    *,
    url: Optional[str],
    title: str,
    raw_content: str,
    author: Optional[str] = None,
    keyword_used: Optional[str] = None,
    note_id: Optional[str] = None,
    metrics: Optional[NoteMetaMetrics] = None,
) -> NoteBundle:
    """正文专用写入（body-only）：只更新正文相关字段，绝不触碰评论数据。

    与 upsert_from_fetch 的区别（关键安全约束）：
    - **不写 comments_raw**：已有评论原样保留（body-only 采集不采集评论）。
    - **不写 comment_snapshot / body_analysis**：已有分析结果原样保留。
    - 不做标题/description 兜底伪装正文：调用方需保证 raw_content 为真实正文。

    metrics 参数语义（阶段三第 4 项）：
    ``metrics`` 表示**一组三项完整的互动计数**。只有拿到完整三项时才传入。
    - 传入完整 metrics → 写入三项，并把 metrics_known 置为 True
    - 不传（None）→ 视为「本次未取得互动计数」：
      * 已有 Bundle：原样保留其 meta_metrics 与 metrics_known（不覆盖）
      * 无旧 Bundle：写入模型默认结构并把 metrics_known 置为 False（未知，非真实 0）

    调用方不需要同时传 metrics 和 metrics_known：
    metrics_known 完全由「是否取得完整计数」决定，
    因此不会出现「传了真实计数却标记 False」的矛盾状态。

    metrics_known 语义：
    - 已有 Bundle 且无新计数：原样保留（不重置标记）
    - 已有 Bundle 且有完整新计数：更新三项，标记 True
    - 无旧 Bundle 且无计数：False（三项均未知）
    - 无旧 Bundle 且有完整计数：True
    """
    nid = extract_note_id(note_id or url, fallback="")
    if not nid or nid == "unknown":
        nid = extract_note_id(url) or str(abs(hash(f"{title}:{url}")))

    existing = load_bundle(nid)
    if metrics is not None:
        # 取得完整三项 → 覆盖并标记 True
        metrics_known: Optional[bool] = True
    elif existing is not None:
        # 无新计数 → 原样保留已有互动数据与标记
        metrics = existing.meta_metrics
        metrics_known = getattr(existing, "metrics_known", None)
    else:
        # 无旧 Bundle 且无计数：互动数据未知 → 明确标记 False（不是真实 0）
        metrics = NoteMetaMetrics(likes=0, collects=0, comments=0)
        metrics_known = False

    if existing is not None:
        comments_raw = existing.comments_raw
        snapshot = existing.comment_snapshot
        body_analysis = existing.body_analysis
    else:
        comments_raw = []
        snapshot = None
        body_analysis = None

    # 阶段六 A6-9：同 upsert_from_fetch —— 先解析 title（含旧值兜底），再 sanitize。
    _resolved_title = (title or (existing.title if existing else "") or "").strip()

    bundle = NoteBundle(
        note_id=nid,
        title=sanitize_title(_resolved_title, raw_content),
        url=url or (existing.url if existing else None),
        author=author if author is not None else (existing.author if existing else None),
        keyword_used=keyword_used
        if keyword_used is not None
        else (existing.keyword_used if existing else None),
        meta_metrics=metrics,
        raw_content=sanitize_raw_content(raw_content),
        comments_raw=comments_raw,
        comment_snapshot=snapshot,
        body_analysis=body_analysis,
        metrics_known=metrics_known,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )
    save_bundle(bundle)
    return bundle


def merge_comments(
    note_id: str,
    comments: Sequence[Union[str, dict]],
    *,
    max_comments: int = 50,
) -> Optional[NoteBundle]:
    """把新采集到的评论**合并**进已有 Bundle（阶段三第 6 项）。

    与 ``upsert_from_fetch`` 的区别（本函数的语义约束）：
    - **不覆盖、不清空**已有 ``comments_raw``：新评论按文本去重后追加。
    - **不触碰** ``comment_snapshot``（评论分析器不改；已有快照原样保留）。
    - **不触碰** ``body_analysis``、``meta_metrics.likes/collects``、正文、标题等。
    - ``meta_metrics.comments`` 只做**单调递增**：新取到的评论条数若大于原计数
      才更新，绝不让计数变小（避免把「本次拉取上限」误当成「总评论数」）。

    Bundle 不存在时返回 None（调用方需自行处理，不应因此丢弃已入选笔记）。

    ⚠️ ``max_comments`` 由**调用方决定**（当前唯一生产调用方
    ``hybrid_comment_fetcher`` 传 ``limit_per_note``，默认 100）。
    本函数**不再施加额外上限** —— 历史版本写死 50，导致上游
    明确要求的 100 被静默砍成 50（实测单次采集丢 752 条）。
    """
    bundle = load_bundle(note_id)
    if bundle is None:
        return None

    new_texts = _normalize_comment_texts(comments, max_comments=max_comments)
    if not new_texts:
        return bundle

    existing_raw = list(bundle.comments_raw or [])
    seen = {str(t).strip() for t in existing_raw if str(t).strip()}
    merged = list(existing_raw)
    added = 0
    for t in new_texts:
        key = str(t).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(t)
        added += 1

    # ⚠️ 截断到**调用方要求**的条数（不再有硬编码 50）。
    # 保留旧评论优先的顺序语义：已有评论在前，新评论追加在后。
    cap = max(1, int(max_comments))
    bundle.comments_raw = merged[:cap]

    # 评论计数只增不减
    try:
        cur_comments = int(bundle.meta_metrics.comments or 0)
    except (AttributeError, TypeError, ValueError):
        cur_comments = 0
    new_count = max(cur_comments, len(merged))
    if new_count != cur_comments:
        bundle.meta_metrics.comments = new_count

    bundle.fetched_at = datetime.now(timezone.utc).isoformat()
    save_bundle(bundle)
    _ = added
    return bundle


def write_comment_snapshot(
    note_id: str,
    snapshot: Union[CommentAnalysisSnapshot, Dict[str, Any]],
) -> NoteBundle:
    bundle = load_bundle(note_id)
    if bundle is None:
        raise FileNotFoundError(f"NoteBundle not found: {note_path(note_id)}")
    if isinstance(snapshot, dict):
        snap = CommentAnalysisSnapshot.model_validate(snapshot)
    else:
        snap = snapshot
    bundle.comment_snapshot = snap
    save_bundle(bundle)
    return bundle


def write_body_analysis(
    note_id: str,
    analysis: Union[NoteBodyAnalysis, Dict[str, Any]],
) -> NoteBundle:
    """写入正文语义分析结果（供后续任务复用，避免重复 LLM 调用）。"""
    bundle = load_bundle(note_id)
    if bundle is None:
        raise FileNotFoundError(f"NoteBundle not found: {note_path(note_id)}")
    if isinstance(analysis, dict):
        parsed = NoteBodyAnalysis.model_validate(analysis)
    else:
        parsed = analysis
    bundle.body_analysis = parsed
    save_bundle(bundle)
    return bundle


def load_body_analysis(note_id: str) -> Optional[NoteBodyAnalysis]:
    """读取已落盘的正文分析结果；未分析或文件缺失时返回 None。"""
    bundle = load_bundle(note_id)
    if bundle is None:
        return None
    return bundle.body_analysis
