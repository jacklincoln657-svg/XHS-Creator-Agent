"""洞察路径采集编排。

复用现有 Recall，跳过全池正文 / v7 / Top 20。
视频与无效入口分开计数；方向过滤只排除明确跑题和广告。
保留笔记按首次来源分组、组内 list_likes 降序、组间轮流调度；
评论写入本轮 run 侧车，不 merge 进共享 comments_raw。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import BaseModel

from app.core.config import settings
from app.models.schemas import NoteItem, ResearchBrief, SearchCrawlResponse
from app.services.note_bundle_store import extract_note_id
from app.services.research.models import CandidateCard, ResearchStatus

logger = logging.getLogger(__name__)

PROMPT_PATH = (
    Path(__file__).resolve().parents[2] / "prompts" / "insight_entry_filter_prompt.txt"
)
CONTINUE_PROMPT_PATH = (
    Path(__file__).resolve().parents[2]
    / "prompts"
    / "insight_comment_continue_prompt.txt"
)
CLEANUP_PROMPT_PATH = (
    Path(__file__).resolve().parents[2]
    / "prompts"
    / "insight_comment_cleanup_prompt.txt"
)

#: 清洗判定的每批条数。批 100 实测：1000 条约 7 分钟；批 25 约 14 分钟，
#: 剔除结果在同一篇上几乎一致（单篇对照 7 vs 8 条）。
_CLEANUP_BATCH = 100

#: 清洗并发批数。各批互相独立（每批自带 idx 校验），并发不改变判定口径。
#: 可配置：中转站的 QPS 上限未知，限流时调小。
_CLEANUP_CONCURRENCY = max(1, int(getattr(settings, "insight_cleanup_concurrency", 4)))

#: 单批尝试次数与退避基数（秒）：1s → 2s。
_CLEANUP_ATTEMPTS = 3
_CLEANUP_BACKOFF_SEC = 1.0

#: 入口方向过滤的有限并发篇数（可配置；中转站限流时调小）。
_ENTRY_FILTER_CONCURRENCY = max(
    1, int(getattr(settings, "insight_entry_filter_concurrency", 4))
)

#: 洞察召回时每个关键词的**补滚动额外原始卡片额度**（覆盖采集器默认值）。
#: ⚠️ 只作用于洞察链（`recall_insight_cards`），不改 `local_site_crawler_service`
#:    的类属性 —— 那条是通用采集链，有自己的预算。
#: 依据：洞察链的篇数不受限，真正受限的是评论总量 `insight_global_cap=1000`；
#:    上一次完整 run 的实际结算为 kept=185 / unprocessed=166 / saved=1000，
#:    即约一半候选注定拿不到评论，却仍要滚动、开页、深读。
#:    40 → 20 仍足够覆盖每词的目标配额（A6_POOL_TARGET 90 ÷ 4 词 ≈ 23）。
_INSIGHT_SUPPLEMENT_RAW_LIMIT = 20

EntryDecision = Literal["keep", "exclude"]
EntryKind = Literal["keep", "keep_uncertain", "exclude", "video", "invalid", "duplicate"]


class EntryFilterOut(BaseModel):
    decision: EntryDecision = "keep"
    reason: str = ""


class ContinueOut(BaseModel):
    decision: Literal["continue", "stop_noise"] = "stop_noise"
    reason: str = ""


class CleanupItem(BaseModel):
    idx: int
    label: Literal["KEEP", "EXCLUDE_NOISE"] = "KEEP"


class CleanupOut(BaseModel):
    results: List[CleanupItem] = []


@dataclass
class EntryRecord:
    card: CandidateCard
    kind: EntryKind
    reason: str = ""
    note_id: str = ""

    def to_obs(self) -> Dict[str, Any]:
        return {
            "note_id": self.note_id,
            "url": self.card.url,
            "title": self.card.title,
            "source_keyword": self.card.keyword,
            "list_likes": self.card.list_likes,
            "entry": self.kind,
            "reason": self.reason,
        }


@dataclass
class InsightDiscovery:
    kept: List[CandidateCard] = field(default_factory=list)
    records: List[EntryRecord] = field(default_factory=list)
    video: int = 0
    invalid: int = 0
    duplicate: int = 0
    excluded: int = 0
    kept_uncertain: int = 0
    filter_failed_kept: int = 0

    def to_obs(self) -> Dict[str, Any]:
        return {
            "video": self.video,
            "invalid": self.invalid,
            "duplicate": self.duplicate,
            "excluded": self.excluded,
            "kept": len(self.kept),
            "kept_uncertain": self.kept_uncertain,
            "filter_failed_kept": self.filter_failed_kept,
            "truncated_to_top20": False,
            "body_prefetched": False,
            "cards": [r.to_obs() for r in self.records],
        }


def _card_note_id(card: CandidateCard) -> str:
    return extract_note_id((card.url or "").strip(), fallback="") or ""


def split_recall_cards(
    cards: Sequence[CandidateCard],
    *,
    seen_urls: Optional[Set[str]] = None,
    seen_ids: Optional[Set[str]] = None,
) -> Tuple[List[CandidateCard], InsightDiscovery]:
    """首次归属去重；视频与无链接分开计数。不把视频算进 invalid。"""
    seen_urls = seen_urls if seen_urls is not None else set()
    seen_ids = seen_ids if seen_ids is not None else set()
    pending: List[CandidateCard] = []
    disc = InsightDiscovery()
    for card in cards:
        url = (card.url or "").strip()
        nid = extract_note_id(url, fallback="") if url else ""
        if not url:
            disc.invalid += 1
            disc.records.append(
                EntryRecord(card=card, kind="invalid", reason="empty_url")
            )
            continue
        if url in seen_urls or (nid and nid in seen_ids):
            disc.duplicate += 1
            disc.records.append(
                EntryRecord(card=card, kind="duplicate", reason="first_seen", note_id=nid)
            )
            continue
        seen_urls.add(url)
        if nid:
            seen_ids.add(nid)
        if card.is_video:
            disc.video += 1
            disc.records.append(
                EntryRecord(card=card, kind="video", reason="video_note", note_id=nid)
            )
            continue
        pending.append(card)
    return pending, disc


def _build_llm(*, temperature: float = 0.1) -> ChatOpenAI:
    kwargs: Dict[str, Any] = {
        "model": settings.openai_model,
        "temperature": temperature,
        "api_key": settings.openai_api_key or "empty",
    }
    if settings.openai_base_url:
        kwargs["base_url"] = settings.openai_base_url
    return ChatOpenAI(**kwargs)


def _brief_vars(brief: ResearchBrief) -> Dict[str, str]:
    aliases = brief.aliases or []
    return {
        "task_goal": (brief.task_goal or "").strip() or "（空）",
        "subject": (brief.subject or "").strip() or "（空）",
        "aliases": "、".join(str(a) for a in aliases if str(a).strip()) or "（无）",
        "content_angle": (brief.content_angle or "").strip() or "（空）",
    }


def judge_entry_direction(
    card: CandidateCard,
    brief: ResearchBrief,
    *,
    invoke_fn=None,
) -> EntryRecord:
    """卡片字段方向判断。失败或不确定 → keep。不把点赞传入模型。"""
    nid = _card_note_id(card)
    title = (card.title or "").strip()
    if not title:
        return EntryRecord(
            card=card, kind="keep_uncertain", reason="empty_title", note_id=nid
        )

    parser = PydanticOutputParser(pydantic_object=EntryFilterOut)
    prompt = ChatPromptTemplate.from_template(PROMPT_PATH.read_text(encoding="utf-8"))
    vars_ = {
        **_brief_vars(brief),
        "note_id": nid or "（无）",
        "title": title,
        "author": (card.author or "").strip() or "（无）",
        "card_date": (card.card_date or "").strip() or "（无）",
        "source_keyword": (card.keyword or "").strip() or "（无）",
        "format_instructions": parser.get_format_instructions(),
    }
    try:
        if invoke_fn is not None:
            raw = invoke_fn(vars_)
        else:
            raw = (prompt | _build_llm() | parser).invoke(vars_)
        if isinstance(raw, EntryFilterOut):
            out = raw
        elif isinstance(raw, dict):
            out = EntryFilterOut.model_validate(raw)
        else:
            out = EntryFilterOut.model_validate(raw)
        if out.decision == "exclude":
            return EntryRecord(
                card=card, kind="exclude", reason=out.reason or "exclude", note_id=nid
            )
        return EntryRecord(
            card=card, kind="keep", reason=out.reason or "keep", note_id=nid
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("insight entry filter failed url=%s err=%s", card.url, exc)
        return EntryRecord(
            card=card,
            kind="keep_uncertain",
            reason=f"filter_failed:{type(exc).__name__}",
            note_id=nid,
        )


def comment_progress_delta(
    collection: InsightCollectResult, prev_ok: int, prev_fail: int
) -> Tuple[int, int, int, int]:
    """把评论采集的**累计**状态换算成 `on_progress` 需要的**增量**。

    返回 ``(d_ok, d_fail, ok_now, fail_now)``。

    ⚠️ `on_progress` 的 `comment_ok/fail` 是增量语义（`run_executor` 里累加），
    所以不能直接把累计值传下去，否则会重复计数。

    - ``ok``：已尝试过的篇数（`stop_reason != "unprocessed"`）
    - ``fail``：整篇失败的篇数（`collection.failed`）
    """
    ok_now = sum(1 for r in collection.rows if r.stop_reason != "unprocessed")
    fail_now = int(collection.failed)
    d_ok = max(0, ok_now - int(prev_ok))
    d_fail = max(0, fail_now - int(prev_fail))
    return d_ok, d_fail, max(ok_now, prev_ok), max(fail_now, prev_fail)


def _accumulate_entry(disc: InsightDiscovery, rec: EntryRecord) -> None:
    """把单篇判定结果并入汇总。同步/异步两条路径**共用**，保证口径一致。"""
    disc.records.append(rec)
    if rec.kind == "exclude":
        disc.excluded += 1
        return
    disc.kept.append(rec.card)
    if rec.kind == "keep_uncertain":
        disc.kept_uncertain += 1
        if rec.reason.startswith("filter_failed"):
            disc.filter_failed_kept += 1


def apply_direction_filter(
    pending: Sequence[CandidateCard],
    brief: Optional[ResearchBrief],
    *,
    invoke_fn=None,
) -> InsightDiscovery:
    """无 brief 时全部谨慎保留。不截 Top 20。

    ⚠️ 这是**同步**版本（逐篇串行）。在事件循环里请用
    `apply_direction_filter_async`，否则同步 LLM 调用会阻塞整个服务。
    """
    disc = InsightDiscovery()
    if brief is None:
        for card in pending:
            rec = EntryRecord(
                card=card,
                kind="keep_uncertain",
                reason="no_brief",
                note_id=_card_note_id(card),
            )
            disc.records.append(rec)
            disc.kept.append(card)
            disc.kept_uncertain += 1
        return disc

    for card in pending:
        _accumulate_entry(
            disc, judge_entry_direction(card, brief, invoke_fn=invoke_fn)
        )
    return disc


async def apply_direction_filter_async(
    pending: Sequence[CandidateCard],
    brief: Optional[ResearchBrief],
    *,
    invoke_fn=None,
    concurrency: Optional[int] = None,
) -> InsightDiscovery:
    """`apply_direction_filter` 的**不阻塞事件循环**版本。

    ## 为什么存在

    `judge_entry_direction` 内部是**同步** LLM 调用（`chain.invoke`）。
    在 `crawl_insight` 协程里直接调用它 ⇒ 整个 uvicorn 事件循环被占住，
    连静态文件接口都不响应（2026-12-21 实测：服务无响应、CPU≈0%、
    `status.json` 停止更新）。

    ## 做法（只改「怎么等」，不改判定）

    - 每篇的同步调用隔离到 `asyncio.to_thread`；
    - 用信号量做**有限并发**（默认取 `insight_entry_filter_concurrency`），
      不对全部笔记无限并发；
    - `asyncio.gather` **按输入顺序**收回结果 ⇒ 汇总顺序与串行版一致。

    ⚠️ 判定标准、结果结构、错误处理全部沿用 `judge_entry_direction`
    （单篇异常 → `keep_uncertain` + `filter_failed`），本函数不改变过滤策略。
    """
    if brief is None:
        # 纯本地分支（不调 LLM）⇒ 直接复用同步实现。
        return apply_direction_filter(pending, brief, invoke_fn=invoke_fn)

    limit = concurrency if concurrency is not None else _ENTRY_FILTER_CONCURRENCY
    limit = max(1, int(limit))
    sem = asyncio.Semaphore(limit)

    async def _one(card: CandidateCard) -> EntryRecord:
        async with sem:
            return await asyncio.to_thread(
                judge_entry_direction, card, brief, invoke_fn=invoke_fn
            )

    records = await asyncio.gather(*(_one(c) for c in pending))
    disc = InsightDiscovery()
    for rec in records:
        _accumulate_entry(disc, rec)
    return disc


@dataclass
class InsightBudget:
    first_collect: int
    per_note_cap: int
    global_cap: int

    def to_dict(self) -> Dict[str, int]:
        return {
            "first_collect": self.first_collect,
            "per_note_cap": self.per_note_cap,
            "global_cap": self.global_cap,
        }


def resolve_insight_budget(request: Any = None) -> InsightBudget:
    """请求覆盖优先，否则 Settings 默认。不读创作 budget_tier。"""

    def _pick(name: str) -> int:
        raw = getattr(request, name, None) if request is not None else None
        if raw is None:
            raw = getattr(settings, name)
        return int(raw)

    first = _pick("insight_first_collect")
    per_note = _pick("insight_per_note_cap")
    global_cap = _pick("insight_global_cap")
    if first <= 0 or per_note <= 0 or global_cap <= 0:
        raise ValueError("insight budget must be positive integers")
    if first > per_note:
        raise ValueError("insight_first_collect must be <= insight_per_note_cap")
    return InsightBudget(
        first_collect=first, per_note_cap=per_note, global_cap=global_cap
    )


def sort_kept_by_list_likes(cards: Sequence[CandidateCard]) -> List[CandidateCard]:
    """点赞降序；缺失靠后；同值保持原序。不打开详情。"""
    indexed = list(enumerate(cards))

    def _key(item: Tuple[int, CandidateCard]) -> Tuple[bool, int, int]:
        i, card = item
        missing = card.list_likes is None
        likes = int(card.list_likes) if not missing else 0
        return (missing, -likes, i)

    return [card for _, card in sorted(indexed, key=_key)]


def interleave_by_source(
    cards: Sequence[CandidateCard], keywords: Sequence[str]
) -> List[CandidateCard]:
    """首次来源分组 → 组内点赞降序 → 组间纯轮流。

    组顺序取 ``keywords`` 的原始顺序（不排序、不改写）。分组依据是
    ``card.keyword``（首次命中归属）。keyword 为空或不在表中的卡片统一归入
    末尾「无来源」组，同样参与轮流，**不丢弃**。

    组内复用 :func:`sort_kept_by_list_likes`，不另设排序算法。
    """
    order: List[str] = []
    for kw in keywords:
        k = str(kw or "").strip()
        if k and k not in order:
            order.append(k)

    buckets: Dict[str, List[CandidateCard]] = {k: [] for k in order}
    unknown: List[CandidateCard] = []
    for card in cards:
        k = str(card.keyword or "").strip()
        if k in buckets:
            buckets[k].append(card)
        else:
            unknown.append(card)

    groups = [sort_kept_by_list_likes(buckets[k]) for k in order]
    if unknown:
        groups.append(sort_kept_by_list_likes(unknown))

    out: List[CandidateCard] = []
    round_idx = 0
    while True:
        progressed = False
        for group in groups:
            if round_idx < len(group):
                out.append(group[round_idx])
                progressed = True
        if not progressed:
            break
        round_idx += 1
    return out


@dataclass
class NoteCollectRow:
    card: CandidateCard
    comments: List[str] = field(default_factory=list)
    excluded: List[str] = field(default_factory=list)
    stop_reason: str = ""
    processed: bool = True
    error: str = ""
    #: 笔记正文（评论的语境）。只有进入下游的行才会有值。
    body: str = ""

    @property
    def collected(self) -> int:
        return len(self.comments)

    def to_sidecar(self) -> Dict[str, Any]:
        card = self.card
        row = {
            "note_id": _card_note_id(card),
            "url": card.url,
            "title": card.title,
            "source_keyword": card.keyword,
            "list_likes": card.list_likes,
            "entry": "keep",
            "comments": list(self.comments),
            "stop_reason": self.stop_reason,
            "collected": self.collected,
        }
        if self.body and self.comments:
            # ⚠️ 不变式在序列化边界强制：有正文 ⇒ 必有评论。
            #    非素材行（noise / empty / failed / unprocessed）不得带正文。
            row["body"] = self.body
        if self.excluded:
            # 只在本轮侧车保留，供事后核对与回滚；不进前端。
            row["excluded"] = list(self.excluded)
        if self.error:
            row["error"] = self.error
        return row


@dataclass
class InsightCollectResult:
    rows: List[NoteCollectRow] = field(default_factory=list)
    saved_comments: int = 0
    noise_stop: int = 0
    empty: int = 0
    failed: int = 0
    partial: int = 0
    unprocessed: int = 0
    continue_calls: int = 0

    def settlement(
        self, *, kept: int, video: int, invalid: int, excluded: int
    ) -> Dict[str, int]:
        return {
            "video": video,
            "invalid": invalid,
            "excluded": excluded,
            "kept": kept,
            "unprocessed": self.unprocessed,
            "noise_stop": self.noise_stop,
            "empty": self.empty,
            "failed": self.failed,
            "partial": self.partial,
            "saved_comments": self.saved_comments,
        }


def _comment_texts(raw: Any) -> List[str]:
    out: List[str] = []
    for item in raw or []:
        if isinstance(item, str):
            text = item.strip()
        elif isinstance(item, dict):
            text = str(item.get("text") or "").strip()
        else:
            text = str(item).strip()
        if text:
            out.append(text)
    return out


async def _fetch_comments_with_retry(
    adapter: Any,
    url: str,
    limit: int,
    *,
    session: str,
    skip_open: bool,
    per_scroll_wait_sec: float,
    stall_rounds: int,
    window_mode: str,
) -> Tuple[bool, List[str], str, str]:
    """取评论；空结果时换**新 session** 重开一次再取。

    返回 ``(ok, texts, err, used_session)``。``used_session`` 是本篇实际在用的
    session（正常 = 传入的，重开过 = ``session + "_r"``）。

    ⚠️ **临时 session 必须在所有出口释放**（成功 / 失败 / 异常）：
    旧实现在「重试仍失败」时提前 return，`_r` session 永不关闭 ⇒
    标签页租约泄漏，累积后导致后续 `browser open` 90s 超时。
    基础 session 由调用方在单篇生命周期结束时释放（见 `collect_insight_comments`）。
    """
    cres = await adapter.fetch_comments_scrolled(
        url,
        limit=int(limit),
        session=session,
        skip_open=bool(skip_open),
        per_scroll_wait_sec=per_scroll_wait_sec,
        stall_rounds=stall_rounds,
        window_mode=window_mode,
    )
    used_session = session
    texts = _comment_texts(getattr(cres, "comments", None))
    try:
        # 空结果多半是页面评论区尚未渲染。换新 session 重开一次再取，
        # 仍为空才记为空（实测同 session 重开无效，新 session 有效）。
        if getattr(cres, "success", False) and not texts:
            used_session = session + "_r"
            cres = await adapter.fetch_comments_scrolled(
                url,
                limit=int(limit),
                session=used_session,
                skip_open=False,
                per_scroll_wait_sec=per_scroll_wait_sec,
                stall_rounds=stall_rounds,
                window_mode=window_mode,
            )
            texts = _comment_texts(getattr(cres, "comments", None))
        if not getattr(cres, "success", False):
            return False, texts, str(getattr(cres, "error", "") or "fetch_failed"), used_session
        return True, texts, "", used_session
    finally:
        if used_session != session:
            await adapter.close_session(used_session)


def judge_comment_continue(
    comments: List[str],
    brief: Optional[ResearchBrief],
    *,
    invoke_fn=None,
) -> str:
    """二路判断。失败时不加采（已采文本保留）。"""
    if brief is None:
        return "stop_noise"
    parser = PydanticOutputParser(pydantic_object=ContinueOut)
    prompt = ChatPromptTemplate.from_template(
        CONTINUE_PROMPT_PATH.read_text(encoding="utf-8")
    )
    block = "\n".join(f"- {text[:300]}" for text in comments[:80]) or "（空）"
    vars_ = {
        "task_goal": (brief.task_goal or "").strip() or "（空）",
        "subject": (brief.subject or "").strip() or "（空）",
        "comments_block": block,
        "format_instructions": parser.get_format_instructions(),
    }
    try:
        if invoke_fn is not None:
            raw = invoke_fn(vars_)
        else:
            raw = (prompt | _build_llm() | parser).invoke(vars_)
        if isinstance(raw, ContinueOut):
            out = raw
        else:
            out = ContinueOut.model_validate(raw)
        if out.decision == "continue":
            return "continue"
        return "stop_noise"
    except Exception as exc:  # noqa: BLE001
        logger.warning("insight continue judge failed err=%s", exc)
        return "stop_noise"


def _cleanup_one_batch(
    chain, invoke_fn, vars_, expect, start
) -> Optional[Dict[int, str]]:
    """单批判定。返回 idx→label；校验不过或异常返回 None（该批保留）。

    重试之间**指数退避**（中转站限流时立即重试几乎必然再次失败）。
    """
    for attempt in range(_CLEANUP_ATTEMPTS):
        if attempt:
            time.sleep(_CLEANUP_BACKOFF_SEC * (2 ** (attempt - 1)))
        try:
            if invoke_fn is not None:
                raw = invoke_fn(vars_)
            else:
                raw = chain.invoke(vars_)
            out = raw if isinstance(raw, CleanupOut) else CleanupOut.model_validate(raw)
            idxs = [x.idx for x in out.results]
            if len(idxs) == len(expect) and sorted(idxs) == expect:
                return {x.idx: x.label for x in out.results}
            logger.warning(
                "insight cleanup batch rejected start=%d got=%d want=%d",
                start,
                len(idxs),
                len(expect),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("insight cleanup batch failed start=%d err=%s", start, exc)
    return None


def _cleanup_batches(texts: Sequence[str], brief: Optional[ResearchBrief]):
    """生成 (start, expect, vars_) 批次序列（调用方负责建 chain）。"""
    parser = PydanticOutputParser(pydantic_object=CleanupOut)
    task_goal = (brief.task_goal or "").strip() or (brief.subject or "").strip() or "（空）"
    for start in range(0, len(texts), _CLEANUP_BATCH):
        chunk = texts[start : start + _CLEANUP_BATCH]
        block = "\n".join(f"[{i}] {t}" for i, t in enumerate(chunk))
        yield start, list(range(len(chunk))), {
            "task_goal": task_goal,
            "comments_block": block,
            "format_instructions": parser.get_format_instructions(),
        }


async def judge_comment_cleanup_async(
    comments: Sequence[str],
    brief: Optional[ResearchBrief],
    *,
    invoke_fn=None,
) -> List[bool]:
    """并发版 :func:`judge_comment_cleanup`（在线程里跑同步 LLM 调用）。

    并发上限 :data:`_CLEANUP_CONCURRENCY`。结果与串行版一致：
    失败/校验不过的批次整批保留。
    """
    texts = list(comments)
    keep = [True] * len(texts)
    if brief is None or not texts:
        return keep
    chain = None
    if invoke_fn is None:
        parser = PydanticOutputParser(pydantic_object=CleanupOut)
        prompt = ChatPromptTemplate.from_template(
            CLEANUP_PROMPT_PATH.read_text(encoding="utf-8")
        )
        chain = prompt | _build_llm(temperature=0.0) | parser
    sem = asyncio.Semaphore(_CLEANUP_CONCURRENCY)

    async def _run(start, expect, vars_):
        async with sem:
            got = await asyncio.to_thread(
                _cleanup_one_batch, chain, invoke_fn, vars_, expect, start
            )
        return start, expect, got

    jobs = [_run(s, e, v) for s, e, v in _cleanup_batches(texts, brief)]
    fallback_batches = 0
    for start, expect, got in await asyncio.gather(*jobs):
        if got is None:
            # 该批保留（限流/失败/校验不过）。计数以便在汇总里可见，
            # 否则清洗静默失效时只剩一条日志。
            fallback_batches += 1
            continue
        for i in expect:
            if got.get(i) == "EXCLUDE_NOISE":
                keep[start + i] = False
    if fallback_batches:
        logger.warning(
            "insight cleanup fallback batches=%d/%d",
            fallback_batches,
            len(jobs),
        )
    return keep


def judge_comment_cleanup(
    comments: Sequence[str],
    brief: Optional[ResearchBrief],
    *,
    invoke_fn=None,
) -> List[bool]:
    """逐条判定评论是否携带信息。返回等长布尔列表（True=保留）。

    ⚠️ **失败一律保留**（与 :func:`judge_comment_continue` 的失败即停
    **相反**）：误删真实用户信息的代价远大于多留一条噪声，
    而继续采集判断失败只是少采，不会丢失已有内容。

    分批调用，每批校验「条数相等 + idx 一一对应」；校验不过重试一次，
    仍不过则该批**整批保留**。
    """
    texts = list(comments)
    keep = [True] * len(texts)
    if brief is None or not texts:
        return keep
    chain = None
    if invoke_fn is None:
        parser = PydanticOutputParser(pydantic_object=CleanupOut)
        prompt = ChatPromptTemplate.from_template(
            CLEANUP_PROMPT_PATH.read_text(encoding="utf-8")
        )
        chain = prompt | _build_llm(temperature=0.0) | parser
    for start, expect, vars_ in _cleanup_batches(texts, brief):
        got = _cleanup_one_batch(chain, invoke_fn, vars_, expect, start)
        if got is None:
            continue  # 该批保留
        for i in expect:
            if got.get(i) == "EXCLUDE_NOISE":
                keep[start + i] = False
    return keep


async def collect_insight_comments(
    queue: Sequence[CandidateCard],
    budget: InsightBudget,
    *,
    brief: Optional[ResearchBrief] = None,
    fetch_fn,
    continue_fn=None,
    on_progress=None,
    release_fn=None,
) -> InsightCollectResult:
    """逐篇采集一级评论。不调用 merge_comments。

    ``release_fn(session)``：单篇**完整生命周期**结束时的 session 释放钩子
    （洞察路径传 ``browser close``）。放在 finally 中，正常与异常结束都会尝试。
    不传则不释放（测试与其它调用方行为不变）。
    """
    remaining = budget.global_cap
    result = InsightCollectResult()

    def _touch() -> None:
        if on_progress is None:
            return
        on_progress(result)

    for card in queue:
        if remaining <= 0:
            result.unprocessed += 1
            result.rows.append(
                NoteCollectRow(
                    card=card, comments=[], stop_reason="unprocessed", processed=False
                )
            )
            _touch()
            continue
        first_n = min(budget.first_collect, remaining, budget.per_note_cap)
        session = f"insight_{_card_note_id(card) or 'note'}"
        try:
            ok, texts, err = await fetch_fn(
                card.url, first_n, session=session, skip_open=False
            )
            comments = list(texts or [])[:first_n]
            remaining -= len(comments)
            if not ok:
                if comments:
                    result.partial += 1
                else:
                    result.failed += 1
                result.rows.append(
                    NoteCollectRow(
                        card=card,
                        comments=comments,
                        stop_reason="fail" if not comments else "partial",
                        error=str(err or ""),
                    )
                )
                result.saved_comments += len(comments)
                _touch()
                continue
            if not comments:
                result.empty += 1
                result.rows.append(
                    NoteCollectRow(card=card, comments=[], stop_reason="empty")
                )
                _touch()
                continue
            result.saved_comments += len(comments)
            note_room = budget.per_note_cap - len(comments)
            if remaining <= 0 or note_room <= 0:
                reason = "global_cap" if remaining <= 0 else "per_note_cap"
                result.rows.append(
                    NoteCollectRow(card=card, comments=comments, stop_reason=reason)
                )
                _touch()
                continue
            if continue_fn is not None:
                decision = continue_fn(comments, brief)
            else:
                decision = judge_comment_continue(comments, brief)
            result.continue_calls += 1
            if decision != "continue":
                # ⚠️ 判定为「无价值」⇒ **退回本批占用的额度**，且不计入 saved。
                #    否则 noise 的评论既占全局预算、又进入下游，挤掉真正有价值的笔记。
                #    退回后 remaining 属于同一循环的局部变量 ⇒ 队列中后续笔记
                #    （含 unprocessed）自然可用，无需新增补采轮次。
                remaining += len(comments)
                result.saved_comments -= len(comments)
                result.noise_stop += 1
                # ⚠️ 与清洗阶段保持同一语义：comments = 进入下游的素材，
                #    excluded = 被排除的素材（保留供审计）。行本身必须留下，
                #    否则会被 _cleanup_and_refill 当成「未采过」而重采。
                result.rows.append(
                    NoteCollectRow(
                        card=card,
                        comments=[],
                        excluded=list(comments),
                        stop_reason="noise",
                    )
                )
                _touch()
                continue
            extra_cap = min(note_room, remaining)
            target = len(comments) + extra_cap
            ok2, texts2, err2 = await fetch_fn(
                card.url, target, session=session, skip_open=True
            )
            if not ok2:
                result.partial += 1
                result.rows.append(
                    NoteCollectRow(
                        card=card,
                        comments=comments,
                        stop_reason="partial",
                        error=str(err2 or ""),
                    )
                )
                _touch()
                continue
            seen = set(comments)
            merged = list(comments)
            for text in texts2 or []:
                if remaining <= 0 or len(merged) >= budget.per_note_cap:
                    break
                if text in seen:
                    continue
                merged.append(text)
                seen.add(text)
                remaining -= 1
            added = len(merged) - len(comments)
            result.saved_comments += added
            if remaining <= 0:
                reason = "global_cap"
            elif len(merged) >= budget.per_note_cap:
                reason = "per_note_cap"
            else:
                reason = "no_more"
            result.rows.append(
                NoteCollectRow(card=card, comments=merged, stop_reason=reason)
            )
            _touch()
        finally:
            # 单篇**完整生命周期**结束处释放 session（正常/异常/continue 均覆盖）。
            # ⚠️ 释放失败绝不能掩盖原始采集错误 ⇒ 单独吞掉并只记 debug。
            if release_fn is not None:
                try:
                    await release_fn(session)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "session release failed session=%s err=%s", session, exc
                    )
    return result


def build_insight_sidecar(
    *,
    run_id: str,
    budget: InsightBudget,
    disc: InsightDiscovery,
    collection: InsightCollectResult,
) -> Dict[str, Any]:
    notes: List[Dict[str, Any]] = []
    for rec in disc.records:
        if rec.kind in ("keep", "keep_uncertain"):
            continue
        notes.append(
            {
                "note_id": rec.note_id,
                "url": rec.card.url,
                "title": rec.card.title,
                "source_keyword": rec.card.keyword,
                "list_likes": rec.card.list_likes,
                "entry": rec.kind,
                "comments": [],
                "stop_reason": rec.kind,
                "collected": 0,
            }
        )
    for row in collection.rows:
        notes.append(row.to_sidecar())
    return {
        "run_id": run_id,
        "params": budget.to_dict(),
        "notes": notes,
        "settlement": collection.settlement(
            kept=len(disc.kept),
            video=disc.video,
            invalid=disc.invalid,
            excluded=disc.excluded,
        ),
    }


def merge_discovery(base: InsightDiscovery, extra: InsightDiscovery) -> InsightDiscovery:
    base.kept.extend(extra.kept)
    base.records.extend(extra.records)
    base.video += extra.video
    base.invalid += extra.invalid
    base.duplicate += extra.duplicate
    base.excluded += extra.excluded
    base.kept_uncertain += extra.kept_uncertain
    base.filter_failed_kept += extra.filter_failed_kept
    return base


def cards_to_note_items(cards: Sequence[CandidateCard]) -> List[NoteItem]:
    """卡片清单。正文留空（本步不预抓）。不截断。"""
    items: List[NoteItem] = []
    for card in cards:
        likes = int(card.list_likes) if card.list_likes is not None else 0
        items.append(
            NoteItem(
                title=(card.title or "").strip() or "(无标题)",
                content="",
                likes=likes,
                author=card.author,
                publish_time=card.card_date,
                url=card.url,
                keyword_used=card.keyword,
            )
        )
    return items


def _raw_cap(crawler: Any) -> int:
    return max(0, int(getattr(crawler.budget, "max_recall_per_query", 0) or 0))


async def recall_insight_cards(crawler: Any, page: Any) -> Tuple[List[CandidateCard], InsightDiscovery, List[Dict[str, Any]]]:
    """复用 _recall_cards / 同页补滚。不为填满 90 篇池服务。"""
    import time

    kw_list = [str(k).strip() for k in (crawler.request.keywords or []) if str(k).strip()]
    seen_urls: Set[str] = set()
    seen_ids: Set[str] = set()
    pending_all: List[CandidateCard] = []
    disc = InsightDiscovery()
    kw_stats: List[Dict[str, Any]] = []

    for keyword in kw_list:
        if not crawler.budget.can_search():
            break
        crawler.used_keywords.append(keyword)
        crawler.budget.search_queries_used += 1
        cards, kw_timing = await crawler._recall_cards(page, keyword)
        crawler._stage_timings_ms["recall_keywords_ms"].append(kw_timing)
        first_raw = cards[: _raw_cap(crawler)] if _raw_cap(crawler) else list(cards)
        batch_pending, batch_disc = split_recall_cards(
            first_raw, seen_urls=seen_urls, seen_ids=seen_ids
        )
        merge_discovery(disc, batch_disc)
        pending_all.extend(batch_pending)
        raw_n = len(first_raw)
        added = len(batch_pending)
        supp_rounds = 0
        supp_raw_used = 0
        t_ext = time.monotonic()
        while (
            supp_rounds < crawler.A6_SUPPLEMENT_MAX_ROUNDS
            and supp_raw_used < _INSIGHT_SUPPLEMENT_RAW_LIMIT
        ):
            supp_rounds += 1
            try:
                more = await crawler._recall_more_in_session(
                    page, keyword, list_ord_offset=raw_n
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("insight supplement failed keyword=%s err=%s", keyword, exc)
                break
            raw_n += len(more)
            supp_raw_used += len(more)
            more_pending, more_disc = split_recall_cards(
                more, seen_urls=seen_urls, seen_ids=seen_ids
            )
            merge_discovery(disc, more_disc)
            pending_all.extend(more_pending)
            added += len(more_pending)
            if len(more_pending) == 0:
                break
        crawler._stage_timings_ms["pool_extend_ms"] += int(
            (time.monotonic() - t_ext) * 1000
        )
        crawler.budget.recalled = len(pending_all)
        kw_stats.append(
            {
                "keyword": keyword,
                "raw_recalled": raw_n,
                "pending_for_filter": added,
                "supplement_rounds": supp_rounds,
                "supplement_raw_used": supp_raw_used,
                "pool_target_copied": False,
            }
        )
        crawler._ckpt("recall")
        crawler._emit_progress("recall", recalled=len(pending_all))
    return pending_all, disc, kw_stats


def finish_insight_response(
    crawler: Any,
    kept: Sequence[CandidateCard],
    disc: InsightDiscovery,
    *,
    kw_stats: Optional[List[Dict[str, Any]]] = None,
    budget: Optional[InsightBudget] = None,
    collection: Optional[InsightCollectResult] = None,
) -> SearchCrawlResponse:
    crawler.collected = cards_to_note_items(kept)
    if collection is not None:
        by_url = {row.card.url: row for row in collection.rows}
        for item in crawler.collected:
            row = by_url.get(item.url)
            if row is not None:
                item.comments = len(row.comments)
    status = ResearchStatus(
        code="ok" if crawler.collected else "insufficient_candidates",
        message=(
            "洞察采集完成" if crawler.collected else "洞察入口发现后没有可采集笔记"
        ),
        recalled=len(kept) + disc.excluded + disc.video + disc.invalid,
        preranked=0,
        deep_fetched=0,
        deep_accepted=len(crawler.collected),
        evidence_level="preliminary" if crawler.collected else "none",
    )
    resp = crawler._build_response(status)
    used = dict(resp.budget_used or {})
    used["insight_entry"] = disc.to_obs()
    if kw_stats:
        used["insight_keyword_stats"] = list(kw_stats)
    if budget is not None:
        used["insight_budget"] = budget.to_dict()
    if collection is not None:
        used["insight_collection"] = collection.settlement(
            kept=len(disc.kept),
            video=disc.video,
            invalid=disc.invalid,
            excluded=disc.excluded,
        )
    used.pop("candidate_pool_target", None)
    resp.budget_used = used
    return resp


async def crawl_insight(crawler: Any) -> SearchCrawlResponse:
    """洞察采集：发现 → 方向过滤 → 来源分组轮流 → 逐篇一级评论 → run 侧车。"""
    import time

    from playwright.async_api import async_playwright

    from app.services.research.adapters.opencli_adapter import OpenCLIRecallAdapter
    from app.services.xhs_playwright import (
        export_login_snapshots,
        login_hint,
        open_xhs_context,
        playwright_paths,
        profile_ready,
    )

    if not profile_ready():
        pw = playwright_paths()
        raise RuntimeError(
            "insight 需要 Playwright 登录态（持久化目录 "
            f"{pw.profile_dir.as_posix()} 或旧版 {pw.state_file.as_posix()}）。"
            + login_hint()
        )

    # 采集前置检查：浏览器桥断开时整轮采集会 91 篇全失败（真实故障），
    # 因此在这里检查并尝试自动恢复；失败只告警，不改变原有失败方式。
    from app.services.research.crawl_preflight import DEFAULT_MCP_PORT, run_preflight

    port = int(getattr(settings, "xhs_mcp_port", DEFAULT_MCP_PORT) or DEFAULT_MCP_PORT)
    pf = run_preflight(fix=True, mcp_port=port)
    for line in pf.lines:
        logger.info("insight crawl preflight %s", line)
    if not pf.ok:
        logger.warning(
            "insight crawl preflight 未通过（桥=%s, mcp=%s, opencli=%s）",
            pf.bridge_ok, pf.mcp_ok, pf.opencli_found,
        )

    adapter = OpenCLIRecallAdapter()
    pending: List[CandidateCard] = []
    disc = InsightDiscovery()
    kw_stats: List[Dict[str, Any]] = []

    t_setup = time.monotonic()
    async with async_playwright() as p:
        session = await open_xhs_context(p, headless=crawler.HEADLESS)
        context = session.context
        page = context.pages[0] if context.pages else await context.new_page()
        pw_login_ok = True
        try:
            await crawler._ensure_logged_in(page, context)
            if session.mode == "persistent":
                await export_login_snapshots(context)
        except RuntimeError as exc:
            pw_login_ok = False
            logger.warning("insight playwright login unavailable: %s", exc)
        crawler._stage_timings_ms["browser_setup_ms"] = int(
            (time.monotonic() - t_setup) * 1000
        )
        t_recall = time.monotonic()
        try:
            if pw_login_ok:
                pending, disc, kw_stats = await recall_insight_cards(crawler, page)
        finally:
            t_td = time.monotonic()
            await session.close()
            crawler._stage_timings_ms["browser_teardown_ms"] = int(
                (time.monotonic() - t_td) * 1000
            )
        crawler._stage_timings_ms["recall_ms"] = int(
            (time.monotonic() - t_recall) * 1000
        )

    if not pending:
        pending, disc, kw_stats = await _recall_opencli_fallback(crawler, adapter)

    brief = crawler._research_brief or crawler.request.research_brief
    # ⚠️ 必须用异步版：同步版会在事件循环里阻塞式调用 LLM（服务无响应）。
    t_filter = time.monotonic()
    filtered = await apply_direction_filter_async(pending, brief)
    # 耗时记录：入口方向过滤此前是串行同步调用，是整条链路最耗时的一环。
    crawler._stage_timings_ms["entry_filter_ms"] = int(
        (time.monotonic() - t_filter) * 1000
    )
    crawler._stage_timings_ms["entry_filter_cards"] = len(pending)
    merge_discovery(disc, filtered)
    disc.kept = interleave_by_source(
        filtered.kept, list(crawler.request.keywords or [])
    )
    budget = resolve_insight_budget(crawler.request)

    # 洞察路径的滚动参数（不改共享默认值，只在此处传参）。
    # 实测：一批评论懒加载约需 2~3 秒，1 秒等待 + 两次无增长即停
    # 会把「还在加载」误判为「已到底」（1212 条评论的笔记只留下 20 条）。
    _SCROLL_WAIT_SEC = 3.0
    _STALL_ROUNDS = 3

    # 进度回写用：已上报的「完成篇数 / 失败篇数」（用于换算增量）。
    _persist_ok = 0
    _persist_fail = 0

    # 正文缓存：同一 url 只取一次（第一次调用与 skip_open=True 的第二次调用共用）。
    # 只缓存正文，不参与任何采集/预算判断。
    bodies: Dict[str, str] = {}

    async def _body_for(url: str, session: str) -> str:
        cached = bodies.get(url)
        if cached:
            return cached
        body = ""
        try:
            from app.services.note_bundle_store import load_bundle_real_body

            body = load_bundle_real_body(url) or ""
        except Exception:  # noqa: BLE001
            body = ""
        if not body:
            body = await adapter.fetch_body_in_session(session=session)
        # ⚠️ 只缓存非空结果：页面尚未渲染时读到的是空串，
        #    缓存它会让后续重试永远拿不到正文。
        if body:
            bodies[url] = body
        return body

    async def _fetch(url, limit, *, session, skip_open):
        ok, texts, err, used_session = await _fetch_comments_with_retry(
            adapter,
            url,
            limit,
            session=session,
            skip_open=skip_open,
            per_scroll_wait_sec=_SCROLL_WAIT_SEC,
            stall_rounds=_STALL_ROUNDS,
            window_mode="foreground",
        )
        if ok:
            # 正文在**同一 session** 内顺便取走（不额外导航、不重开页面）。
            # 放在评论取到之后：页面此时已渲染完成，选择器才可能命中。
            # 取不到只留空，不影响评论采集。
            await _body_for(url, used_session)
        return ok, texts, err

    def _persist(collection: InsightCollectResult) -> None:
        nonlocal _persist_ok, _persist_fail
        run_id = str(getattr(crawler, "run_id", "") or "")
        if not run_id:
            return
        sidecar = build_insight_sidecar(
            run_id=run_id, budget=budget, disc=disc, collection=collection
        )
        try:
            from app.services.research.run_store import write_insight_comments

            write_insight_comments(run_id, sidecar)
        except Exception as exc:  # noqa: BLE001
            logger.warning("insight sidecar write failed err=%s", exc)
        # ⚠️ 进度回写：此前只写侧车文件，`status.json` 停在 "recall"，
        #    界面上看不出当前是在采评论（本次真实 run 已发生）。
        #    `on_progress` 的 comment_ok/fail 是**增量**语义 ⇒ 这里只传差值。
        d_ok, d_fail, _persist_ok, _persist_fail = comment_progress_delta(
            collection, _persist_ok, _persist_fail
        )
        if d_ok or d_fail:
            crawler._emit_progress("comments", comment_ok=d_ok, comment_fail=d_fail)

    _persist(InsightCollectResult())
    collection = await collect_insight_comments(
        disc.kept,
        budget,
        brief=brief,
        fetch_fn=_fetch,
        on_progress=_persist,
        release_fn=adapter.close_session,
    )
    _persist(collection)
    collection = await _cleanup_and_refill(
        collection, disc.kept, budget, brief, _fetch, release_fn=adapter.close_session
    )
    # 回填正文：只给**进入下游**的行（有有效评论）挂正文。
    # noise / empty / failed / unprocessed 的 comments 为空 ⇒ 不带正文。
    for row in collection.rows:
        if row.comments:
            row.body = bodies.get(row.card.url, "")
    _persist(collection)
    return finish_insight_response(
        crawler,
        disc.kept,
        disc,
        kw_stats=kw_stats,
        budget=budget,
        collection=collection,
    )


async def _cleanup_and_refill(
    collection: InsightCollectResult,
    queue: Sequence[CandidateCard],
    budget: InsightBudget,
    brief: Optional[ResearchBrief],
    fetch_fn,
    release_fn=None,
) -> InsightCollectResult:
    """清洗一轮 + 用腾出的额度补采一轮。**只做一次**，不循环。

    清洗只把无信息量的评论移入 ``excluded``（不丢弃），
    腾出的额度按原队列顺序补给此前 ``unprocessed`` 的笔记。
    """
    freed = 0
    for row in collection.rows:
        # 空 comments ⇒ 无内容可清洗（含 noise 行：其评论已在采集阶段移入 excluded）。
        if not row.comments:
            continue
        keep = await judge_comment_cleanup_async(row.comments, brief)
        if all(keep):
            continue
        kept = [c for c, k in zip(row.comments, keep) if k]
        dropped = [c for c, k in zip(row.comments, keep) if not k]
        row.comments = kept
        row.excluded = list(row.excluded) + dropped
        freed += len(dropped)
    collection.saved_comments -= freed
    if freed <= 0:
        return collection

    # ⚠️ 判「已采过」看**是否真的尝试过**（stop_reason 不是 unprocessed），
    #    而不是「还有没有评论」：整篇被删光时 comments 为空，但不得再采一遍。
    attempted = {
        id(r.card) for r in collection.rows if r.stop_reason != "unprocessed"
    }
    pending = [c for c in queue if id(c) not in attempted]
    if not pending:
        return collection
    refill_budget = InsightBudget(
        first_collect=budget.first_collect,
        per_note_cap=budget.per_note_cap,
        global_cap=freed,
    )
    logger.info("insight cleanup freed=%d pending=%d", freed, len(pending))
    extra = await collect_insight_comments(
        pending,
        refill_budget,
        brief=brief,
        fetch_fn=fetch_fn,
        release_fn=release_fn,
    )
    # 真正被补采到的卡片，其旧 unprocessed 占位行必须移除，否则同一篇两行、
    # unprocessed 也会被重复计数。
    refilled = {id(r.card) for r in extra.rows if r.stop_reason != "unprocessed"}
    collection.rows = [
        r
        for r in collection.rows
        if not (r.stop_reason == "unprocessed" and id(r.card) in refilled)
    ]
    # 补采时因额度耗尽而产生的 unprocessed 行，与既有占位行是同一件事
    # ⇒ 丢弃重复行，且不重复计数。
    had_unprocessed = {
        id(r.card) for r in collection.rows if r.stop_reason == "unprocessed"
    }
    deduped = []
    dropped_dup = 0
    for r in extra.rows:
        if r.stop_reason == "unprocessed" and id(r.card) in had_unprocessed:
            dropped_dup += 1
            continue
        deduped.append(r)
    collection.rows.extend(deduped)
    collection.saved_comments += extra.saved_comments
    collection.noise_stop += extra.noise_stop
    collection.empty += extra.empty
    collection.failed += extra.failed
    collection.partial += extra.partial
    collection.unprocessed += extra.unprocessed - len(refilled) - dropped_dup
    collection.continue_calls += extra.continue_calls
    return collection


async def _recall_opencli_fallback(
    crawler: Any, adapter: Any
) -> Tuple[List[CandidateCard], InsightDiscovery, List[Dict[str, Any]]]:
    kw_list = [str(k).strip() for k in (crawler.request.keywords or []) if str(k).strip()]
    seen_urls: Set[str] = set()
    seen_ids: Set[str] = set()
    pending_all: List[CandidateCard] = []
    disc = InsightDiscovery()
    kw_stats: List[Dict[str, Any]] = []
    cap = _raw_cap(crawler)
    for keyword in kw_list:
        if not crawler.budget.can_search():
            break
        if keyword not in crawler.used_keywords:
            crawler.used_keywords.append(keyword)
            crawler.budget.search_queries_used += 1
        result = await adapter.search(keyword, limit=cap or 24)
        if not result.success:
            continue
        cards: List[CandidateCard] = []
        for i, h in enumerate(result.hits, start=1):
            cards.append(
                CandidateCard(
                    url=h.url,
                    keyword=keyword,
                    author=h.author,
                    card_date=str(h.card_date) if h.card_date else None,
                    title=h.title,
                    list_likes=h.likes,
                    is_video=bool(h.is_video) if h.is_video is not None else False,
                    list_ord=i,
                    source_positions=[{"query": keyword, "list_ord": i}],
                )
            )
        batch_pending, batch_disc = split_recall_cards(
            cards, seen_urls=seen_urls, seen_ids=seen_ids
        )
        merge_discovery(disc, batch_disc)
        pending_all.extend(batch_pending)
        kw_stats.append(
            {
                "keyword": keyword,
                "raw_recalled": len(cards),
                "pending_for_filter": len(batch_pending),
                "backend": "opencli",
                "pool_target_copied": False,
            }
        )
        crawler.budget.recalled = len(pending_all)
    return pending_all, disc, kw_stats
