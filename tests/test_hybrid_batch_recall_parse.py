# -*- coding: utf-8 -*-
"""阶段五 B-1：批量 DOM 解析分支的单元测试。

覆盖验收点：
1. 新旧路径都能独立运行
2. 新路径返回结构符合现有契约（CandidateCard 字段、顺序、dom_cards）
3. href 为空的跳过行为
4. list_ord 保持 DOM 原始序号（跳过不重排）
5. 视频卡判断边界（两阶段语义）
6. 旧路径默认行为不变（默认关闭批量分支）

用 **假 page**（不联网），让两条路径跑在**同一份 DOM 状态**上，
逐字段比对 —— 这是「不改变召回结果」的直接证据。
"""
from __future__ import annotations

import asyncio
import inspect
import os
from typing import Any, Dict, List, Optional

import pytest

from app.models.schemas import SearchCrawlRequest
from app.services.local_site_crawler_service import XHSCrawler
from app.services.research.models import CandidateCard


# ──────────────────────────────────────────────────────────────────────────
# 假页面：用固定的卡片数据模拟 DOM
# ──────────────────────────────────────────────────────────────────────────

# 每张卡片：href（None 表示链接缺失）、author/date/title/like 文本、
# video_mode（None=非视频；"badge"=阶段一命中；"tagarea"=阶段二命中）
CARDS: List[Dict[str, Any]] = [
    {
        "href": "/search_result/aaa?xsec_token=A&xsec_source=",
        "author": "作者甲",
        "date": "2025-10-17",
        "title": "标题一",
        "like": "197",
        "video_mode": None,
    },
    {
        "href": None,  # ← href 为空：必须跳过
        "author": "作者乙",
        "date": "01-24",
        "title": "标题二",
        "like": "27",
        "video_mode": None,
    },
    {
        "href": "/search_result/bbb?xsec_token=B&xsec_source=",
        "author": "作者丙\n第二行",
        "date": "09-13",
        "title": "标题三",
        "like": "1.2万",
        "video_mode": "badge",  # 阶段一命中
    },
    {
        "href": "/search_result/ccc?xsec_token=C&xsec_source=",
        "author": "作者丁",
        "date": "3天前",
        "title": "标题四",
        "like": "233",
        "video_mode": "tagarea",  # 阶段二命中（.bottom-tag-area 含关键词）
    },
    {
        "href": "/search_result/aaa?xsec_token=A&xsec_source=",  # ← 同查询内重复 URL
        "author": "作者甲",
        "date": "2025-10-17",
        "title": "标题一",
        "like": "197",
        "video_mode": None,
    },
    {
        "href": "/search_result/ddd?xsec_token=D&xsec_source=",
        "author": "作者戊",
        "date": "2025-03-23",
        "title": "标题五",
        "like": "0",
        "video_mode": None,
    },
]

# 选择器 → 卡片字段 的映射（模拟 CSS 选择器优先级）
_TEXT_SEL_TO_FIELD = {
    ".author": "author",
    ".time": "date",
    ".footer .title": "title",
    ".title span": "title",
    ".title": "title",
    "[class*='title'] span": "title",
    ".like-wrapper .count": "like",
    ".count": "like",
    "[class*='like'] .count": "like",
}

# 与生产同序：TITLE 候选 / LIKE 候选
_TITLE_SELS = [".footer .title", ".title span", ".title", "[class*='title'] span"]
_LIKE_SELS = [".like-wrapper .count", ".count", "[class*='like'] .count"]


class FakeLocator:
    """最小可用的 Playwright locator 替身。

    关键：locator 必须**绑定 selector** —— 生产的 `_safe_text` 是
    `element.locator(sel).first` → `count()` → `inner_text()`，
    因此 count/inner_text 必须针对**该 selector 对应的字段**返回。
    """

    def __init__(self, card: Dict[str, Any], selector: str):
        self.card = card
        self.selector = selector

    @property
    def first(self):
        return self

    def locator(self, selector: str) -> "FakeLocator":
        return FakeLocator(self.card, selector)

    def _field(self) -> Optional[str]:
        return _TEXT_SEL_TO_FIELD.get(self.selector)

    async def count(self) -> int:
        # 视频阶段一：VIDEO_CARD_SELECTORS
        if self.selector in XHSCrawler.VIDEO_CARD_SELECTORS:
            return 1 if self.card["video_mode"] == "badge" else 0
        # 视频阶段二：.bottom-tag-area
        if self.selector == ".bottom-tag-area":
            return 1 if self.card["video_mode"] == "tagarea" else 0
        # 通用文本选择器：只有该字段非空才命中
        field = self._field()
        if field is None:
            return 0
        return 1 if self.card.get(field) else 0

    async def inner_text(self) -> str:
        if self.selector == ".bottom-tag-area":
            return "视频 直播"
        field = self._field()
        if field is None:
            return ""
        return self.card.get(field) or ""

    async def get_attribute(self, name: str) -> Optional[str]:
        if name == "href":
            return self.card.get("href")
        return None


class FakePage:
    """假 page：只实现批量路径与旧路径用到的 API。"""

    def __init__(self, cards: List[Dict[str, Any]]):
        self._cards = cards
        self.evaluate_calls = 0
        #: True ⇒ evaluate 永不返回（模拟页面 JS 卡死）
        self.hang = False

    async def goto(self, *a, **kw):
        return None

    @property
    def url(self):
        return "https://www.xiaohongshu.com/search_result"

    def locator(self, selector: str):
        cards = self._cards

        class _All:
            async def all(_self):
                if selector == XHSCrawler.CARD_SELECTOR:
                    return [FakeLocator(c, selector) for c in cards]
                return []

        return _All()

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        """模拟浏览器侧批量提取：**只回传原始信号**，视频判定留给 Python。

        与生产 JS 一致：video_hits 是与 VIDEO_CARD_SELECTORS 同序的布尔数组，
        tag_area_text 是 .bottom-tag-area 的文本。
        """
        self.evaluate_calls += 1
        if self.hang:
            # 模拟页面 JS 卡死：evaluate 永不返回（真实事故的现象）。
            await asyncio.Event().wait()
        video_sels = list(XHSCrawler.VIDEO_CARD_SELECTORS)
        out = []
        for card in self._cards:
            # 阶段一信号：哪些 VIDEO_CARD_SELECTORS 命中
            if card["video_mode"] == "badge":
                video_hits = [s == ".video-badge" for s in video_sels]
            else:
                video_hits = [False] * len(video_sels)
            # 阶段二信号：.bottom-tag-area 文本
            tag_area_text = "视频 直播" if card["video_mode"] == "tagarea" else None
            out.append(
                {
                    "href": card.get("href"),
                    "author": card.get("author"),
                    "date": card.get("date"),
                    "title": card.get("title"),
                    "like": card.get("like"),
                    "video_hits": video_hits,
                    "tag_area_text": tag_area_text,
                }
            )
        return out


# ──────────────────────────────────────────────────────────────────────────
# 工具
# ──────────────────────────────────────────────────────────────────────────

def _crawler() -> XHSCrawler:
    req = SearchCrawlRequest(
        keywords=["Q1"],
        target_count=20,
        budget_tier="standard",
        skip_intent_gate=True,
    )
    return XHSCrawler(req)


def _payload(cards: List[CandidateCard]) -> List[Dict[str, Any]]:
    return [
        {
            "url": c.url,
            "author": c.author,
            "card_date": c.card_date,
            "title": c.title,
            "list_likes": c.list_likes,
            "is_video": c.is_video,
            "list_ord": c.list_ord,
            "source_positions": c.source_positions,
        }
        for c in cards
    ]


# ──────────────────────────────────────────────────────────────────────────
# 验收 1：新旧路径都能独立运行
# ──────────────────────────────────────────────────────────────────────────

def test_batch_path_runs_independently():
    """验收 1：批量路径可独立运行。"""
    c = _crawler()
    out, dom = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))
    assert dom == len(CARDS)
    assert len(out) > 0


def test_serial_path_runs_independently():
    """验收 1：旧路径可独立运行。"""
    c = _crawler()
    out, dom = asyncio.run(c._parse_cards_serial(FakePage(CARDS), "Q1"))
    assert dom == len(CARDS)
    assert len(out) > 0


def test_both_paths_produce_identical_output():
    """验收 1 + 2：两条路径在**同一 DOM** 上产出完全一致的候选。

    这是「不改变召回结果」的最直接证据。
    """
    c = _crawler()
    serial_out, serial_dom = asyncio.run(c._parse_cards_serial(FakePage(CARDS), "Q1"))
    batch_out, batch_dom = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))

    assert serial_dom == batch_dom == len(CARDS)
    assert _payload(serial_out) == _payload(batch_out)


# ──────────────────────────────────────────────────────────────────────────
# 验收 2：新路径返回结构符合现有契约
# ──────────────────────────────────────────────────────────────────────────

def test_batch_path_returns_candidate_card_contract():
    """验收 2：产出为 CandidateCard，字段齐全。"""
    c = _crawler()
    out, _ = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))
    for card in out:
        assert isinstance(card, CandidateCard)
        assert card.url.startswith("http")
        assert card.keyword == "Q1"
        assert card.list_ord is not None
        assert card.source_positions == [
            {"query": "Q1", "list_ord": card.list_ord}
        ]


def test_batch_path_relative_url_becomes_absolute():
    """验收 2：相对 href 补全为绝对 URL（与旧路径一致）。"""
    c = _crawler()
    out, _ = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))
    assert all(x.url.startswith("https://www.xiaohongshu.com/") for x in out)


def test_batch_path_preserves_return_order():
    """验收 2：返回顺序 = DOM 顺序。"""
    c = _crawler()
    out, _ = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))
    assert [x.list_ord for x in out] == sorted(x.list_ord for x in out)


def test_batch_path_uses_single_evaluate_call():
    """验收 2：批量路径只做 1 次浏览器往返。"""
    c = _crawler()
    page = FakePage(CARDS)
    asyncio.run(c._parse_cards_batch(page, "Q1"))
    assert page.evaluate_calls == 1


def test_batch_evaluate_hangs_raises_timeout_instead_of_freezing(monkeypatch):
    """⭐ 回归：页面 JS 卡死时 evaluate 必须超时退出，不能永久挂起。

    真实事故（2026-12-13）：`page.evaluate` 无内置超时 ⇒ 进程与浏览器双双冻结。
    """
    monkeypatch.setattr(XHSCrawler, "EVALUATE_TIMEOUT_SEC", 0.05, raising=False)
    c = _crawler()
    page = FakePage(CARDS)
    page.hang = True

    async def _run():
        return await asyncio.wait_for(
            c._parse_cards_batch(page, "Q1"), timeout=5.0
        )

    with pytest.raises(TimeoutError) as exc:
        asyncio.run(_run())
    assert "page.evaluate timeout" in str(exc.value)
    assert "parse_cards_batch" in str(exc.value)


def test_scroll_hang_raises_timeout(monkeypatch):
    """⭐ 滚动同样走超时保护（`window.scrollBy` 也可能卡住）。"""
    monkeypatch.setattr(XHSCrawler, "EVALUATE_TIMEOUT_SEC", 0.05, raising=False)
    c = _crawler()
    page = FakePage(CARDS)
    page.hang = True

    async def _run():
        return await asyncio.wait_for(
            c._scroll_page(page, rounds=1), timeout=5.0
        )

    with pytest.raises(TimeoutError) as exc:
        asyncio.run(_run())
    assert "scrollBy" in str(exc.value)


def test_batch_evaluate_normal_path_returns_cards():
    """超时包装不得改变正常路径的返回值。"""
    c = _crawler()
    page = FakePage(CARDS)
    out, dom = asyncio.run(c._parse_cards_batch(page, "Q1"))
    assert out and dom == len(CARDS)


# ──────────────────────────────────────────────────────────────────────────
# 验收 3：href 为空的跳过行为
# ──────────────────────────────────────────────────────────────────────────

def test_batch_path_skips_empty_href():
    """验收 3：href 为空的卡片被跳过，不产出候选。"""
    c = _crawler()
    out, dom = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))
    assert any(not card["href"] for card in CARDS)  # fixture 确实有空 href
    assert len(out) < dom
    assert all(x.url for x in out)


def test_batch_path_empty_href_matches_serial():
    """验收 3：空 href 跳过行为与旧路径一致。"""
    c = _crawler()
    serial_out, _ = asyncio.run(c._parse_cards_serial(FakePage(CARDS), "Q1"))
    batch_out, _ = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))
    assert len(serial_out) == len(batch_out)
    assert [x.url for x in serial_out] == [x.url for x in batch_out]


def test_batch_path_all_empty_href_yields_nothing():
    """验收 3：全部 href 为空 → 无候选（且不抛异常）。"""
    only_empty = [{**card, "href": None} for card in CARDS]
    c = _crawler()
    out, dom = asyncio.run(c._parse_cards_batch(FakePage(only_empty), "Q1"))
    assert dom == len(only_empty)
    assert out == []


# ──────────────────────────────────────────────────────────────────────────
# 验收 4：list_ord 保持 DOM 原始序号
# ──────────────────────────────────────────────────────────────────────────

def test_batch_path_list_ord_is_dom_original_index():
    """验收 4：list_ord = DOM 原始序号（1-based），跳过不重排。"""
    c = _crawler()
    out, _ = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))
    # CARDS[0] → list_ord 1；CARDS[1] 空 href 被跳过；
    # CARDS[2] → list_ord 3（**不是** 2）
    assert out[0].list_ord == 1
    assert out[1].list_ord == 3
    assert out[2].list_ord == 4


def test_batch_path_list_ord_not_reindexed_after_skip():
    """验收 4：跳过空 href 后序号不连续压缩。"""
    c = _crawler()
    out, _ = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))
    ords = [x.list_ord for x in out]
    assert 2 not in ords  # 空 href 的第 2 张没有被当成"第 2 个有效卡片"
    assert ords == sorted(ords)


def test_batch_path_source_positions_match_list_ord():
    """验收 4：source_positions 的 list_ord 与 list_ord 一致。"""
    c = _crawler()
    out, _ = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))
    for card in out:
        assert card.source_positions[0]["list_ord"] == card.list_ord


def test_batch_path_list_ord_matches_serial():
    """验收 4：list_ord 与旧路径逐条一致。"""
    c = _crawler()
    serial_out, _ = asyncio.run(c._parse_cards_serial(FakePage(CARDS), "Q1"))
    batch_out, _ = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))
    assert [x.list_ord for x in serial_out] == [x.list_ord for x in batch_out]


# ──────────────────────────────────────────────────────────────────────────
# 验收 5：视频卡判断边界
# ──────────────────────────────────────────────────────────────────────────

def test_batch_path_video_phase1_selector_hit():
    """验收 5：阶段一（VIDEO_CARD_SELECTORS 命中）→ is_video=True。"""
    c = _crawler()
    out, _ = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))
    by_ord = {x.list_ord: x for x in out}
    assert by_ord[3].is_video is True   # badge
    assert by_ord[1].is_video is False  # 普通卡


def test_batch_path_video_phase2_tag_area_hit():
    """验收 5：阶段二（.bottom-tag-area 含关键词）→ is_video=True。"""
    c = _crawler()
    out, _ = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))
    by_ord = {x.list_ord: x for x in out}
    assert by_ord[4].is_video is True  # tagarea


def test_batch_path_video_matches_serial():
    """验收 5：视频判定与旧路径逐条一致。"""
    c = _crawler()
    serial_out, _ = asyncio.run(c._parse_cards_serial(FakePage(CARDS), "Q1"))
    batch_out, _ = asyncio.run(c._parse_cards_batch(FakePage(CARDS), "Q1"))
    assert [x.is_video for x in serial_out] == [x.is_video for x in batch_out]


def test_batch_path_video_keywords_constant_unchanged():
    """验收 5：VIDEO_TYPE_KEYWORDS 未被修改。"""
    from app.services.local_site_crawler_service import VIDEO_TYPE_KEYWORDS

    assert VIDEO_TYPE_KEYWORDS == ["视频", "直播", "合集"]


def test_batch_path_video_selectors_constant_unchanged():
    """验收 5：VIDEO_CARD_SELECTORS 未被修改。"""
    assert XHSCrawler.VIDEO_CARD_SELECTORS == [
        ".video-badge", ".play-icon", ".duration", "[class*='video-mark']",
    ]


# ──────────────────────────────────────────────────────────────────────────
# 验收 5（补）：视频两阶段判定的**直接**单测
# 说明：视频语义放在 Python 侧（`_is_video_from_signals`），
#       浏览器只回传原始信号 —— 因此该语义可被直接覆盖，
#       不依赖「假 page 复刻 JS」的间接方式。
# ──────────────────────────────────────────────────────────────────────────

def test_is_video_from_signals_phase1_any_hit():
    """阶段一：任一 VIDEO_CARD_SELECTORS 命中 → True。"""
    sig = XHSCrawler._is_video_from_signals
    assert sig([False, True, False, False], None) is True
    assert sig([False, False, False, True], None) is True
    assert sig([True, False, False, False], None) is True


def test_is_video_from_signals_phase1_no_hit():
    """阶段一全未命中且无 tag-area 文本 → False。"""
    sig = XHSCrawler._is_video_from_signals
    assert sig([False, False, False, False], None) is False


def test_is_video_from_signals_phase2_keyword_hit():
    """阶段二：tag-area 文本含 VIDEO_TYPE_KEYWORDS → True。"""
    sig = XHSCrawler._is_video_from_signals
    assert sig([False] * 4, "视频") is True
    assert sig([False] * 4, "直播") is True
    assert sig([False] * 4, "合集") is True


def test_is_video_from_signals_phase2_no_keyword():
    """阶段二：tag-area 文本不含关键词 → False。"""
    sig = XHSCrawler._is_video_from_signals
    assert sig([False] * 4, "普通图文") is False
    assert sig([False] * 4, "") is False


def test_is_video_from_signals_empty_signals():
    """空信号 → False（不抛异常）。"""
    sig = XHSCrawler._is_video_from_signals
    assert sig([], None) is False
    assert sig([], "") is False


def test_is_video_from_signals_all_keywords_covered():
    """阶段二覆盖 VIDEO_TYPE_KEYWORDS 的每一个关键词。"""
    from app.services.local_site_crawler_service import VIDEO_TYPE_KEYWORDS

    sig = XHSCrawler._is_video_from_signals
    for kw in VIDEO_TYPE_KEYWORDS:
        assert sig([False] * 4, f"前缀{kw}后缀") is True


def test_batch_js_returns_raw_signals_not_is_video():
    """浏览器侧只回传**原始信号**，不在 JS 内做视频判定。

    这样视频语义才能被 Python 单测直接覆盖。
    """
    src = inspect.getsource(XHSCrawler)
    js = XHSCrawler._BATCH_PARSE_JS
    # JS 里不应出现 is_video 字段（判定在 Python 侧）
    assert "is_video" not in js
    # 应回传 video_hits 与 tag_area_text
    assert "video_hits" in js
    assert "tag_area_text" in js
    # Python 侧有独立的判定函数
    assert hasattr(XHSCrawler, "_is_video_from_signals")


# ──────────────────────────────────────────────────────────────────────────
# 验收 6（阶段五 B-3 更新）：默认走批量路径；可显式回退到旧串行路径
# ──────────────────────────────────────────────────────────────────────────

def test_batch_flag_default_on():
    """验收 6：类属性默认开启（生产默认 = 批量路径）。"""
    assert XHSCrawler.BATCH_RECALL_PARSE is True


def test_batch_enabled_by_default_on_fresh_crawler():
    """验收 6：新建 crawler 默认走批量路径。"""
    c = _crawler()
    assert c._batch_recall_enabled() is True


def test_batch_env_flag_can_force_enable():
    """验收 6：环境变量可强制启用。"""
    c = _crawler()
    old = os.environ.get("XHS_BATCH_RECALL_PARSE")
    os.environ["XHS_BATCH_RECALL_PARSE"] = "1"
    try:
        assert c._batch_recall_enabled() is True
    finally:
        if old is None:
            os.environ.pop("XHS_BATCH_RECALL_PARSE", None)
        else:
            os.environ["XHS_BATCH_RECALL_PARSE"] = old


def test_batch_env_flag_can_force_disable_fallback():
    """验收 6：环境变量可**显式回退**到旧串行路径（所有假值写法）。"""
    c = _crawler()
    old = os.environ.get("XHS_BATCH_RECALL_PARSE")
    try:
        for v in ("0", "false", "False", "no", "off", "OFF"):
            os.environ["XHS_BATCH_RECALL_PARSE"] = v
            assert c._batch_recall_enabled() is False, f"值 {v!r} 未触发回退"
    finally:
        if old is None:
            os.environ.pop("XHS_BATCH_RECALL_PARSE", None)
        else:
            os.environ["XHS_BATCH_RECALL_PARSE"] = old


def test_batch_env_flag_unset_follows_class_attribute():
    """验收 6：环境变量未设置 → 跟随类属性（默认批量）。"""
    c = _crawler()
    old = os.environ.get("XHS_BATCH_RECALL_PARSE")
    os.environ.pop("XHS_BATCH_RECALL_PARSE", None)
    try:
        assert c._batch_recall_enabled() is True
        # 类属性改为 False 时也应跟随
        c.BATCH_RECALL_PARSE = False
        assert c._batch_recall_enabled() is False
    finally:
        c.BATCH_RECALL_PARSE = XHSCrawler.BATCH_RECALL_PARSE
        if old is None:
            os.environ.pop("XHS_BATCH_RECALL_PARSE", None)
        else:
            os.environ["XHS_BATCH_RECALL_PARSE"] = old


def test_batch_env_flag_unrecognized_value_keeps_default():
    """验收 6：环境变量为不可识别值 → 不改变默认行为（跟随类属性）。"""
    c = _crawler()
    old = os.environ.get("XHS_BATCH_RECALL_PARSE")
    os.environ["XHS_BATCH_RECALL_PARSE"] = "maybe"
    try:
        assert c._batch_recall_enabled() is True
    finally:
        if old is None:
            os.environ.pop("XHS_BATCH_RECALL_PARSE", None)
        else:
            os.environ["XHS_BATCH_RECALL_PARSE"] = old


def test_recall_cards_routes_to_batch_by_default():
    """验收 6：`_recall_cards` 默认路由到批量路径。"""
    src = inspect.getsource(XHSCrawler._recall_cards)
    assert "_parse_cards_serial" in src
    assert "_parse_cards_batch" in src
    assert "if self._batch_recall_enabled():" in src


def test_recall_cards_parse_path_marker_reflects_switch():
    """验收 6：timing 的 parse_path 随开关切换。"""
    src = inspect.getsource(XHSCrawler._recall_cards)
    assert '"parse_path"' in src
    assert '"batch" if self._batch_recall_enabled() else "serial"' in src


def test_recall_cards_actual_dispatch_default_is_batch(monkeypatch):
    """验收 6（行为级）：默认调用 `_recall_cards` 实际走批量解析。

    用打桩记录被调用的解析实现，不联网。
    """
    c = _crawler()
    calls: List[str] = []

    async def _fake_batch(page, keyword):
        calls.append("batch")
        return [], 0

    async def _fake_serial(page, keyword):
        calls.append("serial")
        return [], 0

    monkeypatch.setattr(c, "_parse_cards_batch", _fake_batch)
    monkeypatch.setattr(c, "_parse_cards_serial", _fake_serial)

    # 屏蔽页面准备：goto / 等待 / 弹窗 / 登录墙 / 滚动
    async def _noop(*a, **kw):
        return None

    monkeypatch.setattr(c, "_dismiss_popups", _noop)
    monkeypatch.setattr(c, "_scroll_page", _noop)
    monkeypatch.setattr(c, "_looks_like_login_wall", _noop)

    class _P:
        url = "https://www.xiaohongshu.com/search_result"

        async def goto(self, *a, **kw):
            return None

    out, timing = asyncio.run(c._recall_cards(_P(), "Q1"))
    assert calls == ["batch"]
    assert timing["parse_path"] == "batch"
    assert out == []


def test_recall_cards_actual_dispatch_fallback_is_serial(monkeypatch):
    """验收 6（行为级）：显式关闭开关时实际走旧串行解析。"""
    c = _crawler()
    calls: List[str] = []

    async def _fake_batch(page, keyword):
        calls.append("batch")
        return [], 0

    async def _fake_serial(page, keyword):
        calls.append("serial")
        return [], 0

    monkeypatch.setattr(c, "_parse_cards_batch", _fake_batch)
    monkeypatch.setattr(c, "_parse_cards_serial", _fake_serial)

    async def _noop(*a, **kw):
        return None

    monkeypatch.setattr(c, "_dismiss_popups", _noop)
    monkeypatch.setattr(c, "_scroll_page", _noop)
    monkeypatch.setattr(c, "_looks_like_login_wall", _noop)

    class _P:
        url = "https://www.xiaohongshu.com/search_result"

        async def goto(self, *a, **kw):
            return None

    # 显式回退
    c.BATCH_RECALL_PARSE = False
    try:
        out, timing = asyncio.run(c._recall_cards(_P(), "Q1"))
    finally:
        c.BATCH_RECALL_PARSE = XHSCrawler.BATCH_RECALL_PARSE

    assert calls == ["serial"]
    assert timing["parse_path"] == "serial"
    assert out == []


def test_recall_cards_actual_dispatch_env_fallback_is_serial(monkeypatch):
    """验收 6（行为级）：环境变量回退时实际走旧串行解析。"""
    c = _crawler()
    calls: List[str] = []

    async def _fake_batch(page, keyword):
        calls.append("batch")
        return [], 0

    async def _fake_serial(page, keyword):
        calls.append("serial")
        return [], 0

    monkeypatch.setattr(c, "_parse_cards_batch", _fake_batch)
    monkeypatch.setattr(c, "_parse_cards_serial", _fake_serial)

    async def _noop(*a, **kw):
        return None

    monkeypatch.setattr(c, "_dismiss_popups", _noop)
    monkeypatch.setattr(c, "_scroll_page", _noop)
    monkeypatch.setattr(c, "_looks_like_login_wall", _noop)

    class _P:
        url = "https://www.xiaohongshu.com/search_result"

        async def goto(self, *a, **kw):
            return None

    monkeypatch.setenv("XHS_BATCH_RECALL_PARSE", "0")
    try:
        out, timing = asyncio.run(c._recall_cards(_P(), "Q1"))
    finally:
        monkeypatch.delenv("XHS_BATCH_RECALL_PARSE", raising=False)

    assert calls == ["serial"]
    assert timing["parse_path"] == "serial"


def test_switch_toggle_covers_both_directions():
    """验收 6：开关双向可切（默认批量 → 可回退串行 → 可恢复批量）。"""
    c = _crawler()
    old = os.environ.get("XHS_BATCH_RECALL_PARSE")
    os.environ.pop("XHS_BATCH_RECALL_PARSE", None)
    try:
        assert c._batch_recall_enabled() is True      # 默认批量
        os.environ["XHS_BATCH_RECALL_PARSE"] = "0"
        assert c._batch_recall_enabled() is False     # 回退串行
        os.environ["XHS_BATCH_RECALL_PARSE"] = "1"
        assert c._batch_recall_enabled() is True      # 恢复批量
    finally:
        if old is None:
            os.environ.pop("XHS_BATCH_RECALL_PARSE", None)
        else:
            os.environ["XHS_BATCH_RECALL_PARSE"] = old


def test_old_parse_path_source_still_present():
    """禁止项 1：旧解析实现未删除、未重写（仍在类上可调用）。"""
    assert hasattr(XHSCrawler, "_parse_cards_serial")
    src = inspect.getsource(XHSCrawler._parse_cards_serial)
    assert "self._is_video_card(card)" in src
    assert "self._safe_text(card, self.CARD_AUTHOR_SELECTOR)" in src
    assert "self._safe_text_candidates(card, self.CARD_TITLE_SELECTORS)" in src
    assert "seen_in_batch" in src


def test_batch_path_reuses_shared_field_parsers():
    """验收 5：字段后处理复用旧路径的同一批函数（语义不变）。"""
    src = inspect.getsource(XHSCrawler._parse_cards_batch)
    assert "self._normalize_date(date_text)" in src
    assert "self._parse_number(like_raw)" in src
    assert "not any(ch.isdigit() for ch in like_raw)" in src


def test_batch_path_uses_same_selectors_as_serial():
    """验收 5：批量路径使用与生产相同的选择器常量。"""
    src = inspect.getsource(XHSCrawler._parse_cards_batch)
    assert "self.CARD_SELECTOR" in src
    assert "self.CARD_LINK_SELECTOR" in src
    assert "self.CARD_AUTHOR_SELECTOR" in src
    assert "self.CARD_DATE_SELECTOR" in src
    assert "self.CARD_TITLE_SELECTORS" in src
    assert "self.CARD_LIKE_SELECTORS" in src
    assert "self.VIDEO_CARD_SELECTORS" in src
    assert "VIDEO_TYPE_KEYWORDS" in src


# ──────────────────────────────────────────────────────────────────────────
# 禁止项：其它模块未被改动
# ──────────────────────────────────────────────────────────────────────────

def test_other_recall_entry_untouched():
    """禁止项 3：不修改其他采集入口。"""
    assert "_parse_cards_batch" not in inspect.getsource(XHSCrawler._crawl_opencli)
    assert "_parse_cards_batch" not in inspect.getsource(XHSCrawler._crawl_playwright)


def test_downstream_modules_untouched():
    """禁止项 4/7：Round-robin / DeepRank / v7 筛选未被牵连。"""
    from app.services.research import prerank, deeprank, material_gate

    for mod in (prerank, deeprank, material_gate):
        src = inspect.getsource(mod)
        assert "_parse_cards_batch" not in src
        assert "BATCH_RECALL_PARSE" not in src


def test_no_budget_or_concurrency_change():
    """禁止项 5：未调整预算/并发/超时。"""
    src = inspect.getsource(XHSCrawler._recall_cards)
    assert "timeout=45000" in src            # goto 超时不变
    assert "random.uniform(0.5, 0.9)" in src  # 等待不变
    assert "rounds=1" in src                  # 滚动不变
    assert "asyncio.gather" not in src
    assert "Semaphore" not in src


def test_comment_fetch_untouched():
    """禁止项 6：未修改评论正文采集。"""
    from app.services.research import hybrid_comment_fetcher

    src = inspect.getsource(hybrid_comment_fetcher)
    assert "_parse_cards_batch" not in src
    assert "BATCH_RECALL_PARSE" not in src


def test_recall_via_backend_still_returns_list():
    """`_recall_via_backend` 返回类型契约不变（List[CandidateCard]）。"""
    src = inspect.getsource(XHSCrawler._recall_via_backend)
    assert "-> List[CandidateCard]" in src
    assert "await self._recall_cards(page, keyword)" in src
