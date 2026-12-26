# -*- coding: utf-8 -*-
"""2026-12-01 事故回归：空页面被误判为「登录态失效」。

事故链路（真实日志 run `b5f882feca3146309c1d76ec7e202216`）：
  召回 46 篇成功 → PreRank 46/46 → DeepFetch 阶段二次校验登录
  → 主页恰好返回空骨架页 → 旧判据「没卡片 ⇒ 登录墙」→ 抛 RuntimeError
  → 该 try 只有 finally 没有 except → 异常穿透 → 整轮 run failed，46 篇作废。

本文件只覆盖判据本身（假 page，不联网）：
1. 空页面（有可见「登录」文字、无卡片、无笔记链接）⇒ **不再判登录墙**
2. 真登录墙（URL 跳 login / 可见二维码容器）⇒ 仍判登录墙
3. 真登录墙（可见「手机号登录」文字 + 无卡片）⇒ 仍判登录墙
4. `_ensure_logged_in` 在空页面上**不抛异常**（避免整轮采集中断）
5. `_ensure_logged_in` 在真登录墙时**仍抛异常**（登录态真没了必须让用户知道）
6. `_looks_like_empty_page` 与 `_looks_like_login_wall` 严格区分
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

from app.models.schemas import SearchCrawlRequest
from app.services.local_site_crawler_service import XHSCrawler


# ──────────────────────────────────────────────────────────────────────────
# 假页面：只需提供 url / goto / locator 三个能力
# ──────────────────────────────────────────────────────────────────────────

class _FakeLocator:
    def __init__(self, spec: Dict[str, Any]):
        self._spec = spec

    async def count(self) -> int:
        return int(self._spec.get("count", 0))

    async def is_visible(self, timeout: int = 500) -> bool:
        return bool(self._spec.get("visible", False))

    @property
    def first(self) -> "_FakeLocator":
        return self


class _FakePage:
    """按 CSS selector 语义近似映射到预设结果。"""

    def __init__(self, url: str, spec: Dict[str, Dict[str, Any]]):
        self.url = url
        self._spec = spec
        self.goto_calls: List[str] = []

    async def goto(self, url: str, *a: Any, **kw: Any) -> None:
        self.goto_calls.append(url)

    def locator(self, selector: str) -> _FakeLocator:
        # 选择器 → 预设 spec 的近似匹配（顺序敏感，见各用例）
        for key, value in self._spec.items():
            if key in selector:
                return _FakeLocator(value)
        return _FakeLocator({})


def _crawler() -> XHSCrawler:
    return XHSCrawler(
        SearchCrawlRequest(
            keywords=["测试词"],
            target_count=1,
            budget_tier="fast",
            skip_intent_gate=True,
        )
    )


# ──────────────────────────────────────────────────────────────────────────
# 1. 空页面 ⇒ 不判登录墙
# ──────────────────────────────────────────────────────────────────────────

def test_empty_page_is_not_login_wall():
    """回归：空骨架页（有「登录」顶栏文字、无卡片）不得判成登录墙。"""
    c = _crawler()
    page = _FakePage(
        "https://www.xiaohongshu.com/explore",
        {
            # "text=登录" 命中：页面顶栏可见「登录」文字（已登录用户也会看到）
            "text=登录": {"count": 1, "visible": True},
            # 没有笔记卡片
            "section.note-item": {"count": 0},
            # 没有任何笔记链接
            "a[href*='/explore/']": {"count": 0},
            "a[href*='/search_result/']": {"count": 0},
        },
    )
    assert asyncio.run(c._looks_like_login_wall(page)) is False


def test_empty_page_is_detected_as_empty():
    """空页面应被识别为「空页」，而不是登录墙。"""
    c = _crawler()
    page = _FakePage(
        "https://www.xiaohongshu.com/explore",
        {
            "text=登录": {"count": 1, "visible": True},
            "section.note-item": {"count": 0},
            "a[href*='/explore/']": {"count": 0},
            "a[href*='/search_result/']": {"count": 0},
        },
    )
    assert asyncio.run(c._looks_like_empty_page(page)) is True


def test_normal_page_is_not_empty():
    """正常主页（有卡片）既不是空页也不是登录墙。"""
    c = _crawler()
    page = _FakePage(
        "https://www.xiaohongshu.com/explore",
        {
            "text=登录": {"count": 1, "visible": True},
            "section.note-item": {"count": 30},
            "a[href*='/explore/']": {"count": 90},
            "a[href*='/search_result/']": {"count": 0},
        },
    )
    assert asyncio.run(c._looks_like_login_wall(page)) is False
    assert asyncio.run(c._looks_like_empty_page(page)) is False


# ──────────────────────────────────────────────────────────────────────────
# 2. 真登录墙 ⇒ 仍判登录墙
# ──────────────────────────────────────────────────────────────────────────

def test_login_url_is_login_wall():
    """URL 跳到 login 域 ⇒ 登录墙。"""
    c = _crawler()
    page = _FakePage(
        "https://www.xiaohongshu.com/login",
        {
            "text=登录": {"count": 1, "visible": True},
            "section.note-item": {"count": 0},
            "a[href*='/explore/']": {"count": 0},
        },
    )
    assert asyncio.run(c._looks_like_login_wall(page)) is True


def test_qrcode_container_is_login_wall():
    """可见二维码容器 ⇒ 登录墙（明确证据）。"""
    c = _crawler()
    page = _FakePage(
        "https://www.xiaohongshu.com/explore",
        {
            ".qrcode-img": {"count": 1, "visible": True},
            "section.note-item": {"count": 0},
            "a[href*='/explore/']": {"count": 0},
        },
    )
    assert asyncio.run(c._looks_like_login_wall(page)) is True


def test_security_limit_verify_container_is_login_wall():
    """安全限制 / 人机验证页 ⇒ 登录墙。

    实测（未登录或被风控）：小红书跳到
    ``/website-login/error?redirectPath=...``，title=「安全限制」，
    页面含可见的 ``[class*='verify']`` 容器。
    """
    c = _crawler()
    page = _FakePage(
        "https://www.xiaohongshu.com/website-login/error?redirectPath=/explore",
        {
            "[class*='verify']": {"count": 2, "visible": 2},
            "section.note-item": {"count": 0},
            "a[href*='/explore/']": {"count": 0},
        },
    )
    assert asyncio.run(c._looks_like_login_wall(page)) is True


def test_website_login_error_url_is_login_wall():
    """``/website-login/`` 路径 ⇒ 登录墙（URL 直接是证据）。"""
    c = _crawler()
    page = _FakePage(
        "https://www.xiaohongshu.com/website-login/error?redirectPath=/explore",
        {
            "section.note-item": {"count": 0},
            "a[href*='/explore/']": {"count": 0},
        },
    )
    assert asyncio.run(c._looks_like_login_wall(page)) is True


def test_phone_login_text_is_login_wall():
    """可见「手机号登录」+ 无卡片 ⇒ 登录墙。"""
    c = _crawler()
    page = _FakePage(
        "https://www.xiaohongshu.com/explore",
        {
            "text=手机号登录": {"count": 1, "visible": True},
            "section.note-item": {"count": 0},
            "a[href*='/explore/']": {"count": 0},
        },
    )
    assert asyncio.run(c._looks_like_login_wall(page)) is True


# ──────────────────────────────────────────────────────────────────────────
# 3. `_ensure_logged_in`：空页不抛、真登录墙照抛
# ──────────────────────────────────────────────────────────────────────────

def test_ensure_logged_in_does_not_raise_on_empty_page(monkeypatch):
    """关键回归：空页面上 `_ensure_logged_in` 不抛异常。

    旧行为在此抛 RuntimeError，且调用点的 try 只有 finally 没有 except，
    异常会穿透整轮采集 —— 已召回的候选全部作废。
    """
    c = _crawler()

    async def _noop(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(c, "_dismiss_popups", _noop)

    page = _FakePage(
        "https://www.xiaohongshu.com/explore",
        {
            "text=登录": {"count": 1, "visible": True},
            "section.note-item": {"count": 0},
            "a[href*='/explore/']": {"count": 0},
            "a[href*='/search_result/']": {"count": 0},
        },
    )
    # 不抛 = 测试通过
    asyncio.run(c._ensure_logged_in(page, None))


def test_ensure_logged_in_still_raises_on_real_login_wall(monkeypatch):
    """真登录墙仍必须抛异常（登录态真没了，用户要知道）。"""
    c = _crawler()

    async def _noop(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(c, "_dismiss_popups", _noop)

    page = _FakePage(
        "https://www.xiaohongshu.com/explore",
        {
            ".qrcode-img": {"count": 1, "visible": True},
            "section.note-item": {"count": 0},
            "a[href*='/explore/']": {"count": 0},
        },
    )
    try:
        asyncio.run(c._ensure_logged_in(page, None))
    except RuntimeError as e:
        assert "登录态已失效" in str(e)
    else:
        raise AssertionError("真登录墙时必须抛 RuntimeError")


# ──────────────────────────────────────────────────────────────────────────
# 4. 搜索页的空页也不再抛「需要重新登录」
# ──────────────────────────────────────────────────────────────────────────

def test_recall_cards_empty_page_does_not_raise(monkeypatch):
    """搜索页返回空骨架页时不得抛「需要重新登录或人机验证」。

    旧行为：空页 ⇒ 误判登录墙 ⇒ 抛异常 ⇒ 整轮召回失败。
    """
    c = _crawler()

    async def _noop(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(c, "_dismiss_popups", _noop)
    monkeypatch.setattr(c, "_scroll_page", _noop)

    async def _fake_batch(page: Any, keyword: str):
        return [], 0

    async def _fake_serial(page: Any, keyword: str):
        return [], 0

    monkeypatch.setattr(c, "_parse_cards_batch", _fake_batch)
    monkeypatch.setattr(c, "_parse_cards_serial", _fake_serial)

    page = _FakePage(
        "https://www.xiaohongshu.com/search_result",
        {
            "text=登录": {"count": 1, "visible": True},
            "section.note-item": {"count": 0},
            "a[href*='/explore/']": {"count": 0},
            "a[href*='/search_result/']": {"count": 0},
        },
    )
    out, timing = asyncio.run(c._recall_cards(page, "Q1"))
    assert out == []
    assert timing["parsed_cards"] == 0


def test_wait_for_search_cards_timeout_returns_false():
    c = _crawler()

    class _P:
        async def wait_for_selector(self, *a: Any, **kw: Any) -> None:
            raise TimeoutError("timeout")

    assert asyncio.run(c._wait_for_search_cards(_P(), timeout_ms=50)) is False


def test_wait_for_search_cards_attached_returns_true():
    c = _crawler()

    class _P:
        async def wait_for_selector(self, sel: str, timeout: int = 10000, state: str = "attached"):
            assert sel == "section.note-item"
            assert state == "attached"
            return True

    assert asyncio.run(c._wait_for_search_cards(_P())) is True


def test_recall_cards_waits_for_cards_before_parse(monkeypatch):
    c = _crawler()
    order: List[str] = []

    async def _wait(page: Any, timeout_ms: int = 10000) -> bool:
        order.append("wait")
        return True

    async def _scroll(page: Any, rounds: int = 1) -> None:
        order.append("scroll")

    async def _batch(page: Any, keyword: str):
        order.append("parse")
        return [], 0

    async def _noop(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(c, "_wait_for_search_cards", _wait)
    monkeypatch.setattr(c, "_scroll_page", _scroll)
    monkeypatch.setattr(c, "_parse_cards_batch", _batch)
    monkeypatch.setattr(c, "_dismiss_popups", _noop)
    monkeypatch.setattr(c, "_looks_like_login_wall", _noop)

    class _P:
        url = "https://www.xiaohongshu.com/search_result"

        async def goto(self, *a: Any, **kw: Any) -> None:
            return None

    asyncio.run(c._recall_cards(_P(), "Q1"))
    assert order == ["wait", "scroll", "parse"]
