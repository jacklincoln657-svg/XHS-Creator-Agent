"""洞察入口方向过滤的**异步非阻塞**版：不阻塞事件循环、顺序一致、失败隔离、并发受限。

不跑真实采集、不调真实 LLM。
"""
from __future__ import annotations

import asyncio
import threading
import time

from app.models.schemas import ResearchBrief
from app.services.research.insight_collection import (
    apply_direction_filter,
    apply_direction_filter_async,
)
from app.services.research.models import CandidateCard


def _card(i: int, title: str | None = None) -> CandidateCard:
    return CandidateCard(
        url=f"https://xhs/{i}",
        keyword="k1",
        title=title if title is not None else f"t{i}",
    )


def _brief() -> ResearchBrief:
    return ResearchBrief(
        status="ready",
        assistant_reply="ok",
        subject="考研择校",
        task_goal="了解用户怎么选学校",
        search_keywords=["考研择校"],
    )


def _invoke(vars_):
    """与同步版测试同口径：广告排除、崩了抛错、其余保留。"""
    title = vars_["title"]
    if "广告" in title:
        return {"decision": "exclude", "reason": "ad"}
    if "崩了" in title:
        raise RuntimeError("boom")
    return {"decision": "keep", "reason": "on_topic"}


def test_async_matches_sync_output_and_order():
    pending = [
        _card(1),
        _card(2, "广告买课"),
        _card(3),
        _card(4, "崩了"),
        _card(5, "  "),  # 空标题：不调 LLM
        _card(6),
    ]
    sync_disc = apply_direction_filter(pending, _brief(), invoke_fn=_invoke)
    async_disc = asyncio.run(
        apply_direction_filter_async(pending, _brief(), invoke_fn=_invoke)
    )

    assert [c.url for c in async_disc.kept] == [c.url for c in sync_disc.kept]
    assert async_disc.excluded == sync_disc.excluded == 1
    assert async_disc.kept_uncertain == sync_disc.kept_uncertain
    assert async_disc.filter_failed_kept == sync_disc.filter_failed_kept == 1
    # 记录顺序与输入一致
    assert [r.card.url for r in async_disc.records] == [
        r.card.url for r in sync_disc.records
    ]


def test_does_not_block_event_loop():
    """方向过滤进行中，事件循环仍能调度其它协程（这就是本缺陷的核心）。"""
    ticks = {"n": 0}
    stop = {"v": False}

    async def ticker():
        while not stop["v"]:
            ticks["n"] += 1
            await asyncio.sleep(0.01)

    def slow_invoke(_vars):
        time.sleep(0.15)  # 模拟同步 LLM 往返
        return {"decision": "keep", "reason": "ok"}

    async def main():
        t = asyncio.create_task(ticker())
        await apply_direction_filter_async(
            [_card(i) for i in range(8)], _brief(), invoke_fn=slow_invoke, concurrency=2
        )
        stop["v"] = True
        await t

    asyncio.run(main())
    # 若阻塞事件循环，ticker 在 ~1.2s 内几乎不会执行
    assert ticks["n"] > 20


def test_concurrency_limit_is_enforced():
    lock = threading.Lock()
    state = {"cur": 0, "peak": 0}

    def invoke(_vars):
        with lock:
            state["cur"] += 1
            state["peak"] = max(state["peak"], state["cur"])
        time.sleep(0.05)
        with lock:
            state["cur"] -= 1
        return {"decision": "keep", "reason": "ok"}

    asyncio.run(
        apply_direction_filter_async(
            [_card(i) for i in range(16)], _brief(), invoke_fn=invoke, concurrency=3
        )
    )
    assert state["peak"] <= 3, state["peak"]
    assert state["peak"] >= 2, state["peak"]  # 确实并发了，不是串行


def test_single_failure_does_not_break_batch():
    def invoke(vars_):
        if vars_["title"] == "t3":
            raise RuntimeError("boom")
        return {"decision": "keep", "reason": "ok"}

    disc = asyncio.run(
        apply_direction_filter_async(
            [_card(i) for i in range(6)], _brief(), invoke_fn=invoke, concurrency=3
        )
    )
    assert len(disc.kept) == 6
    assert disc.filter_failed_kept == 1
    assert disc.excluded == 0


def test_no_brief_keeps_all_without_llm():
    called = []

    def invoke(_vars):
        called.append(1)
        return {"decision": "exclude", "reason": "x"}

    disc = asyncio.run(
        apply_direction_filter_async([_card(1), _card(2)], None, invoke_fn=invoke)
    )
    assert called == []
    assert len(disc.kept) == 2
    assert disc.kept_uncertain == 2
