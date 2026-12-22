"""Hybrid 专属 Playwright body-only 串行正文采集。

设计约束（阶段三接入决策）：
- **仅供 `_crawl_hybrid` 调用**；不改 `_fetch_note_detail` / `_deep_fetch_opencli`
  等共享函数，其他采集入口行为完全不变。
- 串行执行（concurrency=1），首轮不引入并发。
- 正文只从真实详情节点提取；**不使用 og:description / meta description 兜底**，
  **不使用标题冒充正文**；正文为空即判失败。
- 不采集评论；不采集互动数据（Playwright og-meta 数字不可信）。
- 正文失败不调用 OpenCLI 兜底：如实记录失败并继续下一篇。
- 写入走 `upsert_body_only`：不覆盖已有互动数据、不清空已有评论。

B-4 复用来源：`data/debug/.../run_stage_b4_playwright_expand36.py`
（B-4 正文提取与标题解析逻辑，本模块按生产可复用方式移植）
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.models.schemas import NoteMetaMetrics
from app.services.note_bundle_store import extract_note_id, upsert_body_only
from app.services.research.models import CandidateCard

# ── 互动计数（阶段五 A4：提取实现已迁至 note_metrics_extractor，三入口共享）──
# 本模块保留同名常量作为兼容别名（历史测试从此处 import）。
from app.services.research.note_metrics_extractor import (  # noqa: F401
    AMBIGUOUS_LABELS,
    COLLECT_COUNT_SELECTOR,
    COMMENT_COUNT_SELECTOR,
    LIKE_COUNT_SELECTOR,
    ZERO_LABELS,
)
from app.services.research.note_metrics_extractor import (
    extract_metrics as _shared_extract_metrics,
)
from app.services.research.note_metrics_extractor import (
    extract_metrics_from_state as _shared_extract_metrics_from_state,
)
from app.services.research.note_metrics_extractor import (
    parse_count_text as _shared_parse_count_text,
)

# 正文选择器（与 XHSCrawler.DETAIL_CONTENT_SELECTORS 一致，B-4 已验证）
DETAIL_CONTENT_SELECTORS = [
    "#detail-desc",
    ".desc",
    ".note-text",
    "[id*='detail-desc']",
    ".note-content",
]

# ── 互动计数选择器 / 词表：已迁至 note_metrics_extractor（见上方 import）────

# 标题探测节点（优先真实标题节点，禁止用正文首句冒充）
TITLE_SELECTORS = [
    "#noteContainer #detail-title",
    "#detail-title",
    "#noteContainer .title",
]

# 单篇导航超时（毫秒）—— B-4 实测使用 20000
DEFAULT_GOTO_TIMEOUT_MS = 20_000
# 单篇整体超时（秒）—— 调用级可配，不使用全局常量
DEFAULT_PER_NOTE_TIMEOUT_SEC = 30.0
# 正文阶段墙钟预算（秒）—— 调用级可配；默认按 B-4 均值 2.33s/篇 × 40 篇估算留余量
DEFAULT_BODY_WALL_SEC = 300.0
# 剩余预算不足时不再启动新的一篇
MIN_REMAINING_FOR_NOTE_SEC = 5.0


def _overlap_ratio(a: str, b: str) -> Optional[float]:
    """短串在长串中的覆盖比例（B-4 用于拒绝「像正文」的标题）。"""
    aa = re.sub(r"\s+", "", a or "")
    bb = re.sub(r"\s+", "", b or "")
    if not aa or not bb:
        return None
    short, long = (aa, bb) if len(aa) <= len(bb) else (bb, aa)
    if len(short) <= 8:
        return 1.0 if short in long else 0.0
    hit = 0
    step = max(4, len(short) // 20)
    window = max(8, min(24, len(short)))
    total = 0
    for i in range(0, len(short) - window + 1, step):
        total += 1
        if short[i : i + window] in long:
            hit += 1
    return (hit / total) if total else None


def _parse_count_text(text: Optional[str]) -> Optional[int]:
    """解析单个互动计数文本（阶段五 A4 起实现迁至 note_metrics_extractor）。

    保留此薄封装以兼容历史 import 路径与既有测试。
    """
    return _shared_parse_count_text(text)


@dataclass
class BodyFetchStats:
    """body-only 采集统计（可观测，不伪装成功）。"""

    candidates: int = 0
    succeeded: int = 0
    failed: int = 0
    timed_out: int = 0
    unprocessed: int = 0
    empty_body: int = 0
    # 互动计数（阶段三第 4 项）
    metrics_complete: int = 0   # 三项全部解析成功
    metrics_unknown: int = 0    # 正文成功但互动计数不完整
    wall_budget_hit: bool = False
    elapsed_sec: float = 0.0
    wall_sec: float = DEFAULT_BODY_WALL_SEC
    per_note_timeout_sec: float = DEFAULT_PER_NOTE_TIMEOUT_SEC
    per_note: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class BodyFetchResult:
    """body-only 采集结果：只含正文与标题，不含评论。"""

    note_id: str
    url: str
    title: str
    raw_content: str
    author: Optional[str] = None
    keyword_used: Optional[str] = None
    title_strategy: str = ""
    content_from_selector: bool = False
    ok: bool = False
    error: Optional[str] = None
    timed_out: bool = False
    elapsed_ms: Optional[float] = None
    # ── 互动计数（阶段三第 4 项）────────────────────────────────────────
    # metrics_complete: 三项是否全部成功解析（True 才可写入 Bundle）
    metrics_complete: bool = False
    likes: Optional[int] = None
    collects: Optional[int] = None
    comments: Optional[int] = None
    # 原始文本，用于诊断（不参与业务判断）
    metrics_raw: Dict[str, Optional[str]] = field(default_factory=dict)
    # 计数来源：dom | dom+state
    metrics_source: str = ""
    # ── 临时诊断：各阶段耗时（毫秒）──────────────────────────────────
    # ⚠️ **仅测量用**：用于定位单篇耗时构成。
    #    ⚠️ **不含任何敏感内容**（无 Cookie / 凭据 / 正文 / 标题）。
    #    ⚠️ 键：goto | sleep | popup | body | title | author | metrics
    stage_ms: Dict[str, float] = field(default_factory=dict)
    # 命中的正文选择器序号（-1 = 未命中）—— 诊断用，不含内容
    body_selector_index: int = -1
    # 是否找到弹窗并关闭（诊断用）
    popup_found: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class HybridBodyFetcher:
    """Hybrid 专属：Playwright 串行 body-only 正文采集。

    只负责正文；不采评论、不采互动、不做兜底。
    """

    def __init__(
        self,
        *,
        per_note_timeout_sec: float = DEFAULT_PER_NOTE_TIMEOUT_SEC,
        wall_sec: float = DEFAULT_BODY_WALL_SEC,
        goto_timeout_ms: int = DEFAULT_GOTO_TIMEOUT_MS,
        write_bundle: bool = True,
    ) -> None:
        self.per_note_timeout_sec = float(per_note_timeout_sec)
        self.wall_sec = float(wall_sec)
        self.goto_timeout_ms = int(goto_timeout_ms)
        self.write_bundle = bool(write_bundle)
        self.stats = BodyFetchStats(
            wall_sec=self.wall_sec,
            per_note_timeout_sec=self.per_note_timeout_sec,
        )

    # ------------------------------------------------------------------
    # DOM helpers（不依赖 XHSCrawler 实例，避免改动共享函数）
    # ------------------------------------------------------------------

    async def _safe_text(self, element, selector: str) -> Optional[str]:
        try:
            loc = element.locator(selector).first
            if await loc.count() > 0:
                text = await loc.inner_text()
                return text.strip() if text and text.strip() else None
        except Exception:
            pass
        return None

    async def _safe_text_candidates(
        self, element, selectors: Sequence[str]
    ) -> Optional[str]:
        for sel in selectors:
            text = await self._safe_text(element, sel)
            if text:
                return text
        return None

    async def _safe_text_candidates_idx(
        self, element, selectors: Sequence[str]
    ) -> Tuple[Optional[str], int]:
        """同 ``_safe_text_candidates``，但**额外**返回命中的选择器序号。

        ⚠️ **临时诊断用**：序号用于反推「试了几个选择器才命中」——
        不额外增加 Playwright 调用次数（复用同一轮探测）。
        ⚠️ 未命中返回 ``(None, -1)``。
        """
        for idx, sel in enumerate(selectors):
            text = await self._safe_text(element, sel)
            if text:
                return text, idx
        return None, -1

    # ------------------------------------------------------------------
    # 互动计数来源 2：window.__INITIAL_STATE__（结构化，hydration 前即可读）
    # ------------------------------------------------------------------

    async def _extract_metrics_from_state(
        self, page, *, expected_note_id: str = ""
    ) -> Dict[str, Any]:
        """从 ``window.__INITIAL_STATE__`` 读取当前笔记的 interactInfo。

        阶段五 A4：实现已迁至 ``note_metrics_extractor.extract_metrics_from_state``
        （三采集入口共享单一真源）。此处保留薄封装以兼容既有调用与测试。
        """
        return await _shared_extract_metrics_from_state(
            page, expected_note_id=expected_note_id
        )

    async def _meta_content(self, page, selector: str) -> Optional[str]:
        try:
            loc = page.locator(selector)
            if await loc.count() > 0:
                return await loc.first.get_attribute("content")
        except Exception:
            pass
        return None

    async def _dismiss_popups(self, page) -> bool:
        """关闭可能遮挡内容的弹窗。

        ⚠️ **临时诊断**：返回是否真的找到并关闭了弹窗
        （诊断「弹窗处理耗时」是否真的产生开销）。
        """
        for selector in (
            ".close-btn",
            ".modal-close",
            "[class*='close-icon']",
            "button.close",
        ):
            try:
                btn = page.locator(selector).first
                if await btn.count() == 0:
                    continue
                if not await btn.is_visible(timeout=500):
                    continue
                await btn.click(timeout=2000)
                await asyncio.sleep(0.3)
                return True
            except Exception:
                continue
        return False

    # ------------------------------------------------------------------
    # 标题解析（移植 B-4 逻辑：绝不把正文首句当作标题）
    # ------------------------------------------------------------------

    async def _resolve_title(self, page, body: str) -> Dict[str, Any]:
        probes: Dict[str, Any] = {}

        detail_title = (
            await self._safe_text_candidates(page, TITLE_SELECTORS) or ""
        ).strip()
        probes["detail_title"] = detail_title[:200] if detail_title else ""

        og = await self._meta_content(page, "meta[property='og:title']") or ""
        og = re.sub(r"\s*[-–—]\s*小红书.*$", "", og.strip())
        probes["og_title"] = og[:200] if og else ""

        doc = await page.title()
        doc = re.sub(r"\s*[-–—]\s*小红书.*$", "", (doc or "").strip())
        doc = doc.split("\n")[0].strip()
        probes["document_title"] = doc[:200] if doc else ""

        chosen = ""
        strategy = "unknown_empty"
        if detail_title and detail_title != "未命名":
            chosen = detail_title[:100]
            strategy = "detail_title"
        elif og and og not in ("未命名", "小红书"):
            # og 把整段正文塞进标题时拒绝
            if body and len(og) >= 40 and _overlap_ratio(og, body):
                if (_overlap_ratio(og, body) or 0.0) >= 0.85:
                    chosen = ""
                    strategy = "og_title_rejected_body_like"
                    probes["og_rejected"] = True
                else:
                    chosen = og[:100]
                    strategy = "og_title"
            else:
                chosen = og[:100]
                strategy = "og_title"
        elif doc and doc not in ("未命名", "小红书"):
            # document.title 像正文开头时拒绝
            if doc and body:
                body_compact = re.sub(r"\s+", "", body)
                doc_compact = re.sub(r"\s+", "", doc)
                if len(doc_compact) >= 20 and body_compact.startswith(
                    doc_compact[: min(40, len(doc_compact))]
                ):
                    chosen = ""
                    strategy = "document_title_rejected_body_prefix"
                else:
                    chosen = doc[:100]
                    strategy = "document_title"
            elif doc:
                chosen = doc[:100]
                strategy = "document_title"
        else:
            chosen = ""
            strategy = "unknown_empty"

        return {
            "title": chosen,
            "note_item_title": chosen if chosen else "未命名",
            "title_strategy": strategy,
            "title_probes": probes,
            "title_unknown": not bool(chosen),
        }

    # ------------------------------------------------------------------
    # 互动计数提取（阶段三第 4 项）
    # ------------------------------------------------------------------

    async def _extract_metrics(
        self, page, *, expected_note_id: str = ""
    ) -> Dict[str, Any]:
        """从详情页提取三项互动计数（DOM 优先 + state 兜底 + 身份校验）。

        阶段五 A4：实现已迁至 ``note_metrics_extractor.extract_metrics``
        （三采集入口共享单一真源）。此处保留薄封装以兼容既有调用与测试。
        """
        return await _shared_extract_metrics(
            page, expected_note_id=expected_note_id
        )

    # ------------------------------------------------------------------
    # 单篇采集
    # ------------------------------------------------------------------

    async def fetch_one(self, page, card: CandidateCard) -> BodyFetchResult:
        """采集单篇正文。失败返回 ok=False，不抛异常。

        ⚠️ **临时诊断**：本方法内记录各阶段耗时（``result.stage_ms``）。
            ⚠️ **纯观测**：不改变任何等待、选择器、并发或超时行为。
            ⚠️ **不含敏感内容**：只有毫秒数与选择器序号。
        """
        url = (card.url or "").strip()
        expected_nid = extract_note_id(url, fallback="")
        t0 = time.perf_counter()
        # ⚠️ 临时诊断：阶段计时器（仅测量，不参与任何业务判断）
        _st: Dict[str, float] = {}
        _mark = time.perf_counter
        result = BodyFetchResult(
            note_id=expected_nid,
            url=url,
            title="",
            raw_content="",
            author=card.author,
            keyword_used=card.keyword,
        )

        try:
            _t = _mark()
            await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=self.goto_timeout_ms,
            )
            _st["goto"] = round((_mark() - _t) * 1000, 1)

            _t = _mark()
            await asyncio.sleep(random.uniform(0.25, 0.5))
            _st["sleep"] = round((_mark() - _t) * 1000, 1)

            _t = _mark()
            _popup_found = await self._dismiss_popups(page)
            _st["popup"] = round((_mark() - _t) * 1000, 1)
            result.popup_found = bool(_popup_found)

            # 正文：只用真实详情节点；**不**做 meta description 兜底
            _t = _mark()
            content, _body_sel_idx = await self._safe_text_candidates_idx(
                page, DETAIL_CONTENT_SELECTORS
            )
            content = content or ""
            _st["body"] = round((_mark() - _t) * 1000, 1)
            body = content.strip()
            result.content_from_selector = bool(body)
            result.body_selector_index = _body_sel_idx

            _t = _mark()
            title_info = await self._resolve_title(page, body)
            _st["title"] = round((_mark() - _t) * 1000, 1)
            result.title = title_info["title"]
            result.title_strategy = title_info["title_strategy"]

            if not body:
                # 正文为空 → 判失败，不伪造（不用标题/description 兜底）
                result.error = "empty_real_body"
                result.stage_ms = _st
                result.elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
                return result

            # 作者（页面优先，回退候选卡）
            _t = _mark()
            author_page = await self._safe_text_candidates(
                page, [".username", ".author-wrapper .name", "#noteContainer .username"]
            )
            _st["author"] = round((_mark() - _t) * 1000, 1)
            result.author = author_page or card.author

            # ── 互动计数（阶段三第 4 项）：同一次导航内提取 ──
            # 三项全部成功才 complete=True；任一项无法识别 → unknown
            # expected_note_id 用于 state 来源的身份校验（防跨笔记错配）
            _t = _mark()
            try:
                m = await self._extract_metrics(
                    page, expected_note_id=result.note_id or ""
                )
            except Exception:
                m = {
                    "complete": False,
                    "likes": None,
                    "collects": None,
                    "comments": None,
                    "raw": {},
                }
            _st["metrics"] = round((_mark() - _t) * 1000, 1)
            result.metrics_complete = bool(m.get("complete"))
            result.likes = m.get("likes")
            result.collects = m.get("collects")
            result.comments = m.get("comments")
            result.metrics_raw = dict(m.get("raw") or {})
            result.metrics_source = str(m.get("source") or "")

            result.raw_content = body
            result.ok = True
            result.stage_ms = _st
            result.elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            return result

        except asyncio.TimeoutError:
            result.ok = False
            result.timed_out = True
            result.error = "timeout"
            result.stage_ms = _st
            result.elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            return result
        except Exception as e:
            result.ok = False
            result.error = f"{type(e).__name__}: {e}"[:300]
            result.stage_ms = _st
            result.elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            return result

    # ------------------------------------------------------------------
    # 串行批量采集
    # ------------------------------------------------------------------

    async def fetch_serial(
        self,
        page,
        cards: Sequence[CandidateCard],
        *,
        on_result=None,
    ) -> List[BodyFetchResult]:
        """串行采集；单篇失败继续下一篇；墙钟耗尽后剩余记为 unprocessed。

        失败**不会**调用 OpenCLI 兜底。
        """
        cards = list(cards)
        self.stats.candidates = len(cards)
        t0 = time.monotonic()
        results: List[BodyFetchResult] = []

        def _remaining() -> float:
            return self.wall_sec - (time.monotonic() - t0)

        for idx, card in enumerate(cards):
            rem = _remaining()
            if rem < MIN_REMAINING_FOR_NOTE_SEC:
                self.stats.wall_budget_hit = True
                self.stats.unprocessed += len(cards) - idx
                break

            try:
                res = await asyncio.wait_for(
                    self.fetch_one(page, card),
                    timeout=self.per_note_timeout_sec,
                )
            except asyncio.TimeoutError:
                res = BodyFetchResult(
                    note_id=extract_note_id(card.url or "", fallback=""),
                    url=(card.url or "").strip(),
                    title="",
                    raw_content="",
                    author=card.author,
                    keyword_used=card.keyword,
                    ok=False,
                    timed_out=True,
                    error="per_note_timeout",
                )
            except Exception as e:
                res = BodyFetchResult(
                    note_id=extract_note_id(card.url or "", fallback=""),
                    url=(card.url or "").strip(),
                    title="",
                    raw_content="",
                    author=card.author,
                    keyword_used=card.keyword,
                    ok=False,
                    error=f"{type(e).__name__}: {e}"[:300],
                )

            if res.ok:
                self.stats.succeeded += 1
                if res.metrics_complete:
                    self.stats.metrics_complete += 1
                else:
                    self.stats.metrics_unknown += 1
                if self.write_bundle:
                    try:
                        # 只有取得完整三项计数时才传 metrics；
                        # 不传 → upsert_body_only 保留已有互动数据与标记
                        metrics = None
                        if res.metrics_complete:
                            metrics = NoteMetaMetrics(
                                likes=int(res.likes or 0),
                                collects=int(res.collects or 0),
                                comments=int(res.comments or 0),
                            )
                        upsert_body_only(
                            url=res.url,
                            title=res.title,
                            raw_content=res.raw_content,
                            author=res.author,
                            keyword_used=res.keyword_used,
                            note_id=res.note_id or None,
                            metrics=metrics,
                        )
                    except Exception as e:
                        res.ok = False
                        res.error = f"bundle_save_failed: {e}"[:300]
                        self.stats.succeeded -= 1
                        self.stats.failed += 1
            else:
                self.stats.failed += 1
                if res.timed_out:
                    self.stats.timed_out += 1
                if res.error == "empty_real_body":
                    self.stats.empty_body += 1

            results.append(res)
            self.stats.per_note.append(
                {
                    "index": idx + 1,
                    "note_id": res.note_id,
                    "url": res.url,
                    "ok": res.ok,
                    "timed_out": res.timed_out,
                    "error": res.error,
                    "content_chars": len(res.raw_content or ""),
                    "title": (res.title or "")[:80],
                    "title_strategy": res.title_strategy,
                    "metrics_complete": res.metrics_complete,
                    "likes": res.likes,
                    "collects": res.collects,
                    "comments": res.comments,
                    "metrics_raw": res.metrics_raw,
                    "metrics_source": res.metrics_source,
                    "elapsed_ms": res.elapsed_ms,
                    # ⚠️ **临时诊断**：分阶段耗时 + 命中序号（不含敏感内容）
                    "stage_ms": dict(res.stage_ms or {}),
                    "body_selector_index": res.body_selector_index,
                    "popup_found": res.popup_found,
                }
            )
            if on_result is not None:
                try:
                    on_result(res)
                except Exception:
                    pass

        self.stats.elapsed_sec = round(time.monotonic() - t0, 2)
        return results
