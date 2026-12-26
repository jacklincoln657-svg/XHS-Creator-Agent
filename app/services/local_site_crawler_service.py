import asyncio
import inspect
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set
from urllib.parse import quote


def _console_print(msg: str, flush: bool = False) -> None:
    """Print without crashing Windows GBK consoles (emoji / rare symbols in titles)."""
    try:
        print(msg, flush=flush)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "gbk"
        print(
            msg.encode(enc, errors="replace").decode(enc, errors="replace"),
            flush=flush,
        )

# 固定 Playwright 浏览器目录，避免落到 Cursor 沙箱缓存
_ms_pw = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
if _ms_pw.is_dir() and "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_ms_pw)

from playwright.async_api import async_playwright, Page, BrowserContext

from app.models.schemas import (
    SearchCrawlRequest,
    SearchCrawlResponse,
    NoteItem,
    ResearchBrief,
)
from app.services.research import (
    CandidateCard,
    CandidatePool,
    budget_from_tier,
    evidence_level,
)
from app.services.research.deeprank import brief_relevance_signals
from app.services.research.prerank import (
    build_keyword_coverage,
    build_round_robin_allocation,
    select_candidates_platform_order,
    select_candidates_round_robin,
    serialize_recall_pool,
)
from app.services.research.checkpoint import save_checkpoint
from app.services.research.models import CheckpointState, ResearchStatus
from app.services.xhs_playwright import (
    BROWSER_PROFILE_DIR,
    COOKIES_FILE,
    STATE_FILE,
    export_login_snapshots,
    login_hint,
    open_xhs_context,
    playwright_paths,
    profile_ready,
)
# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

XHS_BASE = "https://www.xiaohongshu.com"
# STATE_FILE / COOKIES_FILE / BROWSER_PROFILE_DIR 见 xhs_playwright（对外保持可 import）

INVALID_AD_WORDS = ["商单", "广告", "投放合作", "品牌合作"]
VIDEO_TYPE_KEYWORDS = ["视频", "直播", "合集"]


# ---------------------------------------------------------------------------
# Crawler
# ---------------------------------------------------------------------------

class XHSCrawler:
    """
    Two-phase crawler for real xiaohongshu.com.

    Phase 1 – Search pages: collect card URLs, skip video cards, pre-filter by date.
    Phase 2 – Detail pages: extract all data from detail page as single source of truth.
    Filters: 图文-only, comments > threshold, within 1 year, relevant topic.
    """

    # ---------- Search-page selectors ----------
    CARD_SELECTOR      = "section.note-item"
    CARD_LINK_SELECTOR = "a.cover"
    CARD_AUTHOR_SELECTOR = ".author"
    CARD_DATE_SELECTOR   = ".time"
    CARD_TITLE_SELECTORS = [
        ".footer .title", ".title span", ".title", "[class*='title'] span",
    ]
    CARD_LIKE_SELECTORS = [
        ".like-wrapper .count", ".count", "[class*='like'] .count",
    ]
    VIDEO_CARD_SELECTORS = [
        ".video-badge", ".play-icon", ".duration", "[class*='video-mark']",
    ]

    # ---------- Detail page selectors ----------
    DETAIL_CONTENT_SELECTORS = [
        "#detail-desc",
        ".desc",
        ".note-text",
        "[id*='detail-desc']",
        ".note-content",
    ]
    DETAIL_DATE_SELECTORS   = [".bottom-container .date", ".note-header .date", ".date", "time"]
    DETAIL_TAG_SELECTORS    = ["#detail-desc .tag", "#hash-tag", ".tag", "a.tag"]

    # Counts from Open Graph meta tags (most reliable)
    META_COMMENT = "meta[name='og:xhs:note_comment']"
    META_LIKE    = "meta[name='og:xhs:note_like']"
    META_COLLECT = "meta[name='og:xhs:note_collect']"

    POPUP_CLOSE_SELECTORS = [
        ".close-btn", ".modal-close", "[class*='close-icon']", "button.close",
    ]

    def __init__(
        self,
        request: SearchCrawlRequest,
        *,
        run_id: Optional[str] = None,
        on_progress: Optional[Callable[..., None]] = None,
        on_blocking_io: Optional[Callable[[], None]] = None,
    ):
        self.request = request
        self.collected: List[NoteItem] = []
        self.seen_urls: Set[str] = set()
        self.used_keywords: List[str] = []
        self._collect_lock = asyncio.Lock()
        tier = (request.budget_tier or "standard").lower()
        if tier not in ("fast", "standard", "deep"):
            tier = "standard"
        self.budget = budget_from_tier(tier)  # type: ignore[arg-type]
        # ── 采集预算档位（crawl_depth）────────────────────────────────
        # quick  = 候选池 48 + 正文墙钟 300s（省 LLM 评估成本）
        # standard = 候选池 90 + 正文墙钟 400s（正文入库更完整）
        # ⚠️ 与 `budget_tier` 语义不同，不可混用：`budget_tier` 控制
        #    搜索次数/详情读取量，`crawl_depth` 控制候选池与正文墙钟。
        self._crawl_depth = (getattr(request, "crawl_depth", None) or "standard").lower()
        if self._crawl_depth not in ("quick", "standard"):
            self._crawl_depth = "standard"
        self.pool = CandidatePool()
        self.deep_fetched_notes: List[NoteItem] = []
        self.run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
        self._on_progress = on_progress
        self._on_blocking_io = on_blocking_io
        self._research_brief: Optional[ResearchBrief] = request.research_brief
        self._last_opencli_deep_stats: dict = {}
        # 阶段三：Hybrid 专属 Playwright body-only 采集统计
        self._body_fetch_stats: dict = {}
        # 阶段三第 4 项：本次采集互动计数未知的笔记 URL 集合
        # （正文成功但三项计数无法解析 → 不得以「真实 0」进入 DeepRank 互动排序）
        self._note_metrics_unknown: set = set()
        # 阶段三第 4 项：互动未知笔记的观测（写入 budget_used，便于诊断）
        self._note_metrics_unknown_obs: dict = {}
        # 阶段三第 6 项：筛选后评论采集观测（写入 budget_used）
        self._comment_fetch_obs: dict = {}
        # 阶段六 A6-11：采集后评论分析观测（写入 budget_used.comment_analysis）
        self._comment_analysis_obs: dict = {}
        # 阶段六 A6-11：下游打捞通道观测（写入 budget_used.material_gate.downstream）
        self._downstream_salvage_obs: dict = {}
        # 阶段四 B：v7 单维相关性筛选观测（写入 budget_used.material_gate）
        self._material_gate_obs: dict = {}
        # 阶段三：Round-robin 名额分配观测（仅 Hybrid 使用）
        self._round_robin_alloc_obs: dict = {}
        # M10b：PreRank 两阶段分配诊断（写入 budget_used.keyword_coverage）
        self._keyword_coverage: dict = {}
        self._prerank_phase_stats: dict = {}
        # 阶段五 A5-3：候选漏斗六级计数观测（写入 budget_used.candidate_funnel）
        # 语义铁律：**未评估 ≠ v7 判 low**。四类"未进入 v7"必须分别归位，
        # 不得混为一谈，也不得被表述为"v7 已筛掉"。
        self._candidate_funnel: dict = {}
        # 阶段六 A6-2：有效候选池配额统计（每词目标/实际/跳过重复/未达标原因）
        self._keyword_pool_stats: list = []
        # 阶段六 A6-2：候选池配额目标（全局唯一有效候选数）
        # ⚠️ `0` 表示「走默认常量 A6_POOL_TARGET(=90)」；quick 档显式赋 48。
        self._candidate_pool_target: int = (
            self.QUICK_POOL_TARGET if self._crawl_depth == "quick" else 0
        )
        # 阶段六 A6-3：正文前移统计（尝试/成功/复用/失败）
        self._body_prefetch_stats: dict = {}
        # O1/O2/漏斗观测：召回全池 / PreRank 入选与未入选 / v7 筛选决策（写入 budget_used；不改筛选）
        # 阶段五 A3：`_deeprank_obs` 恒为空（三入口统一到 v7 后不再产出 DeepRank 统计），
        # 保留字段仅为兼容既有消费方。
        self._prerank_selected_obs: list = []
        self._recall_pool_obs: list = []
        self._prerank_decisions_obs: list = []
        self._deeprank_obs: dict = {}
        # 阶段真实耗时（毫秒）；由单调时钟测量，写入 budget_used / progress
        # recall_ms 语义（兼容）：登录完成后 → 含各关键词搜索 + pool.extend + checkpoint + session.close
        self._stage_timings_ms: dict = {
            "browser_setup_ms": 0,
            "recall_ms": 0,
            "pool_extend_ms": 0,
            "checkpoint_ms": 0,
            "browser_teardown_ms": 0,  # 亦含于 recall_ms；单独拆出便于对比
            "prerank_ms": 0,
            "deep_fetch_ms": 0,
            # 阶段五 A3：`deeprank_ms` 键已移除（三入口统一到 v7 后不再有 DeepRank 评分阶段）。
            # 筛选阶段耗时统一记在 `material_gate_ms`（= v7 筛选耗时）。
            # 旧键 `deeprank_ms` 的消费方仅两个测试文件（手写字面量），无外部契约依赖。
            "material_gate_ms": 0,
            # 入口方向过滤（洞察链）：篇数与耗时。此前是串行同步调用，
            # 是整条链路最耗时的一环，单独记录便于对比并发前后的差异。
            "entry_filter_ms": 0,
            "entry_filter_cards": 0,
            "recall_keywords_ms": [],  # [{keyword, goto_ms, wait_ms, parse_ms, elapsed_ms, backend}, ...]
        }

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    # 后台无头采集；详情并发由 ResearchBudget 控制
    HEADLESS = True

    def _v7_gate_kwargs(self) -> dict:
        """v7 筛选所需的**门槛参数**（来源、默认值、类型保持不变）。

        阶段五 A3：三个入口统一到 v7 后，DeepRank 词表派生（relevance_terms /
        exclude_terms / anchor_terms / form_cues / retrieval_policy）不再被生产
        代码消费 —— v7 的相关性判断由 LLM 基于 ResearchBrief 完成，不需要词表。
        但显式互动门槛与数量上限仍需保留 —— 本方法只提供这些参数。

        参数来源、默认值与类型与原 `_deeprank_kwargs()` 保持一致。
        """
        return {
            "min_likes": int(self.request.min_likes or 0),
            "min_favorites": int(self.request.min_favorites or 0),
            "min_comments": int(self.request.min_comments or 0),
            "target_count": int(self.request.target_count or 0),
        }

    def _downstream_salvage_enabled(self) -> bool:
        """阶段六 A6-11：是否启用下游打捞通道。

        默认**开启**（该通道不改动 v7 任何结论，只产出附加候选）。
        可通过请求字段 ``enable_downstream_salvage`` 显式关闭。
        """
        raw = getattr(self.request, "enable_downstream_salvage", None)
        if raw is None:
            return True
        return bool(raw)

    async def _apply_v7_filter(
        self,
        raw_notes: List[NoteItem],
        *,
        ranked_order: Optional[List[str]] = None,
        unknown_notes: Optional[List[NoteItem]] = None,
    ) -> List[NoteItem]:
        """用 v7 单维相关性筛选候选，返回入选的原始 NoteItem 子集。

        阶段五 A3：**三个采集入口统一使用本方法**（此前只有 hybrid 用 v7）。

        规则（阶段四已确定，三入口一致）：
        - 所有 raw_notes（互动已知 + 未知）都参与 v7 相关性判断；
        - v7 high/medium 保留、low 排除；incomplete/failed 不折算为 low；
        - 互动数据不进入 LLM 判断；
        - 排序由 v7 select_candidates 唯一负责；
        - unknown 不得当成真实 0，也不得在相关性判断前被排除；
        - 用户显式 min_* 门槛保留，但在相关性判断**之后**执行，
          unknown 无法满足显式数值门槛；
        - 数量上限 min(20, target_count)。

        无 Brief（仅可能出现在手工构造请求的测试/脚本场景）：
        返回空候选 + 记录 `research_brief_missing` / `all_failed=True`，
        **不回退 DeepRank**（不引入第二套筛选语义）。

        副作用：
        - 写 `self._material_gate_obs`（v7 观测）
        - 清空 `self._deeprank_obs`（三入口统一后不再产出 DeepRank 统计）
        """
        gate_kwargs = self._v7_gate_kwargs()
        unknown_notes = unknown_notes or []
        has_engagement_gate = bool(
            gate_kwargs["min_likes"]
            or gate_kwargs["min_favorites"]
            or gate_kwargs["min_comments"]
        )

        brief_for_gate = self.request.research_brief or self._research_brief
        if brief_for_gate is None:
            # 无 Brief → 无法做相关性判断；不伪造结论，明确记为技术失败
            accepted: List[NoteItem] = []
            self._material_gate_obs = {
                "evaluated_count": 0,
                "selected_count": 0,
                "rejected_count": len(raw_notes),
                "high_count": 0,
                "medium_count": 0,
                "low_count": 0,
                "incomplete_count": 0,
                "failed_count": len(raw_notes),
                "over_cap_count": 0,
                "unknown_metrics_count": len(unknown_notes),
                "material_gate_elapsed_sec": 0.0,
                "gate_rejected_count": 0,
                "bundle_missing_count": 0,
                "bundle_error_count": 0,
                "lookup_failed_count": 0,
                "duplicate_url_count": 0,
                "all_failed": True,
                "min_likes": gate_kwargs["min_likes"],
                "min_favorites": gate_kwargs["min_favorites"],
                "min_comments": gate_kwargs["min_comments"],
                "max_n": 0,
                "target_count": gate_kwargs["target_count"],
                "error": "research_brief_missing",
                "per_note_elapsed_ms": [],
                "rejects": [],
                "selected": [],
            }
        else:
            from app.services.research.hybrid_material_selector import (
                select_by_v7,
            )

            # select_by_v7 内部逐篇同步调用 LLM，放到工作线程以免阻塞事件循环
            def _run_v7():
                return select_by_v7(
                    raw_notes,
                    brief=brief_for_gate,
                    ranked_order=ranked_order,
                    target_count=gate_kwargs["target_count"],
                    min_likes=gate_kwargs["min_likes"],
                    min_favorites=gate_kwargs["min_favorites"],
                    min_comments=gate_kwargs["min_comments"],
                    enable_downstream=self._downstream_salvage_enabled(),
                    # ⚠️ 模块 C · P2 · 2.4：洞察路径 ⇒ 换用洞察筛选 prompt。
                    # ⚠️ 创作路径 ⇒ 缺省 None ⇒ **行为逐字节不变**。
                    research_path=str(
                        getattr(self.request, "research_path", "") or ""
                    ).strip().lower() or None,
                )

            sel = await asyncio.to_thread(_run_v7)
            accepted = sel.notes
            self._material_gate_obs = sel.observation.to_dict()
            # 阶段六 A6-11：下游打捞观测挂在 material_gate.downstream 下，
            # 与 v7 本身的观测分开，便于对比「v7 排除 vs 下游捞回」。
            # 用 getattr 兼容旧版 / 测试替身（可能没有该字段）。
            _ds_obs = getattr(sel, "downstream_observation", None) or {}
            if _ds_obs:
                self._material_gate_obs["downstream"] = _ds_obs
                self._downstream_salvage_obs = _ds_obs
                _console_print(
                    f"  [Downstream] 候选 {_ds_obs.get('candidate_count')} "
                    f"→ 打捞 {_ds_obs.get('salvaged_count')} "
                    f"(v7 结论不受影响)"
                )

        # 三入口统一到 v7 后，不再产出 DeepRank 评分统计
        self._deeprank_obs = {}

        # 互动未知笔记：已参与 v7 相关性判断；无 min_* 时可正常入选，
        # 排序位于已知互动之后；设了 min_* 时无法满足数值门槛 → 不入选。
        if unknown_notes:
            self._note_metrics_unknown_obs = {
                "count": len(unknown_notes),
                "urls": [n.url for n in unknown_notes][:20],
                "reason": (
                    "engagement_gate_active" if has_engagement_gate
                    else "participated_in_relevance_gate_ranked_as_unknown"
                ),
            }
            _console_print(
                f"  [MaterialGate v7] 互动未知 {len(unknown_notes)} 篇已参与相关性判断"
                f"（未冒充真实零互动）"
            )
            if has_engagement_gate:
                _console_print(
                    "  [MaterialGate v7] 因设置了互动门槛，未知互动笔记无法满足数值门槛"
                )
        else:
            self._note_metrics_unknown_obs = {"count": 0}

        _console_print(
            f"  [MaterialGate v7] 评估 {self._material_gate_obs.get('evaluated_count')} "
            f"入选 {len(accepted)} "
            f"(high={self._material_gate_obs.get('high_count')} "
            f"medium={self._material_gate_obs.get('medium_count')} "
            f"low={self._material_gate_obs.get('low_count')} "
            f"incomplete={self._material_gate_obs.get('incomplete_count')} "
            f"failed={self._material_gate_obs.get('failed_count')})"
        )
        return accepted

    def _retrieval_policy(self):
        from app.services.retrieval_policy import (
            brief_compatible_with_policy,
            resolve_policy,
        )

        policy = resolve_policy(self.request)
        if policy is None:
            return None
        brief = self.request.research_brief or self._research_brief
        if not brief_compatible_with_policy(brief, policy):
            return None
        return policy

    def _prerank_topic_words(self) -> list:
        """PreRank 标题加分用词：显式 topic_words 优先，否则用 Brief 锚点。"""
        tw = [w for w in (self.request.topic_words or []) if (w or "").strip()]
        if tw:
            return tw
        sig = brief_relevance_signals(
            self.request.research_brief or self._research_brief
        )
        return list(sig["anchors"] or sig["relevance_terms"] or [])

    def _apply_intent_gate(self) -> None:
        """真实检索前意图门禁；失败抛 IntentAnalysisError / RetrievalGateError。"""
        if self.request.skip_intent_gate:
            self._research_brief = self.request.research_brief
            return
        from app.services.intent_analyzer import (
            apply_brief_keywords_to_request,
            assert_brief_allows_retrieval,
            persist_brief_trace,
            resolve_research_brief_for_crawl,
        )

        brief, composed = resolve_research_brief_for_crawl(self.request)
        assert_brief_allows_retrieval(brief)
        gated = apply_brief_keywords_to_request(self.request, brief)
        # 避免后端路径重复调 LLM；Brief 与 keywords 已写入 request
        data = gated.model_dump()
        data["skip_intent_gate"] = True
        # 保留已注入 CreatorMemory 的 brief（否则注入结果会被未注入版本覆盖）
        enriched_brief = getattr(gated, "research_brief", None) or brief
        data["research_brief"] = enriched_brief
        self.request = SearchCrawlRequest.model_validate(data)
        self._research_brief = enriched_brief
        # 预算按最终 request 重建（keywords 可能已变，tier 不变）
        tier = (self.request.budget_tier or "standard").lower()
        if tier not in ("fast", "standard", "deep"):
            tier = "standard"
        self.budget = budget_from_tier(tier)  # type: ignore[arg-type]
        path = persist_brief_trace(
            composed_query=composed,
            brief=brief,
            source="XHSCrawler.crawl",
            effective_keywords=list(self.request.keywords),
        )
        _console_print(
            f"[IntentGate] ready subject={brief.subject!r} "
            f"task_goal={brief.task_goal!r} keywords={self.request.keywords} "
            f"trace={path}",
            flush=True,
        )

    async def crawl(self) -> SearchCrawlResponse:
        """
        IntentGate → Recall → PreRank → DeepFetch → DeepRank。
        默认 hybrid：Playwright 做关键词召回，OpenCLI 做详情/评论。
        """
        self._apply_intent_gate()
        path = str(getattr(self.request, "research_path", "creation") or "creation").strip().lower()
        if path == "insight":
            from app.services.research.insight_collection import crawl_insight

            return await crawl_insight(self)
        backend = (self.request.recall_backend or "hybrid").lower()
        if backend == "hybrid":
            return await self._crawl_hybrid()
        if backend == "opencli":
            return await self._crawl_opencli()
        return await self._crawl_playwright()

    async def _crawl_hybrid(self) -> SearchCrawlResponse:
        """Playwright 关键词搜索 + Playwright 串行 body-only 正文采集。

        阶段三变更：
        - 正文阶段不再调用 OpenCLI `note`（不采详情/评论）；评论改为筛选后补充。
        - 正文失败**不**用 OpenCLI 兜底，如实记录失败并继续下一篇。
        - OpenCLI 召回回退路径保留（recall 仍可退回 OpenCLI 关键词搜索）。
        """
        from app.services.research.adapters.opencli_adapter import OpenCLIRecallAdapter

        if not profile_ready():
            pw = playwright_paths()
            raise RuntimeError(
                "hybrid 需要 Playwright 登录态（持久化目录 "
                f"{pw.profile_dir.as_posix()} 或旧版 {pw.state_file.as_posix()}）。"
                + login_hint()
                + "或改用 recall_backend=opencli（仅 feed 回退）。"
            )

        status = ResearchStatus(code="ok", message="研究完成", evidence_level="none")
        adapter = OpenCLIRecallAdapter()
        _console_print(
            f"[Research] backend=hybrid tier={self.budget.tier} "
            f"（Playwright 搜索 + Playwright body-only 正文 · profile={playwright_paths().profile_dir}）"
        )

        try:
            t_setup = time.monotonic()
            async with async_playwright() as p:
                session = await open_xhs_context(p, headless=self.HEADLESS)
                context = session.context
                page = context.pages[0] if context.pages else await context.new_page()
                pw_login_ok = True
                try:
                    await self._ensure_logged_in(page, context)
                    if session.mode == "persistent":
                        await export_login_snapshots(context)
                except RuntimeError as e:
                    pw_login_ok = False
                    _console_print(f"[Hybrid] Playwright 登录态不可用: {e}")
                    _console_print(
                        "[Hybrid] 回退 OpenCLI 召回（search 坏时会用 feed）；"
                        "要关键词搜索请重新运行 save_xhs_login.py"
                    )
                self._stage_timings_ms["browser_setup_ms"] = int(
                    (time.monotonic() - t_setup) * 1000
                )
                _console_print(
                    f"[Timing] browser_setup_ms={self._stage_timings_ms['browser_setup_ms']}"
                )
                await self._aemit_progress(
                    "recall",
                    stage_timings_ms=dict(self._stage_timings_ms),
                )

                # recall_ms：登录后搜索阶段（含 extend/ckpt/close），语义保持兼容
                t_recall = time.monotonic()
                try:
                    if pw_login_ok:
                        # 阶段六 A6-2：按词顺序 + 均匀配额 + 同会话补召回
                        # （每词有效候选目标 = 全局目标 90 / 词数，除不尽时先多后少）
                        _kw_list = list(self.request.keywords or [])
                        _quota_plan = self._pool_quota_plan(len(_kw_list))
                        self._keyword_pool_stats = []
                        for _kw_i, keyword in enumerate(_kw_list):
                            if not self.budget.can_search():
                                break
                            self.used_keywords.append(keyword)
                            self.budget.search_queries_used += 1
                            _target = (
                                _quota_plan[_kw_i]
                                if _kw_i < len(_quota_plan)
                                else self.A6_POOL_TARGET
                            )
                            _console_print(f"\n[Recall/playwright] {keyword}  目标 {_target}")
                            cards, kw_timing = await self._recall_cards(page, keyword)
                            self._stage_timings_ms["recall_keywords_ms"].append(kw_timing)
                            _console_print(
                                f"  -> keyword_elapsed_ms={kw_timing['elapsed_ms']} "
                                f"(goto={kw_timing['goto_ms']} wait={kw_timing['wait_ms']} "
                                f"parse={kw_timing['parse_ms']})"
                            )
                            t_ext = time.monotonic()
                            # A6-2：首次归属去重在 add() 之前完成
                            # 原始预算上限：`max_recall_per_query`（原义不变，约束**原始卡片数**，
                            # 不是有效候选目标）；超出部分由补召回的独立额度补足。
                            _first_raw = cards[: int(self.budget.max_recall_per_query or 0)] or []
                            # 阶段六 A6-4 修正：**按本词配额截断入池**。
                            # 旧实现把整批原始卡片全部入池 → 实际有效数远超配额
                            # （实测 24/32/22/35 vs 目标 23/23/22/22），
                            # 配额只在补召回的**停止条件**上生效，不在**入池上限**上生效。
                            _room = max(0, _target)
                            added, dup, invalid = self._admit_cards_to_pool(
                                _first_raw, keyword=keyword, limit=_room
                            )
                            _eff = added
                            _raw = len(_first_raw)
                            _supp_rounds = 0
                            _supp_raw_used = 0
                            _supp_error = ""
                            # A6-2：同会话补召回（滚动扩量），直到达标或触上限
                            # 上限三件套：补召回轮数上限 + **额外原始卡片额度** + 墙钟
                            while (
                                _eff < _target
                                and _supp_rounds < self.A6_SUPPLEMENT_MAX_ROUNDS
                                and _supp_raw_used < self.A6_SUPPLEMENT_RAW_LIMIT
                            ):
                                _supp_rounds += 1
                                try:
                                    _more = await self._recall_more_in_session(
                                        page, keyword, list_ord_offset=_raw
                                    )
                                except Exception as _supp_err:  # noqa: BLE001
                                    # 补召回失败（页面异常/选择器失效）→ 如实记录，不中断召回
                                    _supp_error = f"{type(_supp_err).__name__}: {_supp_err}"
                                    _console_print(
                                        f"  -> 补召回失败（第 {_supp_rounds} 轮）：{_supp_error}"
                                    )
                                    break
                                _raw += len(_more)
                                _supp_raw_used += len(_more)
                                # 阶段六 A6-4 修正：补召回**也按剩余配额截断**。
                                # 旧实现整批入池 → 单词实际数远超配额（32 / 35）。
                                _room = max(0, _target - _eff)
                                _a2, _d2, _i2 = self._admit_cards_to_pool(
                                    _more, keyword=keyword, limit=_room
                                )
                                added += _a2
                                _eff += _a2
                                dup += _d2
                                invalid += _i2
                                _console_print(
                                    f"  -> 补召回轮 {_supp_rounds}: 新增 {_a2}，"
                                    f"本词有效 {_eff}/{_target}"
                                )
                                if _a2 == 0:
                                    break
                            self._stage_timings_ms["pool_extend_ms"] += int(
                                (time.monotonic() - t_ext) * 1000
                            )
                            self.budget.recalled = len(self.pool)
                            _shortfall = ""
                            if _eff < _target:
                                if _supp_raw_used >= self.A6_SUPPLEMENT_RAW_LIMIT:
                                    _shortfall = "supplement_raw_limit_hit"
                                elif _supp_rounds >= self.A6_SUPPLEMENT_MAX_ROUNDS:
                                    _shortfall = "supplement_rounds_exhausted"
                                else:
                                    _shortfall = "no_new_articles"
                            if _supp_error:
                                _shortfall = f"supplement_error: {_supp_error}"[:200]
                            self._keyword_pool_stats.append(
                                {
                                    "keyword": keyword,
                                    "target": _target,
                                    "actual_effective": _eff,
                                    "raw_recalled": _raw,
                                    "skipped_duplicate": dup,
                                    "skipped_filtered": invalid,
                                    "supplement_rounds": _supp_rounds,
                                    "supplement_raw_used": _supp_raw_used,
                                    "shortfall_reason": _shortfall,
                                }
                            )
                            _console_print(
                                f"  -> 新增 {added}（有效 {_eff}/{_target}，"
                                f"重复跳过 {dup}，过滤 {invalid}），池内 {len(self.pool)}"
                            )
                            t_ck = time.monotonic()
                            await self._ackpt("recall")
                            self._stage_timings_ms["checkpoint_ms"] += int(
                                (time.monotonic() - t_ck) * 1000
                            )
                            await self._aemit_progress(
                                "recall",
                                recalled=len(self.pool),
                                stage_timings_ms=dict(self._stage_timings_ms),
                            )
                finally:
                    t_td = time.monotonic()
                    await session.close()
                    self._stage_timings_ms["browser_teardown_ms"] = int(
                        (time.monotonic() - t_td) * 1000
                    )
                self._stage_timings_ms["recall_ms"] = int(
                    (time.monotonic() - t_recall) * 1000
                )

            # Playwright 没登录成功或召回为空 → OpenCLI 召回
            if len(self.pool) == 0:
                t_recall = time.monotonic()
                _fb_kw_list = list(self.request.keywords or [])
                _fb_quota_plan = self._pool_quota_plan(len(_fb_kw_list))
                for _fb_i, keyword in enumerate(_fb_kw_list):
                    if not self.budget.can_search():
                        break
                    self.used_keywords.append(keyword)
                    self.budget.search_queries_used += 1
                    _console_print(f"\n[Recall/opencli-fallback] {keyword}")
                    t_kw = time.monotonic()
                    result = await adapter.search(
                        keyword, limit=self.budget.max_recall_per_query
                    )
                    kw_ms = int((time.monotonic() - t_kw) * 1000)
                    self._stage_timings_ms["recall_keywords_ms"].append(
                        {
                            "keyword": keyword,
                            "goto_ms": 0,
                            "wait_ms": 0,
                            "parse_ms": 0,
                            "elapsed_ms": kw_ms,
                            "backend": "opencli",
                        }
                    )
                    if not result.success:
                        _console_print(f"  [FAIL] {result.error}")
                        continue
                    if result.error:
                        _console_print(f"  ! {result.error}")
                    cards = []
                    for i, h in enumerate(result.hits, start=1):
                        cards.append(
                            CandidateCard(
                                url=h.url,
                                keyword=keyword,
                                author=h.author,
                                card_date=str(h.card_date) if h.card_date else None,
                                title=h.title,
                                list_likes=h.likes,
                                is_video=bool(h.is_video)
                                if h.is_video is not None
                                else False,
                                list_ord=i,
                                source_positions=[
                                    {"query": keyword, "list_ord": i}
                                ],
                            )
                        )
                    t_ext = time.monotonic()
                    # A6-2：首次归属去重在 add() 之前完成（回退路径同样适用）
                    # 阶段六 A6-4 修正：**按本词配额截断入池**（回退路径同样守配额）
                    _room = max(
                        0,
                        int(_fb_quota_plan[_fb_i])
                        if _fb_i < len(_fb_quota_plan)
                        else self.A6_POOL_TARGET,
                    )
                    added, dup, invalid = self._admit_cards_to_pool(
                        cards, keyword=keyword, limit=_room
                    )
                    self._stage_timings_ms["pool_extend_ms"] += int(
                        (time.monotonic() - t_ext) * 1000
                    )
                    self.budget.recalled = len(self.pool)
                    self._keyword_pool_stats.append(
                        {
                            "keyword": keyword,
                            "target": _room,
                            "actual_effective": added,
                            "raw_recalled": len(cards),
                            "skipped_duplicate": dup,
                            "skipped_filtered": invalid,
                            "supplement_rounds": 0,
                            "supplement_raw_used": 0,
                            "shortfall_reason": "opencli_fallback_path",
                        }
                    )
                    _console_print(
                        f"  -> 新增 {added}（重复跳过 {dup}，过滤 {invalid}），"
                        f"池内 {len(self.pool)}"
                    )
                    t_ck = time.monotonic()
                    await self._ackpt("recall")
                    self._stage_timings_ms["checkpoint_ms"] += int(
                        (time.monotonic() - t_ck) * 1000
                    )
                    await asyncio.sleep(2.0)
                self._stage_timings_ms["recall_ms"] = int(
                    (time.monotonic() - t_recall) * 1000
                )

                # ── 阶段六 A6-3：正文前移（**在召回会话内**，不额外开浏览器）──
                # 目标流程：Recall+补召回 → 候选池完成 → 查 Bundle 已有正文 →
                #   有则复用（body_reused），无则用**本入口既有采集器**采集 →
                #   upsert_body_only 写入 → 继续 PreRank / v7。
                # 不改采集路线（复用 HybridBodyFetcher），不改 v7，不改 PreRank 截断。
                pool_cards_all = list(self.pool.all_cards())
                _need_body, _reuse_body = self._split_pool_by_bundle_body(pool_cards_all)
                _console_print(
                    f"[Body-prefetch] 有效候选 {len(pool_cards_all)}："
                    f"需采集 {len(_need_body)}，复用已有正文 {len(_reuse_body)}"
                )
                _body_attempted = 0
                _body_succeeded = 0
                _body_failed = 0
                _body_reused = len(_reuse_body)
                _pre_results: List[Any] = []
                _unprocessed = 0
                t_prefetch = time.monotonic()
                if _need_body and pw_login_ok:
                    _pre_results = await self._fetch_bodies_for_pool(
                        page, _need_body
                    )
                    _body_attempted = len(_need_body)
                    for _res in _pre_results:
                        if getattr(_res, "ok", False):
                            _body_succeeded += 1
                        else:
                            _body_failed += 1
                    # 墙钟耗尽导致未处理的候选也算失败（如实记录）
                    _unprocessed = max(
                        0, _body_attempted - len(_pre_results)
                    )
                elif _need_body and not pw_login_ok:
                    # Playwright 不可用 → 正文前移无法执行（如实记录，全量失败）
                    _body_attempted = len(_need_body)
                    _body_failed = len(_need_body)
                self._stage_timings_ms["body_prefetch_ms"] = int(
                    (time.monotonic() - t_prefetch) * 1000
                )
                self._body_prefetch_stats = self._body_prefetch_obs(
                    effective_candidate_count=len(pool_cards_all),
                    reused=_body_reused,
                    attempted=_body_attempted,
                    succeeded=_body_succeeded,
                    failed=_body_failed + _unprocessed,
                )
                _console_print(
                    f"[Body-prefetch] 尝试 {_body_attempted}，成功 {_body_succeeded}，"
                    f"失败 {_body_failed + _unprocessed}，复用 {_body_reused}，"
                    f"elapsed={self._stage_timings_ms['body_prefetch_ms']}ms"
                )
                await self._aemit_progress(
                    "body_prefetch",
                    recalled=len(self.pool),
                    stage_timings_ms=dict(self._stage_timings_ms),
                )

            status.recalled = len(self.pool)
            _console_print(
                f"[Timing] browser_setup_ms={self._stage_timings_ms.get('browser_setup_ms')} "
                f"recall_ms={self._stage_timings_ms['recall_ms']} "
                f"pool_extend_ms={self._stage_timings_ms.get('pool_extend_ms')} "
                f"checkpoint_ms={self._stage_timings_ms.get('checkpoint_ms')} "
                f"teardown_ms={self._stage_timings_ms.get('browser_teardown_ms')} "
                f"keywords={len(self._stage_timings_ms['recall_keywords_ms'])}"
            )
            await self._aemit_progress(
                "recall",
                recalled=len(self.pool),
                stage_timings_ms=dict(self._stage_timings_ms),
            )
            if len(self.pool) == 0:
                status.code = "insufficient_candidates"
                status.message = "hybrid 召回为 0（Playwright 未登录且 OpenCLI 也无结果）"
                return self._build_response(status)

            # 阶段六 A6-4：名额取**候选池实际规模**（不再按 40 截断）
            deep_quota = self._candidate_quota_for_v7()
            t_prerank = time.monotonic()
            # 阶段三：Round-robin 公平分配（多查询轮流占位，避免先执行的查询吃光名额）
            # 阶段六 A6-4：**保留 round-robin 交错序**，只取消其 40 篇截断职责
            ranked = self._prerank_with_coverage(deep_quota, mode="round_robin")
            self._stage_timings_ms["prerank_ms"] = int(
                (time.monotonic() - t_prerank) * 1000
            )
            status.preranked = len(ranked)
            _console_print(
                f"[PreRank] 选出 {len(ranked)} / 池 {len(self.pool)} "
                f"elapsed_ms={self._stage_timings_ms['prerank_ms']}"
            )
            # Round-robin 名额分配日志（每查询实际获得多少正文采集名额）
            alloc = self._round_robin_alloc_obs or {}
            if alloc.get("per_query"):
                _console_print("[PreRank/round-robin] 名额分配：")
                for p in alloc["per_query"]:
                    _console_print(
                        f"    {p['query']}  召回 {p['recall_count']} → "
                        f"入选 {p['selected_count']}"
                    )
                if alloc.get("zero_quota_queries"):
                    _console_print(
                        "    [WARN] 零名额查询："
                        + ", ".join(alloc["zero_quota_queries"])
                    )
            await self._ackpt("prerank", extra_urls=[c.url for c in ranked])
            await self._aemit_progress(
                "prerank",
                preranked=len(ranked),
                recalled=len(self.pool),
                stage_timings_ms=dict(self._stage_timings_ms),
            )
            if not ranked:
                status.code = "insufficient_candidates"
                status.message = "PreRank 后无候选"
                return self._build_response(status)

            _console_print("[DeepFetch/playwright-body-only] …")
            await self._aemit_progress("deep_fetch", preranked=len(ranked), recalled=len(self.pool))
            t_deep = time.monotonic()

            # ── 阶段三：纯 Playwright body-only 串行正文采集 ──
            # - 不调用 OpenCLI note（正文阶段不再采集详情/评论）
            # - 不使用 OpenCLI 作为失败兜底（失败如实记录）
            # - 不使用 og-meta 互动数字；写入走 upsert_body_only（保留已有互动/评论）
            # 阶段六 A6-3：**正文前移后不得重复采集** ——
            #   ranked 中若某篇 Bundle 已有真实正文（前移阶段采到或历史已有），
            #   直接复用，不发起正文请求；只有确实缺正文的才走采集器。
            from app.services.research.hybrid_body_fetcher import HybridBodyFetcher

            body_fetcher = HybridBodyFetcher(
                per_note_timeout_sec=self._hybrid_body_per_note_timeout_sec(),
                wall_sec=self._hybrid_body_wall_sec(),
            )
            body_results: List[Any] = []
            raw_notes: List[NoteItem] = []

            # ── 阶段六 A6-3：先分流（已有正文 → 直接复用，不重复采集）──
            _ranked_need: List[CandidateCard] = []
            _ranked_reuse: List[CandidateCard] = []
            for _c in ranked:
                _need_c, _reuse_c = self._split_pool_by_bundle_body([_c])
                if _reuse_c:
                    _ranked_reuse.append(_c)
                else:
                    _ranked_need.append(_c)
            _console_print(
                f"[DeepFetch] 名单 {len(ranked)}：复用已有正文 {len(_ranked_reuse)}，"
                f"需采集 {len(_ranked_need)}"
            )

            # 复用：直接从 Bundle 取正文构造 NoteItem（**零请求**）
            for _c in _ranked_reuse:
                _body = ""
                try:
                    from app.services.note_bundle_store import load_bundle_real_body

                    _body = load_bundle_real_body(_c.url) or ""
                except Exception:
                    _body = ""
                if _body:
                    raw_notes.append(self._note_item_from_bundle(_c, _body))

            if _ranked_need:
                async with async_playwright() as p:
                    session = await open_xhs_context(p, headless=self.HEADLESS)
                    try:
                        page = (
                            session.context.pages[0]
                            if session.context.pages
                            else await session.context.new_page()
                        )
                        await self._ensure_logged_in(page, session.context)

                        def _on_body(res: Any) -> None:
                            mark = "OK" if res.ok else ("TIMEOUT" if res.timed_out else "FAIL")
                            _console_print(
                                f"  [body-only] {mark} {res.url[-28:]} "
                                f"chars={len(res.raw_content or '')} "
                                f"err={res.error or ''} ms={res.elapsed_ms}"
                            )

                        body_results = await body_fetcher.fetch_serial(
                            page, _ranked_need, on_result=_on_body
                        )
                        for res in body_results:
                            if res.ok:
                                # 互动计数（阶段三第 4 项）：
                                # 1) 三项完整 → 用真实值
                                # 2) 不完整 → 优先用已有 Bundle 的可信计数
                                # 3) 仍无 → 保持 0，但标记 unknown（不进 DeepRank 互动排序）
                                if res.metrics_complete:
                                    likes = int(res.likes or 0)
                                    collects = int(res.collects or 0)
                                    comments = int(res.comments or 0)
                                    metrics_unknown = False
                                else:
                                    existing = self._hybrid_existing_metrics(res.url)
                                    if existing is not None:
                                        likes = existing["likes"]
                                        collects = existing["collects"]
                                        comments = existing["comments"]
                                        metrics_unknown = False
                                    else:
                                        likes = 0
                                        collects = 0
                                        comments = 0
                                        metrics_unknown = True

                                raw_notes.append(
                                    NoteItem(
                                        title=(res.title or "未命名")[:100],
                                        content=res.raw_content,
                                        author=res.author,
                                        comments=comments,
                                        likes=likes,
                                        favorites=collects,
                                        tags=[],
                                        publish_time=None,
                                        url=res.url,
                                        content_type="图文",
                                        keyword_used=res.keyword_used,
                                    )
                                )
                                if metrics_unknown:
                                    self._note_metrics_unknown.add(res.url)
                    finally:
                        await session.close()

            status.deep_fetched = len(raw_notes)
            # 条数预算仍按候选规模计；时间预算另算，不通过下调 max_deep_reads 伪装
            self.budget.deep_reads_used = len(ranked)
            bstats = body_fetcher.stats
            _console_print(
                f"[DeepFetch/playwright-body-only] 成功 {bstats.succeeded}/{bstats.candidates} "
                f"失败 {bstats.failed}（超时 {bstats.timed_out}，空正文 {bstats.empty_body}）"
                f"未处理 {bstats.unprocessed} elapsed={bstats.elapsed_sec}s"
            )
            self._body_fetch_stats = bstats.to_dict()
            # 阶段六 A6-4：漏斗改为 **8 个独立计数**（取代 A5 的六级漏斗）。
            # v7 相关计数在 v7 调用**之后**补写（见下方 `_build_fullpool_funnel`）。
            _reuse_n = len(_ranked_reuse)
            _attempted_n = int(getattr(bstats, "candidates", 0) or 0)
            _succeeded_n = int(getattr(bstats, "succeeded", 0) or 0)
            _pf = self._body_prefetch_stats or {}
            self._candidate_funnel = self._candidate_funnel_fullpool_obs(
                effective_candidate_count=int(
                    _pf.get("effective_candidate_count", len(self.pool)) or 0
                ),
                body_fetch_attempted=int(_pf.get("body_fetch_attempted", 0) or 0),
                body_fetch_succeeded=int(_pf.get("body_fetch_succeeded", 0) or 0),
                body_reused=int(_pf.get("body_reused", 0) or 0),
                body_fetch_failed=int(_pf.get("body_fetch_failed", 0) or 0),
                v7_attempted=0,
                v7_succeeded=0,
                v7_eval_failed=0,
            )
            await self._aemit_progress(
                "deep_fetch",
                deep_fetched=len(raw_notes),
                body_only_stats=self._body_fetch_stats,
            )

            self._stage_timings_ms["deep_fetch_ms"] = int(
                (time.monotonic() - t_deep) * 1000
            )
            # OpenCLI 子阶段已有 wall 统计时一并挂出
            oc = getattr(self, "_last_opencli_deep_stats", {}) or {}
            if oc.get("elapsed_sec") is not None:
                self._stage_timings_ms["opencli_deep_fetch_ms"] = int(
                    float(oc["elapsed_sec"]) * 1000
                )
            _console_print(
                f"[Timing] deep_fetch_ms={self._stage_timings_ms['deep_fetch_ms']} "
                f"opencli_ms={self._stage_timings_ms.get('opencli_deep_fetch_ms')}"
            )
            await self._ackpt("deep_fetch")
            await self._aemit_progress(
                "deep_fetch",
                deep_fetched=len(raw_notes),
                stage_timings_ms=dict(self._stage_timings_ms),
            )

            t_rank = time.monotonic()
            # ── v7 单维相关性筛选（阶段五 A3：三个入口统一走本方法）──
            # 规则（阶段四已确定，不再讨论）：
            #   · 所有 raw_notes（互动已知 + 未知）都参与 v7 相关性判断；
            #   · v7 high/medium 保留、low 排除；incomplete/failed 不折算为 low；
            #   · 互动数据不进入 LLM 判断；
            #   · 排序由 v7 select_candidates 唯一负责；
            #   · unknown 不得当成真实 0，也不得在相关性判断前被排除；
            #   · 用户显式 min_* 门槛保留，但在相关性判断**之后**执行，
            #     unknown 无法满足显式数值门槛；
            #   · 数量上限 min(20, target_count)。
            unknown_urls = {u for u in self._note_metrics_unknown if u}
            unknown_notes = [n for n in raw_notes if (n.url or "") in unknown_urls]

            # stage_a_order 显式依据 Round-robin 后的 ranked 顺序（G2）
            ranked_urls = [c.url for c in ranked]

            accepted = await self._apply_v7_filter(
                raw_notes,
                ranked_order=ranked_urls,
                unknown_notes=unknown_notes,
            )
            # 阶段六 A6-4：v7 完成后补写漏斗的 v7 相关计数
            self._fill_v7_funnel_counts()

            # 阶段五 A3：三入口统一到 v7 后，筛选阶段耗时统一记在 `material_gate_ms`
            # （旧键 `deeprank_ms` 已移除，此处不再重复写同一份计时）。
            self._stage_timings_ms["material_gate_ms"] = int(
                (time.monotonic() - t_rank) * 1000
            )

            self.collected = accepted
            for note in accepted:
                if note.url:
                    self.seen_urls.add(note.url)

            # ── 阶段三第 6 项：筛选后评论采集（对已入选材料补采评论）──
            # 位置：当前 DeepRank 选出材料之后（阶段四替换为 v7 相关性筛选后位置不变）。
            # 边界：
            #   · 评论采集失败**绝不**移除已入选笔记（self.collected 不受影响）；
            #   · 同时更新 NoteBundle.comments_raw（原文）与 NoteItem.comments（计数），
            #     避免 Writer 看不到本次新采集的评论；
            #   · 预算硬上限 = budget.max_comment_reads。
            #
            # 阶段六 A6-11：评论预算已随入选上限同步提高（见 budget.py），
            # 因此**全部入选素材都能采到评论**，不再需要"下游优先"这类排序偏置。
            # 保持 accepted 原序，语义最简单。
            comment_stats = await self._fetch_comments_for_selected(accepted)
            self._comment_fetch_obs = comment_stats.to_dict()

            # ── 阶段六 A6-11：采集后**立即**补跑评论分析 ──────────────
            # 缺口背景：
            #   评论快照（comment_snapshot）此前**只由 UI 触发**补跑
            #   （material_chat_service 的研究会话 / sync_run_materials 路由）。
            #   但下游的选题环节（content_opportunity）读的是
            #   `bundle.comment_snapshot` —— 读不到就降级成
            #   「无 comment_snapshot，仅用原始评论摘录」，
            #   看不到「讨论主题 / 共识 / 分歧 / 雷点 / 金句」。
            #
            #   → 出现「采集了但没分析」的时序缺口：
            #      只要 UI 还没触发补跑，选题阶段就拿不到评论洞察。
            #
            # 现在在采集之后**立即**补跑，保证「采完就有快照」，
            # 链路闭合，不依赖 UI 是否被打开。
            #
            # 边界：
            #   · 分析失败**绝不**影响入选（self.collected 不变）；
            #   · 已有 snapshot 的跳过（enrich 内部判定，天然幂等）；
            #   · 只分析有 comments_raw 的帖；
            #   · 用 asyncio.to_thread 包裹，不阻塞事件循环。
            self._comment_analysis_obs = await self._analyze_comments_for_selected(
                accepted
            )

            status.deep_accepted = len(accepted)
            status.evidence_level = evidence_level(len(accepted), len(raw_notes))
            oc_stats = getattr(self, "_last_opencli_deep_stats", {}) or {}
            oc_partial = bool(
                oc_stats.get("wall_budget_hit") or oc_stats.get("session_guard")
            )
            # 阶段四 B：LLM 全部技术失败 → 明确记为 incomplete_data，
            # **不得**伪装成"所有笔记都不相关"（insufficient_candidates）。
            mg_all_failed = bool(
                (getattr(self, "_material_gate_obs", None) or {}).get("all_failed")
            )
            if len(accepted) == 0 and mg_all_failed:
                status.code = "incomplete_data"
                status.message = (
                    "相关性判断全部技术失败（LLM 调用或解析异常），"
                    "未生成研究结论；不代表笔记不相关。"
                )
            elif len(accepted) == 0:
                status.code = "insufficient_candidates"
                status.message = (
                    "深读后无有效样本，不会生成看似完整的研究结论。"
                    + self._unevaluated_note()
                )
            # 注：Hybrid 正文阶段已无「OpenCLI → Playwright 回退」机制
            # （阶段三移除回退，正文失败如实记录，不走 OpenCLI 兜底），
            # 因此原分支条件里的 `pw_fallback_n` / `missing` 已是失效遗留引用，
            # 二者在本方法内从未赋值 → 执行流读到即抛 NameError
            # （入选 1~2 篇 / 入选率 <25% 时 evidence_level=preliminary 必然命中）。
            # 此处清除死引用，让状态码分支只依赖仍然有效的状态变量。
            elif status.evidence_level == "preliminary" or (
                oc_partial and len(raw_notes) < len(ranked)
            ):
                status.code = "incomplete_data"
                bits = [f"接受 {len(accepted)} / 深读 {len(raw_notes)}"]
                if oc_stats.get("wall_budget_hit"):
                    bits.append("OpenCLI 墙钟预算耗尽")
                if oc_stats.get("session_guard"):
                    bits.append("OpenCLI 会话保护跳过评论")
                status.message = "部分完成：" + "；".join(bits)
            else:
                status.code = "ok"
                status.message = (
                    f"有效样本 {len(accepted)} 条（hybrid：关键词搜索+详情）"
                )
        finally:
            await adapter.aclose()

        _console_print(
            f"\n[完成] backend=hybrid status={status.code} "
            f"evidence={status.evidence_level} 接受 {len(self.collected)}"
        )
        await self._ackpt("done", accepted=[n.url or "" for n in self.collected])
        return self._build_response(status)

    async def _crawl_opencli(self) -> SearchCrawlResponse:
        """全程走 OpenCLI，不启动 Playwright、不依赖 xhs_state.json。"""
        from app.services.research.adapters.opencli_adapter import OpenCLIRecallAdapter

        status = ResearchStatus(code="ok", message="研究完成", evidence_level="none")
        adapter = OpenCLIRecallAdapter()
        _console_print(
            f"[Research] backend=opencli tier={self.budget.tier} "
            f"max_deep={self.budget.max_deep_reads} max_comments={self.budget.max_comment_reads}"
        )
        _console_print(
            "[Research] 需要 Chrome 已登录 www.xiaohongshu.com（OpenCLI 扩展会话）；"
            "不是免登录，只是不必再跑 save_xhs_login.py。"
        )

        try:
            # 阶段六 A6-2：按词顺序 + 均匀配额（OpenCLI 无 Playwright 会话，
            # 故不做同会话补召回 —— 其召回由 adapter.search 的 limit 决定）
            _kw_list = list(self.request.keywords or [])
            _quota_plan = self._pool_quota_plan(len(_kw_list))
            self._keyword_pool_stats = []
            for _kw_i, keyword in enumerate(_kw_list):
                if not self.budget.can_search():
                    break
                self.used_keywords.append(keyword)
                self.budget.search_queries_used += 1
                _target = (
                    _quota_plan[_kw_i]
                    if _kw_i < len(_quota_plan)
                    else self.A6_POOL_TARGET
                )
                _console_print(f"\n[Recall/opencli] {keyword}  目标 {_target}")
                result = await adapter.search(
                    keyword, limit=self.budget.max_recall_per_query
                )
                if not result.success:
                    raise RuntimeError(
                        f"OpenCLI 搜索失败: {result.error}。"
                        "请在 Chrome 打开并登录 https://www.xiaohongshu.com 后重试。"
                    )
                cards = []
                for i, h in enumerate(result.hits, start=1):
                    cards.append(
                        CandidateCard(
                            url=h.url,
                            keyword=keyword,
                            author=h.author,
                            card_date=str(h.card_date) if h.card_date else None,
                            title=h.title,
                            list_likes=h.likes,
                            is_video=bool(h.is_video)
                            if h.is_video is not None
                            else False,
                            list_ord=i,
                            source_positions=[
                                {"query": keyword, "list_ord": i}
                            ],
                        )
                    )
                # A6-2：首次归属去重在 add() 之前完成
                # 阶段六 A6-4 修正：**按本词配额截断入池**（OpenCLI 入口同样守配额）
                added, dup, invalid = self._admit_cards_to_pool(
                    cards, keyword=keyword, limit=max(0, _target)
                )
                self.budget.recalled = len(self.pool)
                self._keyword_pool_stats.append(
                    {
                        "keyword": keyword,
                        "target": _target,
                        "actual_effective": added,
                        "raw_recalled": len(cards),
                        "skipped_duplicate": dup,
                        "skipped_filtered": invalid,
                        "supplement_rounds": 0,
                        "supplement_raw_used": 0,
                        "shortfall_reason": (
                            "" if added >= _target else "no_supplement_backend"
                        ),
                    }
                )
                _console_print(
                    f"  -> {result.elapsed_ms:.0f}ms 新增 {added}（有效 {added}/{_target}，"
                    f"重复跳过 {dup}，过滤 {invalid}），池内 {len(self.pool)}；"
                    f"列表赞字段覆盖="
                    f"{sum(1 for h in result.hits if h.likes is not None)}/{len(result.hits)}"
                )
                await self._ackpt("recall")
                await asyncio.sleep(2.0)

            status.recalled = len(self.pool)
            if len(self.pool) == 0:
                status.code = "insufficient_candidates"
                status.message = "OpenCLI 召回为 0（登录墙/无结果/解析失败）"
                return self._build_response(status)

            # 阶段六 A6-4：名额取**候选池实际规模**（不再按 40 截断）
            deep_quota = self._candidate_quota_for_v7()
            # 阶段五 A5-2：与 _crawl_hybrid 对齐使用 round_robin，
            # 修复 platform_order 下「第一个搜索词独占全部深读名额」
            # （实测龙珠 4 词：deep_read = 20/0/0/0 → 后 3 词素材从未被 v7 评估）。
            ranked = self._prerank_with_coverage(deep_quota, mode="round_robin")
            status.preranked = len(ranked)
            _console_print(f"[PreRank] 选出 {len(ranked)} / 池 {len(self.pool)}")
            await self._ackpt("prerank", extra_urls=[c.url for c in ranked])
            if not ranked:
                status.code = "insufficient_candidates"
                status.message = "PreRank 后无候选"
                return self._build_response(status)

            raw_notes = await self._deep_fetch_opencli(adapter, ranked)
            status.deep_fetched = len(raw_notes)
            self.budget.deep_reads_used = len(ranked)
            _console_print(f"[DeepFetch/opencli] 解析 {len(raw_notes)} / 请求 {len(ranked)}")
            await self._ackpt("deep_fetch")

            # 阶段六 A6-4：漏斗改为 **8 个独立计数**（取代 A5 的六级漏斗）
            _oc_stats = getattr(self, "_last_opencli_deep_stats", {}) or {}
            _oc_attempted = (
                int(_oc_stats.get("detail_ok", 0))
                + int(_oc_stats.get("detail_fail", 0))
                + int(_oc_stats.get("detail_timeout", 0))
            )
            _oc_succeeded = int(_oc_stats.get("detail_ok", 0))
            self._candidate_funnel = self._candidate_funnel_fullpool_obs(
                effective_candidate_count=len(self.pool),
                body_fetch_attempted=_oc_attempted,
                body_fetch_succeeded=_oc_succeeded,
                body_reused=0,
                body_fetch_failed=max(0, _oc_attempted - _oc_succeeded),
                v7_attempted=0,
                v7_succeeded=0,
                v7_eval_failed=0,
            )

            # ── v7 单维相关性筛选（阶段五 A3：三入口统一）──
            # stage_a_order 显式依据 PreRank（round_robin）后的 ranked 顺序，
            # 保留本入口原有的名额分配语义。
            # 阶段五 A5-2：本入口 PreRank 已由 platform_order 改为 round_robin。
            # 阶段五 A4：互动未知的笔记显式传入 → v7 排序时排在已知互动之后，
            # 且设了 min_* 门槛时无法满足数值门槛（不当成真实 0）。
            unknown_urls = {u for u in self._note_metrics_unknown if u}
            unknown_notes = [n for n in raw_notes if (n.url or "") in unknown_urls]
            t_gate = time.monotonic()
            accepted = await self._apply_v7_filter(
                raw_notes,
                ranked_order=[c.url for c in ranked],
                unknown_notes=unknown_notes,
            )
            # 阶段六 A6-4：v7 完成后补写漏斗的 v7 相关计数
            self._fill_v7_funnel_counts()
            # 阶段五 A3：筛选阶段耗时统一记在 `material_gate_ms`（旧键 `deeprank_ms` 已移除）
            self._stage_timings_ms["material_gate_ms"] = int(
                (time.monotonic() - t_gate) * 1000
            )
            self.collected = accepted
            for note in accepted:
                if note.url:
                    self.seen_urls.add(note.url)

            status.deep_accepted = len(accepted)
            status.evidence_level = evidence_level(len(accepted), len(raw_notes))
            # 阶段四 B：LLM 全部技术失败 → 明确记为 incomplete_data，
            # **不得**伪装成"所有笔记都不相关"（insufficient_candidates）。
            mg_all_failed = bool(
                (getattr(self, "_material_gate_obs", None) or {}).get("all_failed")
            )
            if len(accepted) == 0 and mg_all_failed:
                status.code = "incomplete_data"
                status.message = (
                    "相关性判断全部技术失败（LLM 调用或解析异常），"
                    "未生成研究结论；不代表笔记不相关。"
                )
            elif len(accepted) == 0:
                status.code = "insufficient_candidates"
                status.message = (
                    "深读后无有效样本，不会生成看似完整的研究结论。"
                    + self._unevaluated_note()
                )
            elif status.evidence_level == "preliminary":
                status.code = "incomplete_data"
                status.message = (
                    f"仅初步证据：接受 {len(accepted)} / 深读 {len(raw_notes)}。"
                )
            else:
                status.code = "ok"
                status.message = f"有效样本 {len(accepted)} 条（OpenCLI；非爆款宣称）"
        finally:
            await adapter.aclose()

        _console_print(
            f"\n[完成] backend=opencli status={status.code} "
            f"evidence={status.evidence_level} 接受 {len(self.collected)}"
        )
        await self._ackpt("done", accepted=[n.url or "" for n in self.collected])
        return self._build_response(status)

    async def _deep_fetch_opencli(
        self,
        adapter,
        cards: List[CandidateCard],
        *,
        wall_sec: Optional[float] = None,
        skip_comments: bool = False,
        inter_call_sleep_sec: Optional[float] = None,
    ) -> List[NoteItem]:
        """OpenCLI 串行深读：单次限时 + 阶段墙钟预算；评论失败不丢详情。

        wall_sec / skip_comments / inter_call_sleep_sec 仅覆盖本次调用，
        不修改 opencli_limits 全局常量默认值。
        """
        import time as _time

        from app.services.note_bundle_store import extract_note_id, upsert_from_fetch
        from app.services.research.adapters.opencli_adapter import (
            classify_opencli_error_message,
            is_session_failure,
        )
        from app.services.research.opencli_limits import (
            OPENCLI_DEEP_FETCH_WALL_SEC,
            OPENCLI_INTER_CALL_SLEEP_SEC,
            OPENCLI_MIN_REMAINING_FOR_COMMENT_SEC,
            OPENCLI_MIN_REMAINING_FOR_NOTE_SEC,
        )

        notes: List[NoteItem] = []
        stats = {
            "detail_ok": 0,
            "detail_fail": 0,
            "detail_timeout": 0,
            "comment_ok": 0,
            "comment_fail": 0,
            "comment_timeout": 0,
            "comment_skipped": 0,
            "wall_budget_hit": False,
            "session_guard": False,
            "elapsed_sec": 0.0,
            "skip_comments": bool(skip_comments),
            "wall_sec_used": float(
                OPENCLI_DEEP_FETCH_WALL_SEC if wall_sec is None else wall_sec
            ),
            "inter_call_sleep_sec": float(
                OPENCLI_INTER_CALL_SLEEP_SEC
                if inter_call_sleep_sec is None
                else inter_call_sleep_sec
            ),
            "per_note": [],
        }
        t0 = _time.monotonic()
        wall = float(OPENCLI_DEEP_FETCH_WALL_SEC if wall_sec is None else wall_sec)
        sleep_sec = float(
            OPENCLI_INTER_CALL_SLEEP_SEC
            if inter_call_sleep_sec is None
            else inter_call_sleep_sec
        )
        skip_remaining_comments = False

        def _remaining() -> float:
            return wall - (_time.monotonic() - t0)

        def _classify(err: Optional[str]) -> str:
            return classify_opencli_error_message(err or "")

        _console_print(
            f"[DeepFetch/opencli] start cards={len(cards)} "
            f"wall={wall:.0f}s note/comment timeouts via adapter"
        )
        await self._aemit_progress(
            "deep_fetch",
            opencli_phase="start",
            opencli_wall_sec=wall,
            preranked=len(cards),
        )

        for idx, card in enumerate(cards):
            rem = _remaining()
            if rem < OPENCLI_MIN_REMAINING_FOR_NOTE_SEC:
                stats["wall_budget_hit"] = True
                skipped = len(cards) - idx
                _console_print(
                    f"[DeepFetch/opencli] wall budget exhausted "
                    f"({wall:.0f}s); stop new OpenCLI calls, remaining={skipped}"
                )
                break

            note_t0 = _time.monotonic()
            expected_nid = extract_note_id(card.url, fallback="")
            detail = await adapter.fetch_note(card.url)
            fetch_ms = float(getattr(detail, "elapsed_ms", 0.0) or 0.0)

            sleep_plan = min(sleep_sec, max(0.0, _remaining()))
            sleep_t0 = _time.monotonic()
            if sleep_plan > 0:
                await asyncio.sleep(sleep_plan)
            sleep_ms = round((_time.monotonic() - sleep_t0) * 1000, 1)

            per = {
                "url": card.url or "",
                "expected_note_id": expected_nid,
                "fetch_note_elapsed_ms": round(fetch_ms, 1),
                "sleep_ms": sleep_ms,
                "sleep_planned_sec": sleep_sec,
                "parse_ms": None,
                "upsert_ms": None,
                "content_chars": 0,
                "note_id": "",
                "id_match": None,
                "detail_ok": False,
                "detail_fail": False,
                "timeout": False,
                "session_guard": False,
                "total_ms": None,
            }

            if not detail.success:
                kind = _classify(detail.error)
                stats["detail_fail"] += 1
                per["detail_fail"] = True
                if kind == "outer_timeout":
                    stats["detail_timeout"] += 1
                    per["timeout"] = True
                _console_print(f"  [FAIL] detail fail ({kind}): {detail.error}")
                await self._aemit_progress(
                    "deep_fetch",
                    detail_fail=1,
                    detail_kind=kind,
                    opencli_remaining_sec=round(_remaining(), 1),
                )
                if kind == "session":
                    skip_remaining_comments = True
                    stats["session_guard"] = True
                    per["session_guard"] = True
                    _console_print(
                        "[DeepFetch/opencli] session/connection failure on detail; "
                        "skip further comment reads"
                    )
                per["total_ms"] = round((_time.monotonic() - note_t0) * 1000, 1)
                stats["per_note"].append(per)
                continue

            stats["detail_ok"] += 1
            per["detail_ok"] = True
            # 正文与评论分离：正文不再混入评论摘录（弹药留给 NoteBundle.raw_content）
            parse_t0 = _time.monotonic()
            # 阶段五 A3：区分「真实正文」与「标题兜底」——
            #   · NoteItem.content 保持原语义（无正文时用标题）
            #   · Bundle.raw_content 只存真实正文（v7 相关性判断的输入）
            real_body = (detail.content or "").strip()
            body = real_body or (detail.title or card.title or "")
            title = (detail.title or card.title or "未命名")[:100]
            url = detail.url or card.url
            # 阶段五 A4：OpenCLI 的 detail.likes / favorites / comments 来自
            # OpenCLI API 的结构化返回（真实计数）。`_parse_number` 对缺失字段
            # 返回 None（不是 0）→ 可逐字段区分「真实 0」与「未知」。
            # 语义：任一字段未知 → metrics_known=False（三项整体视为 unknown），
            # 避免部分已知时被下游当完整数据用。
            likes = detail.likes if detail.likes is not None else (card.list_likes or 0)
            favorites = detail.favorites or 0
            comments_n = detail.comments or 0
            metrics_complete = all(
                v is not None for v in (detail.likes, detail.favorites, detail.comments)
            )
            per["parse_ms"] = round((_time.monotonic() - parse_t0) * 1000, 1)
            per["content_chars"] = len(body or "")
            comment_rows: List[dict] = []

            # 按预算拉评论；失败/超时/会话失效均保留已获取详情
            # skip_comments=True：正文-only 批量（阶段 A），整段不拉评论
            if skip_comments:
                stats["comment_skipped"] += 1
                want_comments = False
            else:
                want_comments = (
                    not skip_remaining_comments
                    and self.budget.comment_reads_used < self.budget.max_comment_reads
                )
            if want_comments and _remaining() < OPENCLI_MIN_REMAINING_FOR_COMMENT_SEC:
                stats["wall_budget_hit"] = True
                want_comments = False
                stats["comment_skipped"] += 1
                _console_print("  -> comments skipped: wall budget too low")
                await self._aemit_progress("deep_fetch", comment_skipped=1, reason="wall_budget")
            elif (
                not skip_comments
                and skip_remaining_comments
                and self.budget.comment_reads_used < self.budget.max_comment_reads
            ):
                stats["comment_skipped"] += 1
                _console_print("  -> comments skipped: session guard")
                await self._aemit_progress("deep_fetch", comment_skipped=1, reason="session_guard")
            elif want_comments:
                cresult = await adapter.fetch_comments(card.url, limit=50)
                self.budget.comment_reads_used += 1
                await asyncio.sleep(min(sleep_sec, max(0.0, _remaining())))
                if cresult.success and cresult.comments:
                    comment_rows = [c for c in cresult.comments if isinstance(c, dict)]
                    stats["comment_ok"] += 1
                    _console_print(f"  -> comments ok: {len(comment_rows)} raw")
                    await self._aemit_progress("deep_fetch", comment_ok=1)
                else:
                    kind = _classify(cresult.error)
                    stats["comment_fail"] += 1
                    if kind == "outer_timeout":
                        stats["comment_timeout"] += 1
                    _console_print(f"  -> comments skip/fail ({kind}): {cresult.error or 'empty'}")
                    await self._aemit_progress(
                        "deep_fetch", comment_fail=1, comment_kind=kind
                    )
                    if kind == "session" or is_session_failure(cresult.error):
                        skip_remaining_comments = True
                        stats["session_guard"] = True
                        _console_print(
                            "[DeepFetch/opencli] session/connection failure; "
                            "skip remaining comment reads"
                        )

            bundle_nid = ""
            try:
                upsert_t0 = _time.monotonic()
                bundle = await self._offload_io(
                    upsert_from_fetch,
                    url=url,
                    title=title,
                    raw_content=real_body,
                    likes=likes,
                    collects=favorites,
                    comments_count=comments_n,
                    author=detail.author or card.author,
                    keyword_used=card.keyword,
                    # 评论拉取失败时传 None，保留文件里已有的 comments_raw
                    comments=comment_rows if comment_rows else None,
                    max_comments=50,
                    # 阶段五 A4：显式声明本次是否拿到可信计数
                    metrics_known=metrics_complete,
                )
                per["upsert_ms"] = round((_time.monotonic() - upsert_t0) * 1000, 1)
                bundle_nid = bundle.note_id or ""
                per["note_id"] = bundle_nid
                got_nid = extract_note_id(url, fallback=bundle_nid)
                per["id_match"] = bool(
                    expected_nid
                    and got_nid
                    and expected_nid == got_nid
                    and (not bundle_nid or bundle_nid == expected_nid)
                )
                _console_print(f"  -> NoteBundle saved: {bundle.note_id}")
                await self._aemit_progress(
                    "deep_fetch",
                    deep_fetched=len(notes) + 1,
                    note_id=bundle.note_id,
                )
            except Exception as e:
                _console_print(f"  ! NoteBundle save fail: {e}")
                per["upsert_ms"] = None
                per["id_match"] = False

            notes.append(
                NoteItem(
                    title=title,
                    content=body,
                    author=detail.author or card.author,
                    comments=comments_n,
                    likes=likes,
                    favorites=favorites,
                    tags=[],
                    publish_time=detail.publish_time or card.card_date,
                    url=url,
                    content_type="图文",
                    keyword_used=card.keyword,
                )
            )
            # 阶段五 A4：互动未知的笔记登记（供 v7 排序把 unknown 排在已知之后）
            if not metrics_complete:
                self._note_metrics_unknown.add(url)
            per["total_ms"] = round((_time.monotonic() - note_t0) * 1000, 1)
            stats["per_note"].append(per)

            if _remaining() <= 0:
                stats["wall_budget_hit"] = True
                _console_print("[DeepFetch/opencli] wall budget exhausted after item; stop")
                break

        stats["elapsed_sec"] = round(_time.monotonic() - t0, 2)
        self._last_opencli_deep_stats = stats
        _console_print(
            f"[DeepFetch/opencli] end elapsed={stats['elapsed_sec']}s "
            f"detail_ok={stats['detail_ok']} detail_fail={stats['detail_fail']} "
            f"detail_timeout={stats['detail_timeout']} "
            f"comment_ok={stats['comment_ok']} comment_fail={stats['comment_fail']} "
            f"comment_timeout={stats['comment_timeout']} "
            f"comment_skipped={stats['comment_skipped']} "
            f"wall_hit={stats['wall_budget_hit']} session_guard={stats['session_guard']}"
        )
        # 汇总字段用 opencli_* 前缀：run_executor 会把 comment_ok/comment_fail 当增量累加，
        # 若此处再传累计值会导致双计（真实联调曾出现 2→4）。
        await self._aemit_progress(
            "deep_fetch",
            opencli_phase="end",
            opencli_elapsed_sec=stats["elapsed_sec"],
            opencli_detail_ok=stats["detail_ok"],
            opencli_detail_fail=stats["detail_fail"],
            opencli_detail_timeout=stats["detail_timeout"],
            opencli_comment_ok=stats["comment_ok"],
            opencli_comment_fail=stats["comment_fail"],
            opencli_comment_timeout=stats["comment_timeout"],
            opencli_comment_skipped=stats["comment_skipped"],
            wall_budget_hit=stats["wall_budget_hit"],
            session_guard=stats["session_guard"],
        )
        return notes

    async def _crawl_playwright(self) -> SearchCrawlResponse:
        """Playwright 路径：优先持久化 profile，兼容旧 xhs_state.json。"""
        keywords = self.request.keywords

        if not profile_ready():
            pw = playwright_paths()
            raise RuntimeError(
                f"未找到登录态（{pw.profile_dir} 或 {pw.state_file}）。"
                + login_hint()
            )

        status = ResearchStatus(
            code="ok",
            message="研究完成",
            evidence_level="none",
        )

        async with async_playwright() as p:
            session = await open_xhs_context(p, headless=self.HEADLESS)
            context = session.context
            _console_print(
                f"[Research] tier={self.budget.tier} "
                f"max_deep={self.budget.max_deep_reads} · mode={session.mode} "
                f"· profile={playwright_paths().profile_dir}"
            )

            page = context.pages[0] if context.pages else await context.new_page()
            await self._ensure_logged_in(page, context)
            if session.mode == "persistent":
                await export_login_snapshots(context)

            try:
                # ---- Recall ----
                # 阶段六 A6-2：按词顺序 + 均匀配额 + 同会话补召回
                _kw_list = list(keywords or [])
                _quota_plan = self._pool_quota_plan(len(_kw_list))
                self._keyword_pool_stats = []
                for _kw_i, keyword in enumerate(_kw_list):
                    if not self.budget.can_search():
                        _console_print(f"[Budget] 已达搜索次数上限 {self.budget.max_search_queries}")
                        break
                    self.used_keywords.append(keyword)
                    self.budget.search_queries_used += 1
                    _target = (
                        _quota_plan[_kw_i]
                        if _kw_i < len(_quota_plan)
                        else self.A6_POOL_TARGET
                    )
                    _console_print(f"\n[Recall] {keyword}  目标 {_target}")
                    cards = await self._recall_via_backend(page, keyword)
                    # A6-2：首次归属去重在 add() 之前完成
                    # 原始预算上限：`max_recall_per_query`（原义不变，约束原始卡片数）
                    _first_raw = cards[: int(self.budget.max_recall_per_query or 0)] or []
                    # 阶段六 A6-4 修正：**按本词配额截断入池**（见 _crawl_hybrid 同处注释）
                    _room = max(0, _target)
                    added, dup, invalid = self._admit_cards_to_pool(
                        _first_raw, keyword=keyword, limit=_room
                    )
                    _eff = added
                    _raw = len(_first_raw)
                    _supp_rounds = 0
                    _supp_raw_used = 0
                    _supp_error = ""
                    while (
                        _eff < _target
                        and _supp_rounds < self.A6_SUPPLEMENT_MAX_ROUNDS
                        and _supp_raw_used < self.A6_SUPPLEMENT_RAW_LIMIT
                    ):
                        _supp_rounds += 1
                        try:
                            _more = await self._recall_more_in_session(
                                page, keyword, list_ord_offset=_raw
                            )
                        except Exception as _supp_err:  # noqa: BLE001
                            _supp_error = f"{type(_supp_err).__name__}: {_supp_err}"
                            _console_print(
                                f"  -> 补召回失败（第 {_supp_rounds} 轮）：{_supp_error}"
                            )
                            break
                        _raw += len(_more)
                        _supp_raw_used += len(_more)
                        # 阶段六 A6-4 修正：补召回**也按剩余配额截断**
                        _room = max(0, _target - _eff)
                        _a2, _d2, _i2 = self._admit_cards_to_pool(
                            _more, keyword=keyword, limit=_room
                        )
                        added += _a2
                        _eff += _a2
                        dup += _d2
                        invalid += _i2
                        _console_print(
                            f"  -> 补召回轮 {_supp_rounds}: 新增 {_a2}，本词有效 {_eff}/{_target}"
                        )
                        if _a2 == 0:
                            break
                    self.budget.recalled = len(self.pool)
                    _shortfall = ""
                    if _eff < _target:
                        if _supp_raw_used >= self.A6_SUPPLEMENT_RAW_LIMIT:
                            _shortfall = "supplement_raw_limit_hit"
                        elif _supp_rounds >= self.A6_SUPPLEMENT_MAX_ROUNDS:
                            _shortfall = "supplement_rounds_exhausted"
                        else:
                            _shortfall = "no_new_articles"
                    if _supp_error:
                        _shortfall = f"supplement_error: {_supp_error}"[:200]
                    self._keyword_pool_stats.append(
                        {
                            "keyword": keyword,
                            "target": _target,
                            "actual_effective": _eff,
                            "raw_recalled": _raw,
                            "skipped_duplicate": dup,
                            "skipped_filtered": invalid,
                            "supplement_rounds": _supp_rounds,
                            "supplement_raw_used": _supp_raw_used,
                            "shortfall_reason": _shortfall,
                        }
                    )
                    _console_print(
                        f"  -> 本词新增 {added}（有效 {_eff}/{_target}，重复跳过 {dup}，"
                        f"过滤 {invalid}），池内合计 {len(self.pool)}"
                    )
                    await self._ackpt("recall")

                status.recalled = len(self.pool)
                if len(self.pool) == 0:
                    status.code = "insufficient_candidates"
                    status.message = "列表召回为 0：登录失效、选择器失效或关键词无结果"
                    await session.close()
                    return self._build_response(status)

                # ── 阶段六 A6-3：正文前移（在 PreRank 之前，对**整个有效候选池**）──
                # Playwright 入口复用既有 `_fetch_note_detail`（Playwright DOM），
                # 不新造采集器；Bundle 已有真实正文者直接复用（零请求）。
                pool_cards_all = list(self.pool.all_cards())
                _need_body, _reuse_body = self._split_pool_by_bundle_body(pool_cards_all)
                _console_print(
                    f"[Body-prefetch] 有效候选 {len(pool_cards_all)}："
                    f"需采集 {len(_need_body)}，复用已有正文 {len(_reuse_body)}"
                )
                _body_attempted = 0
                _body_succeeded = 0
                _body_failed = 0
                _body_reused = len(_reuse_body)
                _prefetch_notes: List[NoteItem] = []
                t_prefetch = time.monotonic()
                if _need_body:
                    # 复用 `_deep_fetch_parallel` 的并发 2 机制与 `_fetch_note_detail`
                    _prefetch_notes = await self._deep_fetch_parallel(context, _need_body)
                    _body_attempted = len(_need_body)
                    # 成功与否以 **Bundle 里的真实正文** 为准（NoteItem.content 有标题兜底，
                    # 不能拿来判断「是否取得真实正文」）
                    from app.services.note_bundle_store import load_bundle_real_body

                    for _n in _prefetch_notes:
                        _ok = False
                        try:
                            _ok = bool(load_bundle_real_body(_n.url))
                        except Exception:
                            _ok = False
                        if _ok:
                            _body_succeeded += 1
                        else:
                            _body_failed += 1
                self._stage_timings_ms["body_prefetch_ms"] = int(
                    (time.monotonic() - t_prefetch) * 1000
                )
                self._body_prefetch_stats = self._body_prefetch_obs(
                    effective_candidate_count=len(pool_cards_all),
                    reused=_body_reused,
                    attempted=_body_attempted,
                    succeeded=_body_succeeded,
                    failed=_body_failed,
                )
                _console_print(
                    f"[Body-prefetch] 尝试 {_body_attempted}，成功 {_body_succeeded}，"
                    f"失败 {_body_failed}，复用 {_body_reused}，"
                    f"elapsed={self._stage_timings_ms['body_prefetch_ms']}ms"
                )
                await self._aemit_progress(
                    "body_prefetch",
                    recalled=len(self.pool),
                    stage_timings_ms=dict(self._stage_timings_ms),
                )

                # ---- PreRank（仅列表字段）----
                # 阶段六 A6-4：名额取**候选池实际规模**（不再按 40 截断）
                deep_quota = self._candidate_quota_for_v7()
                # 阶段五 A5-2：与 _crawl_hybrid 对齐使用 round_robin，
                # 修复 platform_order 下「第一个搜索词独占全部深读名额」
                # （实测龙珠 4 词：deep_read = 20/0/0/0 → 后 3 词素材从未被 v7 评估）。
                ranked = self._prerank_with_coverage(deep_quota, mode="round_robin")
                status.preranked = len(ranked)
                _console_print(f"[PreRank] 选出 {len(ranked)} / 池 {len(self.pool)} 进入 DeepFetch")
                await self._ackpt("prerank", extra_urls=[c.url for c in ranked])

                if not ranked:
                    status.code = "insufficient_candidates"
                    status.message = "PreRank 后无值得深读的候选（多为视频卡或空池）"
                    await session.close()
                    return self._build_response(status)

                # ---- DeepFetch ----
                # 阶段六 A6-3：正文前移后**不得重复采集** ——
                #   ranked 中若某篇 Bundle 已有真实正文（前移阶段采到或历史已有），
                #   直接复用（零请求）；只有确实缺正文的才走 `_fetch_note_detail`。
                _ranked_need: List[CandidateCard] = []
                _ranked_reuse: List[CandidateCard] = []
                for _c in ranked:
                    _need_c, _reuse_c = self._split_pool_by_bundle_body([_c])
                    if _reuse_c:
                        _ranked_reuse.append(_c)
                    else:
                        _ranked_need.append(_c)
                _console_print(
                    f"[DeepFetch] 名单 {len(ranked)}：复用已有正文 {len(_ranked_reuse)}，"
                    f"需采集 {len(_ranked_need)}"
                )
                raw_notes: List[NoteItem] = []
                # 复用：直接从 Bundle 取正文构造 NoteItem（**零请求**）
                for _c in _ranked_reuse:
                    try:
                        from app.services.note_bundle_store import load_bundle_real_body

                        _body = load_bundle_real_body(_c.url) or ""
                    except Exception:
                        _body = ""
                    if _body:
                        raw_notes.append(self._note_item_from_bundle(_c, _body))
                if _ranked_need:
                    raw_notes.extend(
                        await self._deep_fetch_parallel(context, _ranked_need)
                    )
                status.deep_fetched = len(raw_notes)
                self.budget.deep_reads_used = len(ranked)
                _console_print(f"[DeepFetch] 成功解析 {len(raw_notes)} / 请求 {len(ranked)}")
                await self._ackpt("deep_fetch")

                # 阶段六 A6-4：漏斗改为 **8 个独立计数**（取代 A5 的六级漏斗）
                _pf = self._body_prefetch_stats or {}
                self._candidate_funnel = self._candidate_funnel_fullpool_obs(
                    effective_candidate_count=int(
                        _pf.get("effective_candidate_count", len(self.pool)) or 0
                    ),
                    body_fetch_attempted=int(_pf.get("body_fetch_attempted", 0) or 0),
                    body_fetch_succeeded=int(
                        _pf.get("body_fetch_succeeded", 0) or 0
                    ),
                    body_reused=int(_pf.get("body_reused", 0) or 0),
                    body_fetch_failed=int(_pf.get("body_fetch_failed", 0) or 0),
                    v7_attempted=0,
                    v7_succeeded=0,
                    v7_eval_failed=0,
                )

                # ---- v7 单维相关性筛选（阶段五 A3：三入口统一）----
                # stage_a_order 显式依据 PreRank（round_robin）后的 ranked 顺序，
                # 保留本入口原有的名额分配语义。
                # 阶段五 A5-2：本入口 PreRank 已由 platform_order 改为 round_robin。
                # 阶段五 A4：互动未知的笔记显式传入（见 opencli 入口同处注释）。
                unknown_urls = {u for u in self._note_metrics_unknown if u}
                unknown_notes = [n for n in raw_notes if (n.url or "") in unknown_urls]
                t_gate = time.monotonic()
                accepted = await self._apply_v7_filter(
                    raw_notes,
                    ranked_order=[c.url for c in ranked],
                    unknown_notes=unknown_notes,
                )
                # 阶段六 A6-4：v7 完成后补写漏斗的 v7 相关计数
                self._fill_v7_funnel_counts()
                # 阶段五 A3：筛选阶段耗时统一记在 `material_gate_ms`（旧键 `deeprank_ms` 已移除）
                self._stage_timings_ms["material_gate_ms"] = int(
                    (time.monotonic() - t_gate) * 1000
                )
                self.collected = accepted
                for note in accepted:
                    if note.url:
                        self.seen_urls.add(note.url)

                status.deep_accepted = len(accepted)
                status.evidence_level = evidence_level(len(accepted), len(raw_notes))
                # 阶段四 B：LLM 全部技术失败 → 明确记为 incomplete_data，
                # **不得**伪装成"所有笔记都不相关"（insufficient_candidates）。
                mg_all_failed = bool(
                    (getattr(self, "_material_gate_obs", None) or {}).get("all_failed")
                )
                if len(accepted) == 0 and mg_all_failed:
                    status.code = "incomplete_data"
                    status.message = (
                        "相关性判断全部技术失败（LLM 调用或解析异常），"
                        "未生成研究结论；不代表笔记不相关。"
                    )
                elif len(accepted) == 0:
                    status.code = "insufficient_candidates"
                    status.message = (
                        "深读后无有效样本（过滤过严或正文/互动缺失）。"
                        + self._unevaluated_note()
                        + "不会生成看似完整的研究结论。"
                    )
                elif status.evidence_level == "preliminary":
                    status.code = "incomplete_data"
                    status.message = (
                        f"仅初步证据：接受 {len(accepted)} 条 / 深读 {len(raw_notes)} 条。"
                        "可作为参考，不可当作充分爆款研究。"
                    )
                else:
                    status.code = "ok"
                    status.message = f"有效样本 {len(accepted)} 条（非爆款宣称，仅为深读筛选结果）"

                await session.close()

            except Exception:
                await session.close()
                raise

        _console_print(
            f"\n[完成] status={status.code} evidence={status.evidence_level} "
            f"接受 {len(self.collected)} / 目标 {self.request.target_count}"
        )
        await self._ackpt("done", accepted=[n.url or "" for n in self.collected])
        return self._build_response(status)

    def _hybrid_existing_metrics(self, url: str) -> Optional[Dict[str, int]]:
        """从已有 NoteBundle 取可信互动计数（阶段三第 4 项）。

        规则：
        - Bundle 不存在 → None
        - metrics_known is False → None（明确未知，不当作真实 0）
        - metrics_known is True → 三项真实值
        - metrics_known is None（历史 Bundle）→ 按历史行为取数值（保持兼容）
        """
        try:
            from app.services.note_bundle_store import extract_note_id, load_bundle

            nid = extract_note_id(url, fallback="")
            if not nid or nid == "unknown":
                return None
            bundle = load_bundle(nid)
            if bundle is None:
                return None
            if getattr(bundle, "metrics_known", None) is False:
                return None
            m = bundle.meta_metrics
            if m is None:
                return None
            return {
                "likes": int(m.likes),
                "collects": int(m.collects),
                "comments": int(m.comments),
            }
        except Exception:
            return None

    def _candidate_funnel_obs(
        self,
        *,
        recalled_count: int,
        prerank_selected_count: int,
        deep_attempted_count: int,
        deep_succeeded_count: int,
        v7_evaluated_count: int,
        wall_budget_hit: bool = False,
        empty_body: int = 0,
    ) -> dict:
        """构建候选漏斗六级计数观测（阶段五 A5-3）。

        六级（严格区分，不可混同）::

            recalled_count         召回总数
            prerank_selected_count PreRank 选出的候选数（深读名单）
            deep_attempted_count   实际发起深读的篇数
            deep_succeeded_count   成功取得有效正文的篇数
            v7_evaluated_count     实际进入 v7 相关性判断的篇数
            unevaluated_count      未进入 v7 的篇数

        未评估的四类原因（**都不是 v7 判 low**）：

        - ``not_selected_by_prerank``：召回但未进深读名单（PreRank 名额有限）
        - ``wall_budget_hit``：深读墙钟预算耗尽，来不及采
        - ``deep_fetch_failed``：深读失败（超时 / 页面异常）
        - ``empty_body``：正文为空 → v7 判 ``incomplete``，**不折算为 low**

        注意 ``v7 判 low`` 只出现在 ``material_gate.rejects`` 里，
        与本键的 ``unevaluated_*`` 是两套互斥语义。
        """
        not_selected = max(0, int(recalled_count) - int(prerank_selected_count))
        # 墙钟耗尽：名单里有、但根本没发起深读的篇数
        wall_hit = (
            int(wall_budget_hit)
            * max(0, int(prerank_selected_count) - int(deep_attempted_count))
        )
        # 深读失败 = 发起过、但没拿到可用正文（含空正文）
        failed_total = max(0, int(deep_attempted_count) - int(deep_succeeded_count))
        # 空正文是失败的**子集**，单独拆出以免重复计数
        empty_n = min(int(empty_body), failed_total)
        failed_only = failed_total - empty_n
        reasons = {
            # 召回但未进深读名单 —— **预期行为**（深读名额有限，不是异常）
            "not_selected_by_prerank": not_selected,
            # 深读墙钟预算耗尽，来不及采 —— 异常损失，必须显式报告
            "wall_budget_hit": wall_hit,
            # 深读失败（超时 / 页面异常）—— 异常损失
            "deep_fetch_failed": failed_only,
            # 正文为空 → v7 判 incomplete（**不折算为 low**）
            "empty_body": empty_n,
        }
        # 未进入 v7 的篇数 = 名单 - 成功取得正文
        #   = 墙钟耗尽未采 + 深读失败（含空正文）
        # （失败的候选同样没有进入 v7 —— 它们既没被 v7 判 low，也没被 v7 判 high）
        unevaluated = wall_hit + failed_total
        reasons["not_evaluated_total"] = unevaluated
        # 异常损失合计（不含"未选中"，那是预期行为）→ 用于状态码/消息告警
        anomaly = wall_hit + failed_total
        reasons["anomaly_loss_count"] = anomaly
        return {
            "recalled_count": int(recalled_count),
            "prerank_selected_count": int(prerank_selected_count),
            "deep_attempted_count": int(deep_attempted_count),
            "deep_succeeded_count": int(deep_succeeded_count),
            "v7_evaluated_count": int(v7_evaluated_count),
            "unevaluated_count": unevaluated,
            "unevaluated_reasons": reasons,
            "anomaly_loss_count": anomaly,
            "semantics": (
                "unevaluated != v7_low; v7_low 仅见 material_gate.rejects"
            ),
        }

    def _fill_v7_funnel_counts(self) -> None:
        """v7 调用**之后**补写漏斗的 v7 相关计数（阶段六 A6-4）。

        8 个计数中的 v7 四项来自 ``_material_gate_obs``（v7 自身的观测）：
        - ``v7_attempted``   = v7 实际发起判断的篇数（evaluated_count）
        - ``v7_succeeded``   = 取得有效判定（ok）的篇数（high + medium + low）
        - ``v7_eval_failed`` = v7 调用/解析失败（failed_count）
        - ``v7_incomplete``  = 正文缺失/不完整（incomplete_count）

        **口径隔离**：v7 判定失败 ≠ v7 判 low；incomplete ≠ low。
        """
        fn = getattr(self, "_candidate_funnel", None) or {}
        mg = getattr(self, "_material_gate_obs", None) or {}
        if not fn:
            return
        fn["v7_attempted"] = int(mg.get("evaluated_count", 0) or 0)
        fn["v7_high"] = int(mg.get("high_count", 0) or 0)
        fn["v7_medium"] = int(mg.get("medium_count", 0) or 0)
        fn["v7_low"] = int(mg.get("low_count", 0) or 0)
        fn["v7_incomplete"] = int(mg.get("incomplete_count", 0) or 0)
        fn["v7_eval_failed"] = int(mg.get("failed_count", 0) or 0)
        # 成功获得有效判定 = ok 且给出方向档（high/medium/low）
        fn["v7_succeeded"] = (
            int(fn["v7_high"]) + int(fn["v7_medium"]) + int(fn["v7_low"])
        )
        self._candidate_funnel = fn

    def _candidate_funnel_fullpool_obs(
        self,
        *,
        effective_candidate_count: int,
        body_fetch_attempted: int,
        body_fetch_succeeded: int,
        body_reused: int,
        body_fetch_failed: int,
        v7_attempted: int,
        v7_succeeded: int,
        v7_eval_failed: int,
        v7_high: int = 0,
        v7_medium: int = 0,
        v7_low: int = 0,
        v7_incomplete: int = 0,
    ) -> dict:
        """阶段六 A6-4：**8 个独立计数**的候选漏斗观测。

        取代 A5 的六级漏斗（``not_selected_by_prerank`` 已无意义 ——
        A6-4 取消了 PreRank 截断，候选池全量进入 v7）。

        8 个计数（严格区分，不可混同）::

            effective_candidate_count  清理后唯一候选数
            body_fetch_attempted       正文采集尝试数（不含 body_reused）
            body_fetch_succeeded       取得真实正文数（不含 body_reused）
            body_reused                从已有 Bundle 复用正文数
            body_fetch_failed          正文获取失败数
            v7_attempted               发起 v7 判定的数量
            v7_succeeded               成功获得有效判定的数量
            v7_eval_failed             v7 调用或解析失败数量

        **两条不可混淆的口径**：
        - 正文获取失败 ≠ v7 判定失败
        - v7 判定失败 ≠ v7 判定为 low
        """
        return {
            "effective_candidate_count": int(effective_candidate_count),
            "body_fetch_attempted": int(body_fetch_attempted),
            "body_fetch_succeeded": int(body_fetch_succeeded),
            "body_reused": int(body_reused),
            "body_fetch_failed": int(body_fetch_failed),
            "v7_attempted": int(v7_attempted),
            "v7_succeeded": int(v7_succeeded),
            "v7_eval_failed": int(v7_eval_failed),
            # v7 方向分档（独立统计，不与上面的计数混同）
            "v7_high": int(v7_high),
            "v7_medium": int(v7_medium),
            "v7_low": int(v7_low),
            "v7_incomplete": int(v7_incomplete),
            # 成功正文总数 = succeeded + reused
            "body_total_succeeded": int(body_fetch_succeeded) + int(body_reused),
            "legacy_max_deep_reads": int(self.budget.max_deep_reads or 0),
            "semantics": (
                "body_fetch_failed != v7_eval_failed; "
                "v7_eval_failed != v7_low; "
                "not_selected_by_prerank 已废弃（A6-4 取消 PreRank 截断）"
            ),
        }

    def _unevaluated_note(self) -> str:
        """未评估候选的可读说明（用于 status.message）。

        阶段六 A6-4：新漏斗（8 计数）下 —— 提示**正文获取失败**与 **v7 判定失败**
        两类异常损失；两者**都不等于** v7 判 low。

        兼容旧六级漏斗格式（``unevaluated_reasons``），旧路径仍可读。
        """
        fn = getattr(self, "_candidate_funnel", None) or {}
        if not fn:
            return ""

        # ── 新格式（A6-4：8 个独立计数）──
        if "body_fetch_failed" in fn or "v7_eval_failed" in fn:
            body_failed = int(fn.get("body_fetch_failed", 0) or 0)
            v7_failed = int(fn.get("v7_eval_failed", 0) or 0)
            total = body_failed + v7_failed
            if total <= 0:
                return ""
            bits = []
            if body_failed:
                bits.append(f"正文获取失败 {body_failed} 篇")
            if v7_failed:
                bits.append(f"相关性判断失败 {v7_failed} 篇")
            return (
                f"另有 {total} 篇未获得有效相关性判断（" + "、".join(bits) + "）"
                "，这些未经 v7 判定，不代表内容不相关。"
            )

        # ── 旧格式（A5 六级漏斗）──
        anomaly = int(fn.get("anomaly_loss_count", 0) or 0)
        if anomaly <= 0:
            return ""
        reasons = fn.get("unevaluated_reasons") or {}
        bits = []
        if reasons.get("wall_budget_hit"):
            bits.append(f"墙钟预算耗尽未采 {reasons['wall_budget_hit']} 篇")
        if reasons.get("deep_fetch_failed"):
            bits.append(f"深读失败 {reasons['deep_fetch_failed']} 篇")
        if reasons.get("empty_body"):
            bits.append(f"正文为空 {reasons['empty_body']} 篇")
        return (
            f"另有 {anomaly} 篇未进入相关性判断（" + "、".join(bits) + "）"
            "，这些未经 v7 判定，不代表内容不相关。"
        )

    # ------------------------------------------------------------------
    # 阶段六 A6-3：正文前移（候选池完成后立即采正文，写入 Bundle 并复用）
    # ------------------------------------------------------------------

    def _split_pool_by_bundle_body(
        self, cards: List[CandidateCard]
    ) -> tuple[List[CandidateCard], List[CandidateCard]]:
        """按 Bundle 是否已有**真实正文**拆分候选。

        返回 (需采集的候选, 可复用的候选)。

        复用判据见 ``note_bundle_store.has_real_body``：
        空正文 / 纯空白 / 只有标题兜底 / 只有互动数据 → **不算**已有正文，必须采集。
        """
        from app.services.note_bundle_store import load_bundle_real_body

        need: List[CandidateCard] = []
        reuse: List[CandidateCard] = []
        for card in cards:
            url = (card.url or "").strip()
            if not url:
                continue
            try:
                existing = load_bundle_real_body(url)
            except Exception:
                existing = None
            if existing:
                reuse.append(card)
            else:
                need.append(card)
        return need, reuse

    async def _fetch_bodies_for_pool(
        self,
        page,
        cards: List[CandidateCard],
    ) -> List[Any]:
        """在**候选池完成后**采集正文（阶段六 A6-3 正文前移）。

        采集范围 = 候选池中的**全部有效唯一候选**（不受旧 PreRank 40 篇截断限制）。

        - 复用现有采集器（不新写第三套）：
          · Hybrid 入口   → ``HybridBodyFetcher.fetch_serial``（Playwright DOM）
          · Playwright 入口 → ``_fetch_note_detail``（Playwright DOM）
        - 单篇失败**不中断**整批（采集器内部已保证；此处再加一层防御）。
        - 正文写入走 ``upsert_body_only``（采集器内部调用，不覆盖互动/评论）。
        """
        from app.services.research.hybrid_body_fetcher import HybridBodyFetcher

        body_fetcher = HybridBodyFetcher(
            per_note_timeout_sec=self._hybrid_body_per_note_timeout_sec(),
            wall_sec=self._hybrid_body_wall_sec(),
        )

        def _on_body(res: Any) -> None:
            mark = "OK" if res.ok else ("TIMEOUT" if res.timed_out else "FAIL")
            _console_print(
                f"  [body-only] {mark} {res.url[-28:]} "
                f"chars={len(res.raw_content or '')} "
                f"err={res.error or ''} ms={res.elapsed_ms}"
            )

        try:
            return await body_fetcher.fetch_serial(page, cards, on_result=_on_body)
        except Exception as e:  # noqa: BLE001
            # 采集器整体异常（如页面失效）→ 如实记录，不中断后续流程
            _console_print(f"  ! 正文前移采集异常：{type(e).__name__}: {e}")
            return []

    def _note_item_from_bundle(
        self,
        card: CandidateCard,
        body: str,
    ) -> NoteItem:
        """用 Bundle 中已存在的正文构造 NoteItem（**不发起任何采集请求**）。

        阶段六 A6-3：正文前移后，下游 DeepFetch 阶段不得重复采集同一篇正文。
        互动三项从 Bundle 读取；``metrics_known`` 为 False 时按 unknown 处理
        （不进互动排序、不得当作真实 0）。
        """
        from app.services.note_bundle_store import extract_note_id, load_bundle

        url = (card.url or "").strip()
        title = ""
        likes = 0
        collects = 0
        comments = 0
        metrics_unknown = True
        author = card.author
        try:
            nid = extract_note_id(url, fallback="")
            bundle = load_bundle(nid) if nid and nid != "unknown" else None
        except Exception:
            bundle = None
        if bundle is not None:
            title = (bundle.title or "").strip()
            m = bundle.meta_metrics
            likes = int(getattr(m, "likes", 0) or 0)
            collects = int(getattr(m, "collects", 0) or 0)
            comments = int(getattr(m, "comments", 0) or 0)
            metrics_unknown = not bool(getattr(bundle, "metrics_known", False))
            author = bundle.author or card.author
        if metrics_unknown:
            self._note_metrics_unknown.add(url)
        return NoteItem(
            title=(title or "未命名")[:100],
            content=body,
            author=author,
            comments=comments,
            likes=likes,
            favorites=collects,
            tags=[],
            publish_time=None,
            url=url,
            content_type="图文",
            keyword_used=card.keyword,
        )

    def _body_prefetch_obs(
        self,
        *,
        effective_candidate_count: int,
        reused: int,
        attempted: int,
        succeeded: int,
        failed: int,
    ) -> dict:
        """阶段六 A6-3：正文采集的正式统计口径。

        口径（严格区分，不可混同）：

        - ``body_fetch_attempted``：**不含** body_reused
        - ``body_fetch_succeeded``：**不含** body_reused
        - 成功正文总数 = ``body_fetch_succeeded`` + ``body_reused``
        - 正文采集失败**不是** v7 判 low；尚未进入 v7 的候选**也不是** v7 判 low
        """
        return {
            "effective_candidate_count": int(effective_candidate_count),
            "body_fetch_attempted": int(attempted),
            "body_fetch_succeeded": int(succeeded),
            "body_reused": int(reused),
            "body_fetch_failed": int(failed),
            "body_total_succeeded": int(succeeded) + int(reused),
            "semantics": (
                "body_fetch_failed != v7_low; "
                "body_fetch_attempted/succeeded 均不含 body_reused"
            ),
        }

    def _deep_quota(self) -> int:
        """本次候选名额（阶段六 A6-4：**由候选池规模决定，不再按 40 截断**）。

        阶段五 A5：
        - 旧实现 ``min(max_deep_reads, target_count * 2)`` 把**最终入选数**
          （target_count）反向绑到了**深读预算**上 —— 深读量本该是"愿意花
          资源深读多少篇"，不该由"最终要给创作几篇"推导。
        - A5 实现只取 ``budget.max_deep_reads``（standard 档 = 40）。

        阶段六 A6-4：
        - **取消 40 篇截断职责**。正文采集量改由**有效候选池规模**决定
          （A6-2 的候选池目标 90 + A6-3 的正文前移）。
        - ``budget.max_deep_reads`` **数值保留不动**（``budget.py`` 不改），
          但**不再参与本链路的截断**；历史值记入 ``legacy_max_deep_reads``
          供对照，避免新旧预算含义混淆。
        - ``_deep_quota()`` 保留为**观测/兼容口径**，返回 legacy 值。

        **最终入选上限不变**：仍是 ``max_n = min(20, target_count)``
        （见 ``hybrid_material_selector._resolve_max_n``）。
        """
        return int(self.budget.max_deep_reads or 0)

    def _candidate_quota_for_v7(self) -> int:
        """本次进入 v7 的**候选名额**（阶段六 A6-4：全池，不按 40 截断）。

        取**有效候选池的实际规模**（而非固定 40）：
        - 候选池为空 → 0
        - 候选池规模 → 该值（上限由候选池自身决定，无额外硬上限）

        因此 ``select_candidates_round_robin`` 的 ``limit`` 与 ``max_pool``
        都取该值 → **不触发任何截断**，且保留 A5 的 round-robin 交错序。
        """
        return int(len(self.pool))

    # ------------------------------------------------------------------
    # 阶段六 A6-2：有效候选池（配额 / 去重 / 均匀分配 / 补召回）
    # ------------------------------------------------------------------

    # A6-1 实测基线：同一次搜索会话内连续 8 轮滚动，累计 110 篇唯一文章，
    # 每轮新增 10-14 篇（无衰减），滚动成本 ≈1.26s/轮，DOM 卡片数全程恒为 30。
    A6_SUPPLEMENT_MAX_ROUNDS = 8
    # 每词补召回允许的**额外原始卡片数**上限（独立于 max_recall_per_query）。
    # 实测首轮即可得 27 篇有效候选，目标 22-23 篇 → 30-40 留足过滤余量。
    A6_SUPPLEMENT_RAW_LIMIT = 40
    # 全局唯一有效候选目标（去重 + 清理 + 视频排除之后）。
    A6_POOL_TARGET = 90
    # 浏览器侧 evaluate 的**硬超时**（秒）。
    # ⚠️ Playwright 的 `page.evaluate` **本身没有超时**：页面 JS 卡住
    #   （如搜索页报错、脚本死循环）时协程会永久挂起，整个采集进程冻结
    #   —— 2026-12-13 真实 run 中发生过（22:04:37 后进程 CPU 与浏览器日志全冻结）。
    #   这里用 `asyncio.wait_for` 兜底：超时即抛 TimeoutError，
    #   由调用方的既有失败处理接管，**不改变**任何解析/筛选/召回策略。
    EVALUATE_TIMEOUT_SEC = 30.0

    # ── 采集预算档位（crawl_depth）常量 ─────────────────────────────────
    # 快速档候选池目标（= A6_POOL_TARGET 的 53%）。
    # 依据：v7 名额 = len(self.pool) ⇒ 池子直接决定 LLM 评估次数
    #      （16 个真实 run 外推：池 90 → 78 次/轮；池 48 → 47 次/轮，-40%）。
    #      产出不变：合格素材 34.9 篇 ≫ 目标 12-20 篇。
    QUICK_POOL_TARGET = 48

    # 正文阶段墙钟预算（秒）—— 按采集档位。
    # 依据：候选池 90 × 单篇正文中位 4.18s ≈ 376s ⇒ 300s 会让约 8.9 篇/run
    #      采不到正文（未入库 ⇒ 下次被召回要重抓一遍，是真实隐性成本）。
    #      400s 把该数字降到 3.6 篇（-60%）。
    DEEP_BODY_WALL_SEC = 400.0
    # 快速档池小（48 × 4.18s ≈ 201s），300s 已绰绰有余
    # （Quick @300 的未入库正文仅 0.9 篇 ⇒ 再花 100s 换 0.6 篇不值）。
    QUICK_BODY_WALL_SEC = 300.0

    def _pool_quota_plan(self, keyword_count: int) -> List[int]:
        """把全局候选目标按词数**均匀分配**（除不尽时先多后少）。

        阶段六 A6-2：任意两词的有效候选数相差 ≤1（相对均匀）。
        """
        total = int(self._candidate_pool_target or self.A6_POOL_TARGET)
        n = max(1, int(keyword_count))
        per = total // n
        remainder = total % n
        return [per + (1 if i < remainder else 0) for i in range(n)]

    async def _recall_more_in_session(
        self,
        page: Page,
        keyword: str,
        *,
        list_ord_offset: int = 0,
    ) -> List[CandidateCard]:
        """在**同一个搜索会话**内继续滚动并解析（不重新 goto、不新增搜索次数）。

        阶段六 A6-2：补召回用。
        - A6-1 实测：同会话连续 8 轮滚动累计 110 篇唯一文章，每轮新增 10-14 篇
          （**DOM 卡片数全程恒为 30** —— 瀑布流用新卡替换旧卡，故须按累计唯一
          身份数判断达标，不能用 DOM 卡片数）。
        - 不复用 `_recall_cards`：后者会重新 goto（等于新增一次搜索）。
        - ``list_ord_offset``：补召回轮的 DOM 序号需**接续**首轮，否则同一检索词
          内的位置会重复（1..30 又从 1 开始），破坏 round-robin 队列的稳定排序。
        """
        await self._scroll_page(page, rounds=1)
        # 懒加载等待（比 `_scroll_page` 内的 0.3-0.5s 更保守，对齐 A6-1 实测）
        await asyncio.sleep(random.uniform(0.6, 1.0))
        if self._batch_recall_enabled():
            out, _dom_cards = await self._parse_cards_batch(page, keyword)
        else:
            out, _dom_cards = await self._parse_cards_serial(page, keyword)
        if list_ord_offset:
            for card in out:
                if card.list_ord is not None:
                    card.list_ord = int(card.list_ord) + int(list_ord_offset)
                if card.source_positions:
                    for p in card.source_positions:
                        if isinstance(p, dict) and p.get("list_ord") is not None:
                            p["list_ord"] = int(p["list_ord"]) + int(list_ord_offset)
        return out

    def _dedupe_cards_for_pool(
        self,
        cards: List[CandidateCard],
        *,
        keyword: str,
    ) -> tuple[List[CandidateCard], int, int]:
        """按**首次归属**原则筛选本轮卡片。

        阶段六 A6-2：重复必须在 ``CandidatePool.add()`` **之前**拦截 ——
        ``add()`` 遇重复会走 merge 分支**合并 keywords 归属**，导致一张卡同时
        挂到多个检索词下，破坏 round-robin 队列归属。

        去重双口径：完整 URL 相同 **或** note_id 相同（防 xsec_token 变化）。

        返回 (可入库卡片, 跳过重复数, 跳过无效数)。
        """
        from app.services.note_bundle_store import extract_note_id

        out: List[CandidateCard] = []
        dup = 0
        invalid = 0
        for card in cards:
            url = (card.url or "").strip()
            if not url:
                invalid += 1
                continue
            if card.is_video:
                invalid += 1
                continue
            nid = extract_note_id(url, fallback="")
            if self.pool.is_duplicate(url, nid):
                dup += 1
                continue
            out.append(card)
        return out, dup, invalid

    def _admit_cards_to_pool(
        self,
        cards: List[CandidateCard],
        *,
        keyword: str,
        limit: Optional[int] = None,
    ) -> tuple[int, int, int]:
        """把卡片按首次归属写入候选池。

        返回 (新增数, 跳过重复数, 跳过无效数)。
        """
        allowed, dup, invalid = self._dedupe_cards_for_pool(cards, keyword=keyword)
        added = 0
        for card in allowed:
            if limit is not None and added >= limit:
                break
            if self.pool.add(card):
                added += 1
            else:
                # add() 内部判定为重复（缓存命中等）→ 计入重复，不合并计数
                dup += 1
        return added, dup, invalid

    def _hybrid_body_wall_sec(self) -> float:
        """Hybrid 正文阶段墙钟预算（调用级，按采集档位 crawl_depth）。

        不修改全局 OPENCLI_DEEP_FETCH_WALL_SEC / 全局 tier 预算；
        OpenCLI 与 Playwright 执行机制不同，预算不共用。

        ⚠️ **不改** `DEFAULT_BODY_WALL_SEC`（采集器默认值保持 300）——
        探针等旧调用仍按 300 走，行为不变。
        ⚠️ 这里只按**本次请求的档位**返回，`budget_tier` 语义不同，不参与。
        """
        if self._crawl_depth == "quick":
            return float(self.QUICK_BODY_WALL_SEC)   # 300
        return float(self.DEEP_BODY_WALL_SEC)        # 400

    def _hybrid_body_per_note_timeout_sec(self) -> float:
        """Hybrid 单篇正文采集超时（调用级）。"""
        from app.services.research.hybrid_body_fetcher import (
            DEFAULT_PER_NOTE_TIMEOUT_SEC,
        )

        return float(DEFAULT_PER_NOTE_TIMEOUT_SEC)

    async def _fetch_comments_for_selected(self, notes: List[NoteItem]):
        """阶段三第 6 项：对已入选材料补采评论。

        硬边界：
        - **失败不影响入选**：本方法不修改 ``notes`` 的长度或成员，
          任何异常都被吞掉并记录到观测；已入选笔记一律保留在 ``self.collected``。
        - **预算不扩大**：上限取 ``budget.max_comment_reads``
          （阶段六 A6-11 后 standard 档 = 20，与入选硬上限对齐）。
        - **不重复覆盖已有评论**：合并去重，见 ``note_bundle_store.merge_comments``。
        - **NoteItem 计数同步更新**：避免 Writer 只看到旧计数。
        """
        from app.services.research.hybrid_comment_fetcher import (
            CommentFetchStats,
            HybridCommentFetcher,
        )

        cap = int(getattr(self.budget, "max_comment_reads", 0) or 0)
        if not notes or cap <= 0:
            return CommentFetchStats(candidates=len(notes))

        fetcher = HybridCommentFetcher(max_reads=cap)
        try:
            stats = await fetcher.fetch_for_selected(notes, max_reads=cap)
        except Exception as e:
            # 极端情况：评论模块整体异常 → 保留全部入选笔记
            _console_print(f"  ! 评论采集异常（不影响入选）: {type(e).__name__}: {e}")
            return CommentFetchStats(candidates=len(notes), failed=len(notes))

        # 预算计数同步到全局预算观测（Hybrid 入口此前不消耗评论预算）
        try:
            self.budget.comment_reads_used += int(stats.attempted)
        except Exception:
            pass

        d = stats.to_dict()
        _console_print(
            f"[Comments/post-select] 候选 {d['candidates']} 尝试 {d['attempted']} "
            f"成功 {d['ok']} 失败 {d['failed']} 空 {d['empty']} "
            f"合并 {d['merged']}（新评论 {d['new_comments']} 条）"
            f"跳过 {d['skipped_budget']} elapsed={d['elapsed_sec']}s"
        )
        if stats.session_guard:
            _console_print("  [Comments] 会话失效，剩余评论读取已停止（入选材料不受影响）")
        await self._aemit_progress("deep_fetch", comment_fetch=d)
        return stats

    async def _analyze_comments_for_selected(
        self, notes: List[Any]
    ) -> Dict[str, Any]:
        """采集后立即补跑评论分析（阶段六 A6-11）。

        目的：让「采集」与「分析」在同一次运行内闭合 ——
        选题环节（``content_opportunity``）读的是 ``bundle.comment_snapshot``，
        若只靠 UI 触发补跑，采集完到 UI 打开之间存在空窗，
        选题会降级成「仅用原始评论摘录」，看不到共识/分歧/金句。

        硬边界：
        - **失败不影响入选**：任何异常都被吞掉并记入观测；
          ``self.collected`` 完全不受影响。
        - **幂等**：已有 snapshot 的帖子自动跳过（由 enrich 内部判定）。
        - **不阻塞事件循环**：用 ``asyncio.to_thread`` 包裹同步的 LLM 调用。
        - **上限统一**：默认走 ``sample_cards.COMMENT_ANALYZE_MAX``
          （= 20，与评论采集预算 / 入选硬上限同口径）。
        """
        obs: Dict[str, Any] = {
            "candidates": len(notes or []),
            "analyzed": 0,
            "failed": 0,
            "skipped": 0,
            "with_comments_raw": 0,
            "error": "",
        }
        if not notes:
            return obs

        try:
            from app.services.research.sample_cards import (
                enrich_comment_snapshots_for_items,
            )

            items = [
                {
                    "note_id": getattr(n, "note_id", "") or "",
                    "url": getattr(n, "url", "") or "",
                    "likes": int(getattr(n, "likes", 0) or 0),
                    "favorites": int(getattr(n, "favorites", 0) or 0),
                    "comments": int(getattr(n, "comments", 0) or 0),
                }
                for n in notes
            ]
            stats = await asyncio.to_thread(
                enrich_comment_snapshots_for_items, items
            )
            obs.update(
                {
                    "analyzed": int(stats.get("analyzed", 0) or 0),
                    "failed": int(stats.get("failed", 0) or 0),
                    "skipped": int(stats.get("skipped", 0) or 0),
                    "with_comments_raw": int(
                        stats.get("with_comments_raw", 0) or 0
                    ),
                }
            )
            if obs["analyzed"]:
                _console_print(
                    f"[Comments/analyze] 生成快照 {obs['analyzed']} 篇"
                    f"（有评论 {obs['with_comments_raw']}，失败 {obs['failed']}）"
                )
            await self._aemit_progress("deep_fetch", comment_analysis=obs)
        except Exception as e:
            # 极端情况：分析模块整体异常 → 保留全部入选笔记
            obs["error"] = f"{type(e).__name__}: {e}"[:200]
            _console_print(
                f"  ! 评论分析异常（不影响入选）: {type(e).__name__}: {e}"
            )
        return obs

    def _prerank_with_coverage(
        self,
        deep_quota: int,
        *,
        mode: str = "platform_order",
    ) -> List[CandidateCard]:
        """按召回规则截取深采候选（不再用点赞/标题/日期/作者评分选人）。

        mode:
        - ``platform_order``：按召回池全局插入序截取（先到先得）
        - ``round_robin``：按查询轮流分配，保证多查询召回公平占位
          （每查询按其自身 list_ord 建队列，固定查询顺序轮流取）

        方法名保留以兼容调用点与观测字段。
        """
        executed = list(self.used_keywords or self.request.keywords or [])
        pool_cards = self.pool.all_cards()
        self._recall_pool_obs = serialize_recall_pool(pool_cards)

        # 阶段六 A6-4：**不再按 40 截断**，但**调用方显式给定的 limit 仍生效**。
        # - 调用方传 `_candidate_quota_for_v7()`（= 候选池规模）→ 取全池
        # - 调用方传显式数字（如测试里的 top_k=3）→ 仍取该数量
        # `max_pool` 取 `max(limit, 池规模)` → **不额外截断**候选池。
        # round_robin 的**交错序语义保持不变**（A5 的跨检索词公平性不受影响）。
        _limit = max(0, int(deep_quota))
        _cap = max(_limit, len(pool_cards))

        if mode == "round_robin":
            ranked = select_candidates_round_robin(
                pool_cards,
                limit=_limit,
                max_pool=_cap,
                exclude_video=True,
                queries=executed or None,
            )
            self._round_robin_alloc_obs = build_round_robin_allocation(
                pool_cards,
                ranked,
                executed_queries=executed or None,
                limit=_limit,
            )
        else:
            ranked = select_candidates_platform_order(
                pool_cards,
                limit=_limit,
                max_pool=_cap,
                exclude_video=True,
            )
            self._round_robin_alloc_obs = {}

        self._keyword_coverage = build_keyword_coverage(
            pool_cards,
            ranked,
            executed_queries=executed or None,
        )
        self._prerank_phase_stats = {
            "phase1": 0,
            "phase2": 0,
            "mode": mode,
        }
        self._prerank_selected_obs = [
            {
                "url": c.url or "",
                "score": None,
                "reason": mode,
                "keyword": c.keyword or "",
                "keywords": list(c.keywords or []),
                "list_ord": c.list_ord,
                "source_positions": list(c.source_positions or []),
            }
            for c in ranked
        ]
        # 全池去留观测：入选 / 视频跳过 / 未进配额
        selected_urls = {c.url for c in ranked if c.url}
        decisions: List[dict] = []
        seen: Set[str] = set()
        for card in pool_cards:
            url = card.url or ""
            if not url or url in seen:
                continue
            seen.add(url)
            if url in selected_urls:
                decisions.append(
                    {
                        "url": url,
                        "title": (card.title or "")[:120],
                        "list_likes": card.list_likes,
                        "keyword": card.keyword or "",
                        "keywords": list(card.keywords or []),
                        "score": None,
                        "reason": mode,
                        "selected": True,
                        "skip_reason": "",
                        "list_ord": card.list_ord,
                        "source_positions": list(card.source_positions or []),
                    }
                )
            elif card.is_video:
                decisions.append(
                    {
                        "url": url,
                        "title": (card.title or "")[:120],
                        "list_likes": card.list_likes,
                        "keyword": card.keyword or "",
                        "keywords": list(card.keywords or []),
                        "score": None,
                        "reason": "",
                        "selected": False,
                        "skip_reason": "视频剔除",
                        "list_ord": card.list_ord,
                        "source_positions": list(card.source_positions or []),
                    }
                )
            else:
                decisions.append(
                    {
                        "url": url,
                        "title": (card.title or "")[:120],
                        "list_likes": card.list_likes,
                        "keyword": card.keyword or "",
                        "keywords": list(card.keywords or []),
                        "score": None,
                        "reason": f"{mode}_not_in_quota",
                        "selected": False,
                        "skip_reason": "",
                        "list_ord": card.list_ord,
                        "source_positions": list(card.source_positions or []),
                    }
                )
        self._prerank_decisions_obs = decisions
        return ranked

    def _build_response(self, status: ResearchStatus) -> SearchCrawlResponse:
        brief = self._research_brief or self.request.research_brief
        budget_snap = self.budget.snapshot()
        # 阶段耗时并入 budget_used，便于 result.json 持久化与诊断
        budget_snap["stage_timings_ms"] = dict(self._stage_timings_ms)
        # 阶段三第 4 项：互动计数获取与未知互动观测（旁路键）
        if getattr(self, "_body_fetch_stats", None):
            budget_snap["body_fetch_stats"] = dict(self._body_fetch_stats)
        if getattr(self, "_note_metrics_unknown_obs", None):
            budget_snap["metrics_unknown_notes"] = dict(self._note_metrics_unknown_obs)
        # 阶段三第 6 项：筛选后评论采集观测（旁路键）
        if getattr(self, "_comment_fetch_obs", None):
            budget_snap["comment_fetch"] = dict(self._comment_fetch_obs)
        # 阶段六 A6-11：采集后评论分析观测（旁路键）
        # 与 comment_fetch 分开，便于区分「采到了」与「分析出了」。
        if getattr(self, "_comment_analysis_obs", None):
            budget_snap["comment_analysis"] = dict(self._comment_analysis_obs)
        # 阶段三：Round-robin 名额分配观测（旁路键）
        if getattr(self, "_round_robin_alloc_obs", None):
            budget_snap["round_robin_allocation"] = dict(self._round_robin_alloc_obs)
        if self._keyword_coverage:
            budget_snap["keyword_coverage"] = dict(self._keyword_coverage)
        # 阶段六 A6-2：有效候选池配额统计（每词目标/实际/跳过重复/未达标原因）
        if getattr(self, "_keyword_pool_stats", None):
            budget_snap["keyword_pool_stats"] = [dict(x) for x in self._keyword_pool_stats]
            budget_snap["candidate_pool_target"] = int(
                self._candidate_pool_target or self.A6_POOL_TARGET
            )
        # 阶段六 A6-3：正文前移统计（尝试/成功/复用/失败；口径见 _body_prefetch_obs）
        if getattr(self, "_body_prefetch_stats", None):
            budget_snap["body_prefetch"] = dict(self._body_prefetch_stats)
        # 阶段六 A6-4：历史深读预算值记录（**仅记录，不参与新链路截断**）。
        # 避免「旧报告按 40 的含义解释、新链路实际不按 40 截断」的混淆。
        budget_snap["legacy_max_deep_reads"] = int(self.budget.max_deep_reads or 0)
        # 阶段五 A5-3：候选漏斗六级计数（未评估 ≠ v7 判 low）
        if getattr(self, "_candidate_funnel", None):
            budget_snap["candidate_funnel"] = dict(self._candidate_funnel)
        if self._prerank_phase_stats:
            budget_snap["prerank_phases"] = dict(self._prerank_phase_stats)
        # O1 / O2 / 漏斗观测（旁路键；旧消费者忽略即可）
        if self._recall_pool_obs:
            budget_snap["recall_pool"] = list(self._recall_pool_obs)
        if self._prerank_selected_obs:
            budget_snap["prerank_selected"] = list(self._prerank_selected_obs)
        if self._prerank_decisions_obs:
            budget_snap["prerank_decisions"] = list(self._prerank_decisions_obs)
        if self._deeprank_obs:
            if "rejects" in self._deeprank_obs:
                budget_snap["deeprank_rejects"] = list(
                    self._deeprank_obs.get("rejects") or []
                )
            if "accepted" in self._deeprank_obs:
                budget_snap["deeprank_accepted"] = list(
                    self._deeprank_obs.get("accepted") or []
                )
        # 阶段四 B：v7 单维相关性筛选观测（**新语义**，与上面 deeprank_* 明确区分）
        # 阶段五 A3：三入口统一到 v7 后，**三个入口都不再产出** deeprank_* 键
        # （`_deeprank_obs` 恒为空）；此分支保留仅为兼容**手工写入** `_deeprank_obs`
        # 的既有消费方（如 tests/test_o1_o2_observability.py），不做清理。
        # 本键为 v7 专用，消费方请勿混用。
        if getattr(self, "_material_gate_obs", None):
            budget_snap["material_gate"] = dict(self._material_gate_obs)
            budget_snap["material_gate_semantics"] = (
                "v7_single_dimension_relevance"
            )
        # M10a：被 Brief 截断/折叠掉的词（dict 键，非 Schema 字段）
        if brief is not None:
            brief_kws = [str(k).strip() for k in (brief.search_keywords or []) if str(k).strip()]
            effective = {str(k).strip() for k in (self.request.keywords or []) if str(k).strip()}
            dropped = [k for k in brief_kws if k not in effective]
            if dropped:
                budget_snap["dropped_keywords"] = dropped
        return SearchCrawlResponse(
            target_count=self.request.target_count,
            count=len(self.collected),
            used_keywords=self.used_keywords,
            items=self.collected,
            research_status=status.code,
            research_message=status.message,
            evidence_level=status.evidence_level,
            recalled=status.recalled,
            preranked=status.preranked,
            deep_fetched=status.deep_fetched,
            budget_used=budget_snap,
            research_brief=brief,
            effective_search_keywords=list(self.request.keywords or []),
            account_id=(self.request.account_id or None),
        )

    def _emit_progress(self, stage: str, **kwargs) -> None:
        if not self._on_progress:
            return
        try:
            self._on_progress(stage, **kwargs)
        except Exception:
            pass

    async def _offload_io(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """将阻塞磁盘 I/O 放到工作线程，避免阻塞事件循环（HTTP 假死）。"""
        if self._on_blocking_io is not None:
            self._on_blocking_io()
        return await asyncio.to_thread(fn, *args, **kwargs)

    def _ckpt(self, stage: str, extra_urls: Optional[List[str]] = None, accepted: Optional[List[str]] = None) -> None:
        try:
            save_checkpoint(
                CheckpointState(
                    run_id=self.run_id,
                    stage=stage,
                    used_keywords=list(self.used_keywords),
                    candidate_urls=extra_urls or list(self.pool.urls()),
                    accepted_urls=accepted or [],
                    budget=self.budget.snapshot(),
                )
            )
        except Exception:
            pass
        # 任务进度（与 checkpoint 解耦；供后台 run status 查询）
        payload = {
            "recalled": len(self.pool),
            "preranked": len(extra_urls) if extra_urls is not None else None,
            "deep_accepted": len(accepted) if accepted is not None else None,
        }
        clean = {k: v for k, v in payload.items() if v is not None}
        self._emit_progress(stage, **clean)

    async def _ackpt(self, stage: str, extra_urls: Optional[List[str]] = None, accepted: Optional[List[str]] = None) -> None:
        """_ckpt 的异步版：文件写入/进度落盘放到工作线程，不阻塞事件循环。"""
        try:
            state = CheckpointState(
                run_id=self.run_id,
                stage=stage,
                used_keywords=list(self.used_keywords),
                candidate_urls=extra_urls or list(self.pool.urls()),
                accepted_urls=accepted or [],
                budget=self.budget.snapshot(),
            )
            await self._offload_io(save_checkpoint, state)
        except Exception:
            pass
        payload = {
            "recalled": len(self.pool),
            "preranked": len(extra_urls) if extra_urls is not None else None,
            "deep_accepted": len(accepted) if accepted is not None else None,
        }
        clean = {k: v for k, v in payload.items() if v is not None}
        await self._aemit_progress(stage, **clean)

    async def _aemit_progress(self, stage: str, **kwargs) -> None:
        if not self._on_progress:
            return
        try:
            if self._on_blocking_io is not None:
                self._on_blocking_io()
            if inspect.iscoroutinefunction(self._on_progress):
                await self._on_progress(stage, **kwargs)
            else:
                await asyncio.to_thread(self._on_progress, stage, **kwargs)
        except Exception:
            pass

    async def _deep_fetch_parallel(
        self, context: BrowserContext, cards: List[CandidateCard]
    ) -> List[NoteItem]:
        """只对 PreRank 选出的候选深读；不计为爆款。"""
        sem = asyncio.Semaphore(self.budget.detail_concurrency)
        results: List[NoteItem] = []
        lock = asyncio.Lock()

        async def one(card: CandidateCard) -> None:
            async with sem:
                detail = await context.new_page()
                try:
                    note = await self._fetch_note_detail(detail, card.to_dict())
                    if note:
                        async with lock:
                            results.append(note)
                finally:
                    await detail.close()

        await asyncio.gather(*(one(c) for c in cards))
        return results
    # ------------------------------------------------------------------
    # Phase 1: Recall — 列表元数据（不进详情）
    # ------------------------------------------------------------------

    async def _recall_via_backend(self, page: Page, keyword: str) -> List[CandidateCard]:
        """按 recall_backend 选择 Playwright 或 OpenCLI；失败时记录原因。"""
        # Playwright 路径内默认只用页面召回（完整 opencli 流水线走 _crawl_opencli）
        cards, _timing = await self._recall_cards(page, keyword)
        return cards

    async def _recall_cards(
        self, page: Page, keyword: str
    ) -> tuple[List[CandidateCard], dict]:
        """搜索页召回；返回 (cards, timing) timing 含 goto/wait/parse/elapsed_ms。

        阶段五 B-1：解析实现有两条路径，**默认仍走旧路径**。

        - 旧路径（`_parse_cards_serial`）：逐字段 locator 往返
        - 新路径（`_parse_cards_batch`）：浏览器侧单次 evaluate 批量取字段

        两条路径的**输出契约完全一致**（同一 `CandidateCard` 结构、
        同一顺序、同一去重与跳过语义），切换只影响耗时。
        """
        t0 = time.monotonic()
        search_url = f"{XHS_BASE}/search_result?keyword={quote(keyword)}&source=web_explore_feed"
        _console_print(f"  -> 打开搜索页...")
        t_goto = time.monotonic()
        try:
            await page.goto(search_url, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            _console_print(f"  [FAIL] 打开搜索页失败: {e}")
            raise
        goto_ms = int((time.monotonic() - t_goto) * 1000)
        _console_print(f"  -> 当前 URL: {page.url}")

        t_wait = time.monotonic()
        await asyncio.sleep(random.uniform(0.5, 0.9))
        await self._dismiss_popups(page)

        if await self._looks_like_login_wall(page):
            raise RuntimeError(
                "搜索页需要重新登录或人机验证。"
                "请运行 python save_xhs_login.py 重新登录后再采集（采集过程为后台无头，不再弹窗）。"
            )

        # 搜索页首屏比首页慢：goto 后约 1s 仍是空骨架（section.note-item=0），
        # 实测约 8s 才出卡。固定短 sleep 会把「还没渲染」记成 0 结果。
        appeared = await self._wait_for_search_cards(page)
        if not appeared:
            _console_print("  [WARN] 搜索页等待卡片超时，按当前 DOM 解析")

        _console_print("  -> 滚动加载卡片...")
        await self._scroll_page(page, rounds=1)
        wait_ms = int((time.monotonic() - t_wait) * 1000)

        t_parse = time.monotonic()
        if self._batch_recall_enabled():
            out, dom_cards = await self._parse_cards_batch(page, keyword)
        else:
            out, dom_cards = await self._parse_cards_serial(page, keyword)
        parse_ms = int((time.monotonic() - t_parse) * 1000)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        timing = {
            "keyword": keyword,
            "goto_ms": goto_ms,
            "wait_ms": wait_ms,
            "parse_ms": parse_ms,
            "elapsed_ms": elapsed_ms,
            "backend": "playwright",
            "dom_cards": dom_cards,
            "parsed_cards": len(out),
            # 阶段五 B-1：解析路径标记（仅诊断；下游不消费）
            "parse_path": "batch" if self._batch_recall_enabled() else "serial",
        }
        return out, timing

    # ------------------------------------------------------------------
    # 阶段五 B：批量 DOM 解析（**默认路径**；可显式回退到旧串行路径）
    # ------------------------------------------------------------------

    # 阶段五 B-3 开关：
    #   - 类属性 `BATCH_RECALL_PARSE` 默认 True —— 生产默认走**批量路径**
    #   - 环境变量 `XHS_BATCH_RECALL_PARSE` 可**显式覆盖**：
    #       "0"/"false"/"no"/"off"  → 回退到旧串行路径（紧急回退开关）
    #       "1"/"true"/"yes"/"on"   → 强制批量路径
    #       未设置                  → 跟随类属性（默认批量）
    #   不改变任何其他采集入口。
    #
    # 切换依据（阶段五 B-2 真实页面验证，4/4 查询）：
    #   VALID + CONSISTENT，27 vs 27 候选逐字段零差异，
    #   解析耗时 363,194ms → 32ms。
    BATCH_RECALL_PARSE = True

    # 浏览器侧批量提取脚本。
    # 选择器全部由 Python 侧注入（与生产常量同源），不在 JS 里硬编码，
    # 保证「测的是同一套逻辑」。
    #
    # **重要**：视频判定**不在 JS 内做**（否则该语义无法被单测覆盖）。
    # JS 只回传**原始信号**（哪些视频选择器命中、tag-area 文本），
    # 两阶段判定由 Python 侧 `_is_video_from_signals` 完成 —— 与旧路径
    # `_is_video_card` 同语义，且可被单元测试直接验证。
    _BATCH_PARSE_JS = """
    (cfg) => {
      const out = [];
      const cards = document.querySelectorAll(cfg.cardSel);
      for (let i = 0; i < cards.length; i++) {
        const el = cards[i];
        const pickText = (sel) => {
          const n = el.querySelector(sel);
          if (!n) return null;
          const t = (n.innerText || n.textContent || "").trim();
          return t ? t : null;
        };
        const pickFirstText = (sels) => {
          for (const s of sels) {
            const t = pickText(s);
            if (t) return t;
          }
          return null;
        };
        const link = el.querySelector(cfg.linkSel);
        const href = link ? link.getAttribute("href") : null;

        // ── 视频原始信号 ──
        // 阶段一：VIDEO_CARD_SELECTORS 中哪些命中（布尔数组，同序）
        const videoHits = [];
        for (const s of cfg.videoSels) {
          videoHits.push(!!el.querySelector(s));
        }
        // 阶段二：.bottom-tag-area 文本
        let tagAreaText = null;
        const ta = el.querySelector(cfg.videoTagArea);
        if (ta) {
          const txt = (ta.innerText || ta.textContent || "").trim();
          tagAreaText = txt ? txt : null;
        }

        out.push({
          href: href,
          author: pickText(cfg.authorSel),
          date: pickText(cfg.dateSel),
          title: pickFirstText(cfg.titleSels),
          like: pickFirstText(cfg.likeSels),
          video_hits: videoHits,
          tag_area_text: tagAreaText,
        });
      }
      return out;
    }
    """

    @staticmethod
    def _is_video_from_signals(
        video_hits: List[bool], tag_area_text: Optional[str]
    ) -> bool:
        """阶段五 B-1：视频判定（两阶段，与旧路径 `_is_video_card` 同语义）。

        - 阶段一：`VIDEO_CARD_SELECTORS` 任一命中 → 视频卡
        - 阶段二：`.bottom-tag-area` 文本含 `VIDEO_TYPE_KEYWORDS` 任一 → 视频卡

        参数是**原始信号**（由浏览器侧回传），因此本函数可被单元测试直接覆盖。
        """
        for hit in video_hits or []:
            if hit:
                return True
        if tag_area_text:
            for kw in VIDEO_TYPE_KEYWORDS:
                if kw in tag_area_text:
                    return True
        return False

    def _batch_recall_enabled(self) -> bool:
        """批量解析是否启用。

        优先级（环境变量 > 类属性）：
        - 环境变量显式设为假值（"0"/"false"/"no"/"off"）→ **回退到旧串行路径**
        - 环境变量显式设为真值（"1"/"true"/"yes"/"on"）→ 强制批量路径
        - 环境变量未设置 → 跟随类属性 `BATCH_RECALL_PARSE`（默认 True = 批量）
        """
        flag = (os.environ.get("XHS_BATCH_RECALL_PARSE") or "").strip().lower()
        if flag:
            if flag in ("0", "false", "no", "off"):
                return False
            if flag in ("1", "true", "yes", "on"):
                return True
            # 不可识别的值 → 不改变默认行为（跟随类属性）
        return bool(self.BATCH_RECALL_PARSE)

    async def _parse_cards_batch(
        self, page: Page, keyword: str
    ) -> tuple[List[CandidateCard], int]:
        """阶段五 B-1：浏览器侧单次 evaluate 批量解析卡片。

        与 `_parse_cards_serial` **输出契约完全一致**：
        - href 为空 → 跳过（不产出候选）
        - `list_ord` = DOM 原始序号（跳过不重排）
        - 同查询内 URL 去重（`seen_in_batch`）
        - 返回顺序 = DOM 顺序
        - 作者/日期/标题/点赞的**后续解析复用旧路径的同一批函数**
          （`_normalize_date` / `_parse_number`），语义不变

        返回 (cards, dom_cards)。
        """
        cfg = {
            "cardSel": self.CARD_SELECTOR,
            "linkSel": self.CARD_LINK_SELECTOR,
            "authorSel": self.CARD_AUTHOR_SELECTOR,
            "dateSel": self.CARD_DATE_SELECTOR,
            "titleSels": list(self.CARD_TITLE_SELECTORS),
            "likeSels": list(self.CARD_LIKE_SELECTORS),
            "videoSels": list(self.VIDEO_CARD_SELECTORS),
            "videoTagArea": ".bottom-tag-area",
            "videoKeywords": list(VIDEO_TYPE_KEYWORDS),
        }
        raw_rows = await self._evaluate_with_timeout(
            page, self._BATCH_PARSE_JS, cfg, what=f"parse_cards_batch[{keyword}]"
        )
        dom_cards = len(raw_rows or [])

        out: List[CandidateCard] = []
        seen_in_batch: Set[str] = set()
        # 与旧路径一致：DOM 原始序号，跳过不重排
        for dom_i, row in enumerate(raw_rows or [], start=1):
            try:
                href = row.get("href")
                if not href:
                    # href 为空 → 跳过（与旧路径 `continue` 一致）
                    continue

                url = href if str(href).startswith("http") else f"{XHS_BASE}{href}"
                # 同查询 DOM 去重；跨查询重复交给 CandidatePool 合并来源位置
                if url in seen_in_batch:
                    continue
                seen_in_batch.add(url)

                # ── 以下字段解析复用旧路径的同一批函数（语义不变）──
                author_raw = row.get("author")
                author = author_raw.split("\n")[0].strip() if author_raw else None
                date_text = row.get("date")
                card_date = self._normalize_date(date_text)
                title = row.get("title")
                like_raw = row.get("like")
                list_likes = self._parse_number(like_raw) if like_raw else None
                # 解析到 0 且原文不像数字时视为缺失，避免误用
                if list_likes == 0 and like_raw and not any(ch.isdigit() for ch in like_raw):
                    list_likes = None
                # 视频判定：两阶段（Python 侧，与旧路径同语义）
                is_video = self._is_video_from_signals(
                    list(row.get("video_hits") or []), row.get("tag_area_text")
                )

                out.append(
                    CandidateCard(
                        url=url,
                        keyword=keyword,
                        author=author,
                        card_date=card_date,
                        title=title,
                        list_likes=list_likes,
                        is_video=is_video,
                        list_ord=dom_i,
                        source_positions=[
                            {"query": keyword, "list_ord": dom_i}
                        ],
                    )
                )
            except Exception:
                continue

        return out, dom_cards

    async def _parse_cards_serial(
        self, page: Page, keyword: str
    ) -> tuple[List[CandidateCard], int]:
        """阶段五 B-1：旧解析实现（原 `_recall_cards` 内联逻辑，**未删改**）。

        保留原样，作为批量路径的回退基准。
        返回 (cards, dom_cards)。
        """
        out: List[CandidateCard] = []
        seen_in_batch: Set[str] = set()

        cards = await page.locator(self.CARD_SELECTOR).all()
        if not cards:
            _console_print("  -> 主选择器未命中卡片（页面改版 / 未登录 / 被风控）")
        _console_print(f"  -> DOM 卡片数: {len(cards)}")
        for dom_i, card in enumerate(cards, start=1):
            try:
                is_video = await self._is_video_card(card)
                href = await card.locator(self.CARD_LINK_SELECTOR).first.get_attribute("href")
                if not href:
                    continue

                url = href if href.startswith("http") else f"{XHS_BASE}{href}"
                # 同查询 DOM 去重；跨查询重复交给 CandidatePool 合并来源位置
                if url in seen_in_batch:
                    continue
                seen_in_batch.add(url)

                author_raw = await self._safe_text(card, self.CARD_AUTHOR_SELECTOR)
                author = author_raw.split("\n")[0].strip() if author_raw else None
                date_text = await self._safe_text(card, self.CARD_DATE_SELECTOR)
                card_date = self._normalize_date(date_text)
                title = await self._safe_text_candidates(card, self.CARD_TITLE_SELECTORS)
                like_raw = await self._safe_text_candidates(card, self.CARD_LIKE_SELECTORS)
                list_likes = self._parse_number(like_raw) if like_raw else None
                # 解析到 0 且原文不像数字时视为缺失，避免误用
                if list_likes == 0 and like_raw and not any(ch.isdigit() for ch in like_raw):
                    list_likes = None

                out.append(
                    CandidateCard(
                        url=url,
                        keyword=keyword,
                        author=author,
                        card_date=card_date,
                        title=title,
                        list_likes=list_likes,
                        is_video=is_video,
                        list_ord=dom_i,
                        source_positions=[
                            {"query": keyword, "list_ord": dom_i}
                        ],
                    )
                )
            except Exception:
                continue

        return out, len(cards)

    async def _is_video_card(self, card) -> bool:
        for selector in self.VIDEO_CARD_SELECTORS:
            try:
                if await card.locator(selector).count() > 0:
                    return True
            except Exception:
                continue
        try:
            tag_area = card.locator(".bottom-tag-area")
            if await tag_area.count() > 0:
                text = await tag_area.first.inner_text()
                if any(kw in text for kw in VIDEO_TYPE_KEYWORDS):
                    return True
        except Exception:
            pass
        return False

    # ------------------------------------------------------------------
    # Phase 2: fetch detail page (single source of truth)
    # ------------------------------------------------------------------

    async def _fetch_note_detail(self, page: Page, card: dict) -> Optional[NoteItem]:
        url = card["url"]
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(random.uniform(0.25, 0.5))
            await self._dismiss_popups(page)

            # Title: strip " - 小红书" suffix; take first line; cap at 100 chars
            raw_title = await page.title()
            title = re.sub(r"\s*[-–—]\s*小红书.*$", "", raw_title).strip()
            title = title.split("\n")[0].strip()[:100]

            content = await self._safe_text_candidates(page, self.DETAIL_CONTENT_SELECTORS) or ""
            if not content.strip():
                # og:description 兜底
                content = await self._meta_content(page, "meta[name='description']") or ""
                if not content:
                    content = await self._meta_content(page, "meta[property='og:description']") or ""
            date_raw      = await self._safe_text_candidates(page, self.DETAIL_DATE_SELECTORS)

            # ── 互动计数（阶段五 A4）──
            # 历史实现用 Open Graph meta（`og:xhs:note_like` 等）取计数，
            # 但实测小红书详情页**已不再输出**这三个 meta 标签 → 三项恒为 0，
            # 导致：① v7 排序第一键（互动档）全部退化到 medium；
            # ② 显式 min_* 门槛下 0 < 阈值 → 一篇都选不出来；
            # ③ metrics_known 停在 None，把「未知」当成了「真实 0」。
            # 现统一改用 note_metrics_extractor（DOM 优先 + state 兜底 + ID 校验），
            # 与 `_crawl_hybrid` 共用同一实现，三入口口径一致。
            try:
                from app.services.note_bundle_store import (
                    extract_note_id,
                    upsert_from_fetch,
                )
                from app.services.research.note_metrics_extractor import (
                    extract_metrics,
                )

                metrics = await extract_metrics(
                    page, expected_note_id=extract_note_id(url, fallback="")
                )
            except Exception:
                metrics = {
                    "complete": False, "likes": None, "collects": None,
                    "comments": None, "raw": {}, "source": "error",
                }
            metrics_complete = bool(metrics.get("complete"))
            likes_n = int(metrics.get("likes") or 0)
            collects_n = int(metrics.get("collects") or 0)
            comments_n = int(metrics.get("comments") or 0)

            tags: List[str] = []
            for selector in self.DETAIL_TAG_SELECTORS:
                try:
                    loc = page.locator(selector)
                    if await loc.count() > 0:
                        tags = [t.strip() for t in await loc.all_inner_texts() if t.strip()]
                        break
                except Exception:
                    continue

            publish_time = self._normalize_date(date_raw) or card.get("card_date")
            # 阶段五 A3：区分「真实正文」与「标题兜底」。
            #   · NoteItem.content 保持原语义（无正文时用标题，避免整批被滤掉）
            #   · Bundle 的 raw_content **只存真实正文** —— v7 的相关性判断读的是
            #     bundle.raw_content，若把标题当正文写进去，LLM 会在「无正文」的
            #     笔记上按标题判断方向贴合度（语义不实）。
            #   · 正文为空时 Bundle.raw_content = "" → v7 的 _is_blank 短路为
            #     status="incomplete"（不伪装成 low），符合 v7 既定语义。
            real_body = content.strip()
            body = real_body or title  # 无正文时用标题，避免整批被滤掉
            try:
                from app.services.note_bundle_store import upsert_from_fetch

                await self._offload_io(
                    upsert_from_fetch,
                    url=url,
                    title=title,
                    raw_content=real_body,
                    likes=likes_n,
                    collects=collects_n,
                    comments_count=comments_n,
                    author=card.get("author"),
                    keyword_used=card.get("keyword"),
                    comments=None,  # Playwright 详情页暂不拉评论文本
                    max_comments=50,
                    # 阶段五 A4：显式声明本次是否拿到可信计数
                    # （True=三项完整；False=未知，不得当真实 0）
                    metrics_known=metrics_complete,
                )
            except Exception as e:
                _console_print(f"  ! NoteBundle save fail: {e}")

            # 阶段五 A4：互动未知的笔记登记到 `_note_metrics_unknown`
            # （供 v7 排序时把 unknown 排在已知之后；设了 min_* 时不入选）
            if not metrics_complete:
                self._note_metrics_unknown.add(url)

            return NoteItem(
                title=title,
                content=body,
                author=card.get("author"),
                comments=comments_n,
                likes=likes_n,
                favorites=collects_n,
                tags=tags,
                publish_time=publish_time,
                url=url,
                content_type="图文",
                keyword_used=card["keyword"],
            )
        except Exception:
            return None

    def _is_within_one_year(self, publish_time: Optional[str]) -> bool:
        if not publish_time:
            return True
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
            try:
                dt = datetime.strptime(publish_time.strip(), fmt)
                return dt >= datetime.now() - timedelta(days=365)
            except ValueError:
                continue
        return True

    async def _add_note(self, note: NoteItem) -> None:
        async with self._collect_lock:
            if len(self.collected) >= self.request.target_count:
                return
        url = (note.url or "").strip()
        if url and url in self.seen_urls:
            return
        if url:
            self.seen_urls.add(url)
        self.collected.append(note)
        preview = (note.title or note.content)[:30]
        _console_print(f"  [已收集 {len(self.collected)} / {self.request.target_count}] {preview}")

    # ------------------------------------------------------------------
    # Page utilities
    # ------------------------------------------------------------------

    async def _scroll_page(self, page: Page, rounds: int = 1) -> None:
        for _ in range(rounds):
            await self._evaluate_with_timeout(
                page, "window.scrollBy(0, 1400)", None, what="scrollBy"
            )
            await asyncio.sleep(random.uniform(0.3, 0.5))

    async def _evaluate_with_timeout(
        self, page: Page, script: str, arg: Any, *, what: str
    ) -> Any:
        """给 ``page.evaluate`` 加硬超时。

        ⚠️ Playwright 的 evaluate **没有内置超时**：页面 JS 卡住时协程永久挂起，
        整个采集进程冻结（2026-12-13 真实 run 发生过）。这里用
        ``asyncio.wait_for`` 兜底，超时抛 ``TimeoutError`` 并带明确上下文。

        ⚠️ **不吞异常、不改变返回值语义**：成功时原样返回 evaluate 结果；
        超时则由调用方既有的失败处理接管（召回循环会记 `supplement_error`
        并 break，不影响其它关键词）。
        """
        limit = float(self.EVALUATE_TIMEOUT_SEC)
        try:
            return await asyncio.wait_for(
                page.evaluate(script, arg), timeout=limit
            )
        except asyncio.TimeoutError as e:
            msg = f"page.evaluate timeout after {limit}s: {what}"
            _console_print(f"  [FAIL] {msg}")
            raise TimeoutError(msg) from e

    async def _wait_for_search_cards(
        self, page: Page, timeout_ms: int = 10000
    ) -> bool:
        """等到搜索结果卡片出现。超时返回 False，不把空骨架当登录失效。"""
        try:
            await page.wait_for_selector(
                self.CARD_SELECTOR, timeout=timeout_ms, state="attached"
            )
            return True
        except Exception:
            return False

    async def _ensure_logged_in(self, page: Page, context: BrowserContext) -> None:
        await page.goto(XHS_BASE, wait_until="domcontentloaded", timeout=25000)
        await asyncio.sleep(0.6)
        await self._dismiss_popups(page)

        if not await self._looks_like_login_wall(page):
            if await self._looks_like_empty_page(page):
                # 空页面 ≠ 登录失效。这里**不抛异常**（抛了会中断整轮采集，
                # 让已召回的候选全部作废），但必须如实记录，
                # 让后续「正文采集拿不到正文」有一个可解释的原因。
                _console_print(
                    "[XHSCrawler] 主页返回空页面（未检出登录/验证特征）："
                    "判定为内容未渲染，不中断采集；正文阶段可能取不到正文"
                )
            else:
                _console_print("[XHSCrawler] 登录态有效 OK")
            return

        raise RuntimeError(
            "登录态已失效或需要验证。采集为后台无头模式，请先运行 "
            "python save_xhs_login.py 重新登录后再试。"
        )

    async def _looks_like_empty_page(self, page: Page) -> bool:
        """粗判是否停在「空页面」（小红书返回骨架页 / 内容未渲染）。

        与 :meth:`_looks_like_login_wall` 严格区分：

        - 登录墙：有**明确**的登录/验证证据（URL / 二维码 / 登录容器）
        - 空页面：**没有**任何登录证据，只是没有笔记卡片

        2026-12-01 事故：DeepFetch 阶段二次校验登录时，小红书恰好返回
        空骨架页，被旧判据误判成「登录失效」，导致整轮采集中断
        （已召回的候选全部作废）。
        """
        if await self._looks_like_login_wall(page):
            return False
        try:
            cards = await page.locator(self.CARD_SELECTOR).count()
            feed = await page.locator("a[href*='/explore/']").count()
            feed2 = await page.locator("a[href*='/search_result/']").count()
            return cards == 0 and feed < 3 and feed2 < 3
        except Exception:
            return False

    async def _looks_like_login_wall(self, page: Page) -> bool:
        """粗判是否停在登录/验证页（避免搜索阶段假死）。

        判定原则（2026-12-01 修正）：
        **「页面为空」不等于「登录失效」。**

        原判据是「有可见的『登录』文字 且 没有笔记卡片 ⇒ 判登录墙」。
        实测中「小红书返回空骨架页」时页面同样没有卡片、也可能带顶栏
        「登录」文字，于是**空页被误判成登录失效**，整轮采集直接中断
        （召回到的候选全部作废），且错误信息把排查方向引向「重新登录」。

        现在只接受**明确的登录/验证证据**：
          · URL 跳到 login / passport 域；
          · 可见的二维码容器 / 登录弹窗容器 / 登录按钮。
        「没有卡片」只是**页面可能为空**的表现，不作为登录证据。

        页面为空时不再抛「登录态已失效」，让采集流程继续往下走，
        由正文采集阶段如实记录「拿不到正文」，最终落到
        ``incomplete_data`` / ``insufficient_candidates`` 等真实状态码。
        """
        try:
            url = (page.url or "").lower()
            if "login" in url or "passport" in url:
                return True
            # 明确的登录/验证容器（这些是登录墙的直接证据）
            for sel in (
                ".login-container",
                ".qrcode-img",
                "[class*='login-btn']",
                "[class*='login-modal']",
                # 安全限制 / 人机验证页（实测未登录或被风控时跳
                # /website-login/error，页面含 [class*='verify']）
                "[class*='verify']",
                "[class*='captcha']",
            ):
                try:
                    loc = page.locator(sel).first
                    if await loc.count() > 0 and await loc.is_visible(timeout=500):
                        return True
                except Exception:
                    continue
            # 纯文字证据（「登录」/「手机号登录」）单独判：
            # 必须**既没有卡片、也没有任何笔记链接**，且该文字出现在
            # 明显的登录容器内才算数；不再用「没卡片」反推。
            for sel in ("text=手机号登录",):
                try:
                    loc = page.locator(sel).first
                    if await loc.count() > 0 and await loc.is_visible(timeout=500):
                        cards = await page.locator(self.CARD_SELECTOR).count()
                        feed = await page.locator("a[href*='/explore/']").count()
                        if cards == 0 and feed < 3:
                            return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    async def _dismiss_popups(self, page: Page) -> None:
        for selector in self.POPUP_CLOSE_SELECTORS:
            try:
                btn = page.locator(selector).first
                if await btn.count() == 0:
                    continue
                if not await btn.is_visible(timeout=500):
                    continue
                await btn.click(timeout=2000)
                await asyncio.sleep(0.3)
                return
            except Exception:
                continue

    # ------------------------------------------------------------------
    # Text extraction
    # ------------------------------------------------------------------

    async def _meta_content(self, page: Page, selector: str) -> Optional[str]:
        try:
            loc = page.locator(selector)
            if await loc.count() > 0:
                return await loc.first.get_attribute("content")
        except Exception:
            pass
        return None

    async def _safe_text(self, element, selector: str) -> Optional[str]:
        try:
            loc = element.locator(selector).first
            if await loc.count() > 0:
                text = await loc.inner_text()
                return text.strip() if text and text.strip() else None
        except Exception:
            pass
        return None

    async def _safe_text_candidates(self, element, selectors: List[str]) -> Optional[str]:
        for sel in selectors:
            text = await self._safe_text(element, sel)
            if text:
                return text
        return None

    # ------------------------------------------------------------------
    # Parsers
    # ------------------------------------------------------------------

    def _normalize_date(self, text: Optional[str]) -> Optional[str]:
        if not text:
            return None
        text = text.strip()
        m = re.search(r"(\d{4}[-/]\d{1,2}[-/]\d{1,2})", text)
        if m:
            return m.group(1).replace("/", "-")
        m = re.search(r"(\d+)天前", text)
        if m:
            return (datetime.now() - timedelta(days=int(m.group(1)))).strftime("%Y-%m-%d")
        if "小时前" in text or "分钟前" in text or "刚刚" in text:
            return datetime.now().strftime("%Y-%m-%d")
        m = re.search(r"(\d{1,2})-(\d{1,2})", text)
        if m:
            return f"{datetime.now().year}-{m.group(1).zfill(2)}-{m.group(2).zfill(2)}"
        return None

    def _parse_number(self, text: Optional[str]) -> int:
        if not text:
            return 0
        text = text.strip().replace(",", "")
        low = text.lower()
        if "w" in low or "万" in low:
            m = re.search(r"(\d+(?:\.\d+)?)", low)
            if m:
                return int(float(m.group(1)) * 10000)
        if "k" in low:
            m = re.search(r"(\d+(?:\.\d+)?)", low)
            if m:
                return int(float(m.group(1)) * 1000)
        m = re.search(r"(\d+)", text)
        return int(m.group(1)) if m else 0

    # ------------------------------------------------------------------
    # Cookie loader
    # ------------------------------------------------------------------

    async def _load_cookies(self, context: BrowserContext) -> None:
        path = Path(playwright_paths().cookies_file)
        if not path.exists():
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict) and "cookies" in raw:
                raw = raw["cookies"]

            SAME_SITE_MAP = {"strict": "Strict", "lax": "Lax", "no_restriction": "None"}
            cookies = []
            for c in raw:
                cookie: dict = {
                    "name": c["name"],
                    "value": c["value"],
                    "domain": c["domain"],
                    "path": c.get("path", "/"),
                    "httpOnly": c.get("httpOnly", False),
                    "secure": c.get("secure", False),
                }
                if "expirationDate" in c:
                    cookie["expires"] = int(c["expirationDate"])
                elif "expires" in c:
                    cookie["expires"] = int(c["expires"])
                ss = str(c.get("sameSite", "")).lower()
                cookie["sameSite"] = SAME_SITE_MAP.get(ss, "None")
                cookies.append(cookie)

            await context.add_cookies(cookies)
            _console_print(f"[XHSCrawler] 已加载 {len(cookies)} 个 Cookie")
        except Exception as e:
            _console_print(f"[XHSCrawler] Cookie 加载失败: {e}")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def crawl_local_site_notes(
    request: SearchCrawlRequest,
    *,
    crawl_fn=None,
) -> SearchCrawlResponse:
    """
    生产检索入口。默认走 XHSCrawler（内含意图门禁）。

    crawl_fn: 可选异步 (SearchCrawlRequest) -> SearchCrawlResponse，供测试注入 Mock。
    注入时仍先执行与生产相同的意图解析与门禁，再调用 crawl_fn（请求已带
    skip_intent_gate=True 与生效 keywords，避免 Mock 路径漏检门禁）。
    """
    if crawl_fn is not None:
        from app.services.intent_analyzer import (
            apply_brief_keywords_to_request,
            assert_brief_allows_retrieval,
            persist_brief_trace,
            resolve_research_brief_for_crawl,
        )

        if request.skip_intent_gate:
            gated_req = request
            brief = request.research_brief
        else:
            brief, composed = resolve_research_brief_for_crawl(request)
            assert_brief_allows_retrieval(brief)
            gated = apply_brief_keywords_to_request(request, brief)
            data = gated.model_dump()
            data["skip_intent_gate"] = True
            data["research_brief"] = brief
            gated_req = SearchCrawlRequest.model_validate(data)
            persist_brief_trace(
                composed_query=composed,
                brief=brief,
                source="crawl_local_site_notes(mockable)",
                effective_keywords=list(gated_req.keywords),
            )
        resp = await crawl_fn(gated_req)
        if brief is not None and resp.research_brief is None:
            resp = resp.model_copy(
                update={
                    "research_brief": brief,
                    "effective_search_keywords": list(gated_req.keywords or []),
                }
            )
        return resp

    crawler = XHSCrawler(request)
    return await crawler.crawl()