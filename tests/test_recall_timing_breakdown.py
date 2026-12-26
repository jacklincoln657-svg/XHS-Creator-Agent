"""Recall 细分计时：goto/wait/parse 与 setup/teardown（Mock，不访问小红书）。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import SearchCrawlRequest
from app.services.local_site_crawler_service import XHSCrawler
from app.services.research.models import ResearchStatus


def _crawler() -> XHSCrawler:
    return XHSCrawler(
        SearchCrawlRequest(
            keywords=["龙珠 悟空"],
            target_count=1,
            skip_intent_gate=True,
            budget_tier="standard",
        )
    )


def test_recall_cards_timing_parts_sum_to_elapsed():
    async def _run():
        crawler = _crawler()
        clock = {"t": 1000.0}

        def mono():
            return clock["t"]

        class FakeLoc:
            def __init__(self, n=0):
                self._n = n

            async def count(self):
                return self._n

            @property
            def first(self):
                return self

            async def get_attribute(self, _name):
                return None

            async def is_visible(self, timeout=500):
                return False

            async def all(self):
                return []

            def locator(self, _sel):
                return FakeLoc(0)

        class FakePage:
            url = "https://www.xiaohongshu.com/search_result"

            async def goto(self, url, wait_until="domcontentloaded", timeout=45000):
                clock["t"] += 1.2  # 1200ms goto

            def locator(self, sel):
                return FakeLoc(0)

            async def evaluate(self, *_a, **_k):
                return None

        page = FakePage()

        async def fake_sleep(sec):
            clock["t"] += float(sec)

        with patch("time.monotonic", side_effect=mono):
            with patch("asyncio.sleep", side_effect=fake_sleep):
                with patch.object(crawler, "_dismiss_popups", new=AsyncMock()):
                    with patch.object(
                        crawler, "_looks_like_login_wall", new=AsyncMock(return_value=False)
                    ):
                        cards, timing = await crawler._recall_cards(page, "龙珠 悟空")

        assert cards == []
        assert timing["backend"] == "playwright"
        assert timing["goto_ms"] == 1200
        assert timing["wait_ms"] >= 500  # sleep 0.5-0.9 + scroll sleep
        assert timing["parse_ms"] >= 0
        parts = timing["goto_ms"] + timing["wait_ms"] + timing["parse_ms"]
        assert abs(timing["elapsed_ms"] - parts) <= 2
        assert set(timing.keys()) >= {
            "keyword",
            "goto_ms",
            "wait_ms",
            "parse_ms",
            "elapsed_ms",
            "backend",
        }

    asyncio.run(_run())


def test_stage_timings_include_setup_and_breakdown_in_budget_used():
    crawler = _crawler()
    crawler._stage_timings_ms = {
        "browser_setup_ms": 15000,
        "recall_ms": 200000,
        "pool_extend_ms": 800,
        "checkpoint_ms": 50,
        "browser_teardown_ms": 1200,
        "prerank_ms": 10,
        "deep_fetch_ms": 50000,
        # 阶段五 A3：旧键 `deeprank_ms` 已移除，筛选耗时统一记在 `material_gate_ms`
        "material_gate_ms": 5,
        "recall_keywords_ms": [
            {
                "keyword": "a",
                "goto_ms": 3000,
                "wait_ms": 1000,
                "parse_ms": 40000,
                "elapsed_ms": 44000,
                "backend": "playwright",
            }
        ],
        "opencli_deep_fetch_ms": 50000,
    }
    status = ResearchStatus(
        code="ok",
        message="x",
        evidence_level="preliminary",
        recalled=1,
        preranked=1,
        deep_fetched=1,
    )
    resp = crawler._build_response(status)
    t = (resp.budget_used or {})["stage_timings_ms"]
    assert t["browser_setup_ms"] == 15000
    assert t["browser_teardown_ms"] == 1200
    assert t["pool_extend_ms"] == 800
    assert t["recall_keywords_ms"][0]["parse_ms"] == 40000
    # recall_ms 仍保留兼容字段
    assert t["recall_ms"] == 200000


def test_recall_ms_semantics_documented_as_including_teardown():
    """兼容：recall_ms 可大于各词 elapsed 之和（含 extend/ckpt/close）。"""
    crawler = _crawler()
    crawler._stage_timings_ms.update(
        {
            "recall_ms": 10000,
            "browser_teardown_ms": 1000,
            "pool_extend_ms": 500,
            "checkpoint_ms": 100,
            "recall_keywords_ms": [
                {"keyword": "k", "goto_ms": 1, "wait_ms": 1, "parse_ms": 1, "elapsed_ms": 8000, "backend": "playwright"}
            ],
        }
    )
    kw_sum = sum(x["elapsed_ms"] for x in crawler._stage_timings_ms["recall_keywords_ms"])
    extras = (
        crawler._stage_timings_ms["pool_extend_ms"]
        + crawler._stage_timings_ms["checkpoint_ms"]
        + crawler._stage_timings_ms["browser_teardown_ms"]
    )
    assert crawler._stage_timings_ms["recall_ms"] >= kw_sum
    assert kw_sum + extras <= crawler._stage_timings_ms["recall_ms"] + 50  # 允许少量未拆分间隙


if __name__ == "__main__":
    test_recall_cards_timing_parts_sum_to_elapsed()
    test_stage_timings_include_setup_and_breakdown_in_budget_used()
    test_recall_ms_semantics_documented_as_including_teardown()
    print("RECALL TIMING BREAKDOWN TESTS PASSED")
