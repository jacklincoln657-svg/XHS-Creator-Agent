"""现有 Playwright 采集器的适配器包装（对照基准）。"""

from __future__ import annotations

import time
from typing import Optional

from app.models.schemas import SearchCrawlRequest
from app.services.local_site_crawler_service import XHSCrawler
from app.services.research.adapters.base import (
    AdapterCommentsResult,
    AdapterNoteDetail,
    AdapterSearchHit,
    AdapterSearchResult,
)
from app.services.research.models import CandidateCard
from app.services.xhs_playwright import (
    open_xhs_context,
    profile_ready,
    login_hint,
)


class PlaywrightRecallAdapter:
    name = "playwright"

    def __init__(self):
        self._crawler: Optional[XHSCrawler] = None
        self._session = None
        self._page = None
        self._pw = None

    async def _ensure(self) -> XHSCrawler:
        if self._crawler and self._page:
            return self._crawler

        if not profile_ready():
            raise RuntimeError(login_hint())

        from playwright.async_api import async_playwright

        req = SearchCrawlRequest(
            keywords=["__probe__"],
            target_count=1,
            budget_tier="fast",
            skip_intent_gate=True,  # 适配器内部探针，非用户检索入口
        )
        self._crawler = XHSCrawler(req)
        self._pw = await async_playwright().start()
        self._session = await open_xhs_context(self._pw, headless=True)
        context = self._session.context
        self._page = context.pages[0] if context.pages else await context.new_page()
        await self._crawler._ensure_logged_in(self._page, context)
        return self._crawler

    async def search(self, query: str, *, limit: int = 20) -> AdapterSearchResult:
        t0 = time.perf_counter()
        try:
            crawler = await self._ensure()
            cards, _kw_timing = await crawler._recall_cards(self._page, query)
            cards = cards[:limit]
            hits = [
                AdapterSearchHit(
                    url=c.url,
                    title=c.title,
                    author=c.author,
                    card_date=c.card_date,
                    likes=c.list_likes,
                    favorites=None,
                    comments=None,
                    is_video=c.is_video,
                )
                for c in cards
            ]
            return AdapterSearchResult(
                backend=self.name,
                query=query,
                hits=hits,
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                success=True,
            )
        except Exception as e:
            return AdapterSearchResult(
                backend=self.name,
                query=query,
                hits=[],
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                success=False,
                error=str(e),
            )

    async def fetch_note(self, note_ref: str) -> AdapterNoteDetail:
        t0 = time.perf_counter()
        try:
            crawler = await self._ensure()
            context = self._session.context
            detail = await context.new_page()
            try:
                note = await crawler._fetch_note_detail(
                    detail,
                    CandidateCard(url=note_ref, keyword="probe").to_dict(),
                )
            finally:
                await detail.close()
            if not note:
                return AdapterNoteDetail(
                    backend=self.name,
                    note_ref=note_ref,
                    elapsed_ms=(time.perf_counter() - t0) * 1000,
                    success=False,
                    error="detail parse returned None",
                )
            return AdapterNoteDetail(
                backend=self.name,
                note_ref=note_ref,
                title=note.title,
                content=note.content,
                likes=note.likes,
                favorites=note.favorites,
                comments=note.comments,
                author=note.author,
                publish_time=note.publish_time,
                url=note.url,
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                success=True,
                has_comment_bodies=False,
            )
        except Exception as e:
            return AdapterNoteDetail(
                backend=self.name,
                note_ref=note_ref,
                elapsed_ms=(time.perf_counter() - t0) * 1000,
                success=False,
                error=str(e),
            )

    async def fetch_comments(
        self, note_ref: str, *, limit: int = 20
    ) -> AdapterCommentsResult:
        return AdapterCommentsResult(
            backend=self.name,
            note_ref=note_ref,
            comments=[],
            elapsed_ms=0.0,
            success=False,
            error="playwright adapter: comment bodies not implemented",
        )

    async def aclose(self) -> None:
        try:
            if self._session:
                await self._session.close()
        finally:
            self._session = None
            self._page = None
            if self._pw:
                await self._pw.stop()
            self._pw = None
            self._crawler = None
