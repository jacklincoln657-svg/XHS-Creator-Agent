"""洞察 Step 2–5：点赞排序、预算、逐篇采集、run 侧车。不跑真实采集、不调真实 LLM。"""
from __future__ import annotations

import asyncio

import pytest

from app.models.schemas import ResearchBrief, SearchCrawlRequest
from app.services.research.insight_collection import (
    InsightBudget,
    InsightDiscovery,
    NoteCollectRow,
    _card_note_id,
    build_insight_sidecar,
    collect_insight_comments,
    finish_insight_response,
    interleave_by_source,
    resolve_insight_budget,
    sort_kept_by_list_likes,
)
from app.services.research.models import CandidateCard
from app.services.local_site_crawler_service import XHSCrawler


def _card(**kwargs) -> CandidateCard:
    data = {"url": "https://www.xiaohongshu.com/explore/abc", "keyword": "k1"}
    data.update(kwargs)
    return CandidateCard(**data)


def _brief() -> ResearchBrief:
    return ResearchBrief(
        status="ready",
        assistant_reply="ok",
        subject="考研择校",
        task_goal="了解用户怎么选学校",
        search_keywords=["考研择校"],
    )


def test_sort_likes_desc_missing_last_ties_keep_order():
    cards = [
        _card(url="https://xhs/a", title="a", list_likes=10),
        _card(url="https://xhs/b", title="b", list_likes=None),
        _card(url="https://xhs/c", title="c", list_likes=10),
        _card(url="https://xhs/d", title="d", list_likes=3),
        _card(url="https://xhs/e", title="e", list_likes=None),
        _card(url="https://xhs/f", title="f", list_likes=30),
    ]
    out = sort_kept_by_list_likes(cards)
    assert [c.url for c in out] == [
        "https://xhs/f",
        "https://xhs/a",
        "https://xhs/c",
        "https://xhs/d",
        "https://xhs/b",
        "https://xhs/e",
    ]


def test_budget_defaults_and_request_override():
    default = resolve_insight_budget()
    assert default.to_dict() == {
        "first_collect": 50,
        "per_note_cap": 150,
        "global_cap": 1000,
    }
    req = SearchCrawlRequest(
        keywords=["k"],
        skip_intent_gate=True,
        research_path="insight",
        insight_first_collect=10,
        insight_per_note_cap=20,
        insight_global_cap=17,
    )
    over = resolve_insight_budget(req)
    assert over.to_dict() == {
        "first_collect": 10,
        "per_note_cap": 20,
        "global_cap": 17,
    }


def test_budget_rejects_invalid():
    req = SearchCrawlRequest(
        keywords=["k"],
        skip_intent_gate=True,
        research_path="insight",
        insight_first_collect=80,
        insight_per_note_cap=50,
        insight_global_cap=100,
    )
    with pytest.raises(ValueError):
        resolve_insight_budget(req)


def test_remaining_17_collects_17_and_skips_continue():
    calls = []

    async def fetch(url, limit, *, session, skip_open):
        calls.append((url, limit, skip_open))
        return True, [f"c{i}" for i in range(100)], ""

    def cont(*_a, **_k):
        raise AssertionError("remaining 0 must not call continue")

    budget = InsightBudget(first_collect=50, per_note_cap=200, global_cap=17)
    queue = [
        _card(url="https://xhs/n1", title="n1", list_likes=9),
        _card(url="https://xhs/n2", title="n2", list_likes=1),
    ]
    result = asyncio.run(
        collect_insight_comments(
            queue, budget, brief=_brief(), fetch_fn=fetch, continue_fn=cont
        )
    )
    assert calls == [("https://xhs/n1", 17, False)]
    assert result.continue_calls == 0
    assert result.saved_comments == 17
    assert result.rows[0].collected == 17
    assert result.rows[0].stop_reason == "global_cap"
    assert result.rows[1].stop_reason == "unprocessed"
    assert result.unprocessed == 1


def test_noise_stop_keeps_first_batch_and_moves_on():
    """noise 行仍写入记录，但**不占额度、不计入 saved**（额度可被后续笔记再用）。"""
    async def fetch(url, limit, *, session, skip_open):
        return True, [f"{url}-{i}" for i in range(limit)], ""

    def cont(_comments, _brief):
        return "stop_noise"

    budget = InsightBudget(first_collect=5, per_note_cap=20, global_cap=12)
    queue = [
        _card(url="https://xhs/n1", title="n1"),
        _card(url="https://xhs/n2", title="n2"),
    ]
    result = asyncio.run(
        collect_insight_comments(
            queue, budget, brief=_brief(), fetch_fn=fetch, continue_fn=cont
        )
    )
    assert result.noise_stop == 2
    # noise 行的评论移入 excluded，不再留在 comments
    assert result.rows[0].collected == 0
    assert result.rows[0].excluded == [f"https://xhs/n1-{i}" for i in range(5)]
    assert result.rows[1].collected == 0
    # 两篇均判定 noise ⇒ 额度全部退回 ⇒ 净保存为 0
    assert result.saved_comments == 0
    assert all(row.stop_reason == "noise" for row in result.rows)


def test_noise_refund_lets_next_note_collect():
    """noise 退回的额度必须能被队列中后续笔记使用。"""
    async def fetch(url, limit, *, session, skip_open):
        return True, [f"{url}-{i}" for i in range(limit)], ""

    def cont(comments, _brief):
        # 只有 n1 被判 noise；n2 允许继续
        return "stop_noise" if comments and comments[0].startswith("https://xhs/n1") else "continue"

    budget = InsightBudget(first_collect=5, per_note_cap=20, global_cap=10)
    queue = [
        _card(url="https://xhs/n1", title="n1"),
        _card(url="https://xhs/n2", title="n2"),
    ]
    result = asyncio.run(
        collect_insight_comments(
            queue, budget, brief=_brief(), fetch_fn=fetch, continue_fn=cont
        )
    )
    rows = {r.card.url: r for r in result.rows}
    assert rows["https://xhs/n1"].stop_reason == "noise"
    # n2 未因 n1 占用额度而被判 unprocessed；n1 退回的 5 条使 n2 可拿满 global_cap=10
    assert rows["https://xhs/n2"].stop_reason != "unprocessed"
    assert rows["https://xhs/n2"].collected == 10
    assert result.unprocessed == 0


def test_continue_same_visit_skip_open_to_per_note_cap():
    calls = []

    async def fetch(url, limit, *, session, skip_open):
        calls.append((limit, skip_open, session))
        return True, [f"c{i}" for i in range(limit)], ""

    budget = InsightBudget(first_collect=5, per_note_cap=8, global_cap=100)
    queue = [_card(url="https://xhs/n1", title="n1")]
    result = asyncio.run(
        collect_insight_comments(
            queue,
            budget,
            brief=_brief(),
            fetch_fn=fetch,
            continue_fn=lambda *_a, **_k: "continue",
        )
    )
    assert calls[0][0] == 5 and calls[0][1] is False
    assert calls[1][0] == 8 and calls[1][1] is True
    assert calls[0][2] == calls[1][2]
    assert result.rows[0].collected == 8
    assert result.rows[0].stop_reason == "per_note_cap"


def test_collect_does_not_call_merge_comments(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("merge_comments must not be called")

    monkeypatch.setattr(
        "app.services.note_bundle_store.merge_comments", boom
    )

    async def fetch(url, limit, *, session, skip_open):
        return True, [f"c{i}" for i in range(3)], ""

    budget = InsightBudget(first_collect=3, per_note_cap=10, global_cap=3)
    queue = [_card(url="https://xhs/n1", title="n1")]
    result = asyncio.run(
        collect_insight_comments(
            queue,
            budget,
            brief=_brief(),
            fetch_fn=fetch,
            continue_fn=lambda *_a, **_k: (_ for _ in ()).throw(
                AssertionError("no continue")
            ),
        )
    )
    assert result.saved_comments == 3
    assert all(isinstance(t, str) for t in result.rows[0].comments)


def test_sidecar_and_result_items_keep_counts_not_bodies(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", tmp_path)
    from app.services.research.run_store import (
        insight_comments_path,
        write_insight_comments,
    )

    budget = InsightBudget(50, 200, 1000)
    kept = [_card(url="https://xhs/n1", title="n1", list_likes=4)]
    disc = InsightDiscovery(kept=list(kept), video=1, invalid=1, excluded=2)

    async def fetch(url, limit, *, session, skip_open):
        return True, ["经历很好", "我也是"], ""

    collection = asyncio.run(
        collect_insight_comments(
            kept,
            InsightBudget(2, 10, 10),
            brief=_brief(),
            fetch_fn=fetch,
            continue_fn=lambda *_a, **_k: "stop_noise",
        )
    )
    payload = build_insight_sidecar(
        run_id="run_test",
        budget=budget,
        disc=disc,
        collection=collection,
    )
    write_insight_comments("run_test", payload)
    path = insight_comments_path("run_test")
    assert path.exists()
    assert payload["params"]["global_cap"] == 1000
    # noise 判定 ⇒ 额度退回且不计入 saved；评论移入 excluded，行仍保留在侧车供审计
    assert payload["settlement"]["saved_comments"] == 0
    assert payload["settlement"]["noise_stop"] == 1
    assert payload["notes"][-1]["comments"] == []
    assert payload["notes"][-1]["excluded"] == ["经历很好", "我也是"]

    crawler = XHSCrawler(
        SearchCrawlRequest(
            keywords=["k1"],
            skip_intent_gate=True,
            research_path="insight",
        )
    )
    resp = finish_insight_response(
        crawler, kept, disc, budget=budget, collection=collection
    )
    # noise 篇的评论已被排除 ⇒ 不再计入已采评论数
    assert resp.items[0].comments == 0
    dumped = resp.model_dump()
    assert "经历很好" not in str(dumped.get("items"))
    # noise 判定 ⇒ 不计入 saved_comments（额度已退回）
    assert dumped["budget_used"]["insight_collection"]["saved_comments"] == 0


def test_sidecar_body_only_for_downstream_rows():
    """不变式：有正文 ⇒ 必有评论。noise / 无评论行不得带正文。"""
    card_a = _card(url="https://xhs/a", title="a")
    card_b = _card(url="https://xhs/b", title="b")
    card_c = _card(url="https://xhs/c", title="c")

    kept = NoteCollectRow(
        card=card_a, comments=["c1", "c2"], stop_reason="no_more", body="正文A"
    )
    noise = NoteCollectRow(
        card=card_b, comments=[], excluded=["n1"], stop_reason="noise", body="正文B"
    )
    empty = NoteCollectRow(
        card=card_c, comments=[], stop_reason="empty", body="正文C"
    )

    assert kept.to_sidecar()["body"] == "正文A"
    # 即使对象上残留了 body，非素材行也不得写入侧车
    assert "body" not in noise.to_sidecar()
    assert "body" not in empty.to_sidecar()


def test_sidecar_without_body_omits_field():
    row = NoteCollectRow(card=_card(url="https://xhs/a"), comments=["c1"])
    assert "body" not in row.to_sidecar()


# --- session 生命周期 ---


def test_release_called_once_per_note_after_full_lifecycle():
    """release_fn 在单篇**完整生命周期**结束后调用一次，而不是每次 _fetch 返回时。"""
    released = []

    async def fetch(url, limit, *, session, skip_open):
        return True, [f"{url}-{i}" for i in range(limit)], ""

    async def release(session):
        released.append(session)

    queue = [_card(url="https://xhs/n1", title="n1")]
    asyncio.run(
        collect_insight_comments(
            queue,
            InsightBudget(first_collect=2, per_note_cap=10, global_cap=10),
            brief=_brief(),
            fetch_fn=fetch,
            continue_fn=lambda *_a, **_k: "continue",
            release_fn=release,
        )
    )
    # 两次 fetch（首批 + 追加）但只释放一次
    assert released == [f"insight_{_card_note_id(queue[0])}"]


def test_release_called_on_noise_and_empty_and_unprocessed():
    """各条提前结束的分支都必须释放（unprocessed 没开过 session ⇒ 不释放）。"""
    released = []

    async def release(session):
        released.append(session)

    async def fetch(url, limit, *, session, skip_open):
        if "empty" in url:
            return True, [], ""
        return True, [f"{url}-{i}" for i in range(limit)], ""

    queue = [
        _card(url="https://xhs/noisy", title="noisy"),
        _card(url="https://xhs/empty", title="empty"),
        _card(url="https://xhs/later", title="later"),
        _card(url="https://xhs/skipped", title="skipped"),
    ]
    asyncio.run(
        collect_insight_comments(
            queue,
            InsightBudget(first_collect=2, per_note_cap=10, global_cap=10),
            brief=_brief(),
            fetch_fn=fetch,
            continue_fn=lambda comments, _b: (
                "stop_noise"
                if comments and comments[0].startswith("https://xhs/noisy")
                else "continue"
            ),
            release_fn=release,
        )
    )
    # noisy 判 noise（退回额度）、empty 无评论、later 用尽额度 ⇒ 三者都开过 session；
    # skipped 为 unprocessed（从未开 session ⇒ 不释放）。
    assert released == [
        f"insight_{_card_note_id(queue[0])}",
        f"insight_{_card_note_id(queue[1])}",
        f"insight_{_card_note_id(queue[2])}",
    ]


def test_release_called_when_fetch_raises():
    """fetch_fn 抛异常时 finally 仍释放，且原始异常不被掩盖。"""
    released = []

    card = _card(url="https://xhs/n1", title="n1")

    async def release(session):
        released.append(session)

    async def fetch(url, limit, *, session, skip_open):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(
            collect_insight_comments(
                [card],
                InsightBudget(first_collect=2, per_note_cap=10, global_cap=10),
                brief=_brief(),
                fetch_fn=fetch,
                release_fn=release,
            )
        )
    assert released == [f"insight_{_card_note_id(card)}"]


def test_release_failure_does_not_mask_fetch_error():
    """release_fn 自身失败不得掩盖原始采集错误。"""
    async def release(session):
        raise RuntimeError("release failed")

    async def fetch(url, limit, *, session, skip_open):
        raise RuntimeError("collect failed")

    with pytest.raises(RuntimeError, match="collect failed"):
        asyncio.run(
            collect_insight_comments(
                [_card(url="https://xhs/n1", title="n1")],
                InsightBudget(first_collect=2, per_note_cap=10, global_cap=10),
                brief=_brief(),
                fetch_fn=fetch,
                release_fn=release,
            )
        )
def test_no_release_without_release_fn():
    async def fetch(url, limit, *, session, skip_open):
        return True, [f"{url}-{i}" for i in range(limit)], ""

    result = asyncio.run(
        collect_insight_comments(
            [_card(url="https://xhs/n1", title="n1")],
            InsightBudget(first_collect=2, per_note_cap=10, global_cap=10),
            brief=_brief(),
            fetch_fn=fetch,
            continue_fn=lambda *_a, **_k: "continue",
        )
    )
    assert result.saved_comments == 10


# --- 重开重试：临时 session 必须在所有出口释放 ---


def test_failed_note_does_not_block_following_notes():
    """⭐ 失败的笔记不得阻断后续候选（各自独立成行，后续仍被处理）。"""
    calls = []

    async def fetch(url, limit, *, session, skip_open):
        calls.append(url)
        if "bad" in url:
            return False, [], "opencli timeout after 90.0s"
        return True, [f"{url}-{i}" for i in range(limit)], ""

    queue = [
        _card(url="https://xhs/bad", title="bad"),
        _card(url="https://xhs/good", title="good"),
    ]
    result = asyncio.run(
        collect_insight_comments(
            queue,
            InsightBudget(first_collect=3, per_note_cap=10, global_cap=10),
            brief=_brief(),
            fetch_fn=fetch,
            continue_fn=lambda *_a, **_k: "continue",
        )
    )
    rows = {r.card.url: r for r in result.rows}
    assert rows["https://xhs/bad"].stop_reason == "fail"
    assert rows["https://xhs/bad"].error
    # 后续候选仍被采集，未被前一篇的失败吞掉
    # （good 有首批 + continue 后的同访追加，故出现两次）
    assert calls[0] == "https://xhs/bad"
    assert calls.count("https://xhs/good") == 2
    # bad 未消耗额度 ⇒ good 可继续追加直到 global_cap
    assert rows["https://xhs/good"].collected == 10
    assert rows["https://xhs/good"].stop_reason == "global_cap"
    assert result.failed == 1


class _FakeAdapter:
    """只实现 `fetch_comments_scrolled` / `close_session` 的最小适配器。"""

    def __init__(self, responses):
        #: 每次调用的返回：(success, comments, error)
        self._responses = list(responses)
        self.calls = []
        self.closed = []

    async def fetch_comments_scrolled(self, url, *, limit, session, skip_open, **_kw):
        self.calls.append({"session": session, "skip_open": skip_open})
        success, comments, error = self._responses.pop(0)

        class _R:
            pass

        r = _R()
        r.success = success
        r.comments = [{"text": c} for c in comments]
        r.error = error
        return r

    async def close_session(self, session):
        self.closed.append(session)


def _run_retry(responses):
    from app.services.research.insight_collection import (
        _fetch_comments_with_retry,
    )

    adapter = _FakeAdapter(responses)
    out = asyncio.run(
        _fetch_comments_with_retry(
            adapter,
            "https://xhs/n1",
            50,
            session="insight_n1",
            skip_open=False,
            per_scroll_wait_sec=1.0,
            stall_rounds=3,
            window_mode="foreground",
        )
    )
    return adapter, out


def test_retry_session_released_when_retry_succeeds():
    adapter, (ok, texts, err, used) = _run_retry(
        [(True, [], ""), (True, ["c1"], "")]
    )
    assert ok and texts == ["c1"] and err == ""
    assert used == "insight_n1_r"
    assert adapter.closed == ["insight_n1_r"]


def test_retry_session_released_when_retry_also_fails():
    """⭐ 回归：重试仍失败时 `_r` session 也必须关闭（旧实现此处泄漏）。"""
    adapter, (ok, texts, err, used) = _run_retry(
        [(True, [], ""), (False, [], "opencli timeout after 90.0s")]
    )
    assert not ok
    assert "timeout" in err
    assert used == "insight_n1_r"
    assert adapter.closed == ["insight_n1_r"]


def test_retry_session_released_when_retry_raises():
    from app.services.research.insight_collection import (
        _fetch_comments_with_retry,
    )

    class _Boom(_FakeAdapter):
        async def fetch_comments_scrolled(self, url, **kw):
            self.calls.append({"session": kw["session"], "skip_open": kw["skip_open"]})
            if len(self.calls) == 2:
                raise RuntimeError("boom")
            class _R:
                success = True
                comments = []
                error = ""
            return _R()

    adapter = _Boom([])
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(
            _fetch_comments_with_retry(
                adapter,
                "https://xhs/n1",
                50,
                session="insight_n1",
                skip_open=False,
                per_scroll_wait_sec=1.0,
                stall_rounds=3,
                window_mode="foreground",
            )
        )
    assert adapter.closed == ["insight_n1_r"]


def test_no_retry_when_first_call_returns_comments():
    adapter, (ok, texts, err, used) = _run_retry([(True, ["c1", "c2"], "")])
    assert ok and texts == ["c1", "c2"]
    assert used == "insight_n1"
    assert adapter.closed == []  # 未重开 ⇒ 不关闭基础 session（调用方负责）
    assert len(adapter.calls) == 1


# --- 首次来源分组轮流调度 ---


def _urls(cards):
    return [c.url for c in cards]


def test_interleave_strict_abcd_round_robin():
    kws = ["A", "B", "C", "D"]
    cards = [
        _card(url="a1", keyword="A", list_likes=100),
        _card(url="a2", keyword="A", list_likes=90),
        _card(url="b1", keyword="B", list_likes=80),
        _card(url="b2", keyword="B", list_likes=70),
        _card(url="c1", keyword="C", list_likes=60),
        _card(url="c2", keyword="C", list_likes=50),
        _card(url="d1", keyword="D", list_likes=40),
        _card(url="d2", keyword="D", list_likes=30),
    ]
    assert _urls(interleave_by_source(cards, kws)) == [
        "a1", "b1", "c1", "d1", "a2", "b2", "c2", "d2",
    ]


def test_interleave_inner_likes_desc_missing_last():
    kws = ["A"]
    cards = [
        _card(url="low", keyword="A", list_likes=5),
        _card(url="none", keyword="A", list_likes=None),
        _card(url="high", keyword="A", list_likes=500),
        _card(url="mid", keyword="A", list_likes=50),
    ]
    assert _urls(interleave_by_source(cards, kws)) == [
        "high", "mid", "low", "none",
    ]


def test_interleave_empty_group_is_skipped():
    kws = ["A", "B", "C", "D"]
    cards = [
        _card(url="a1", keyword="A", list_likes=10),
        _card(url="c1", keyword="C", list_likes=10),
        _card(url="d1", keyword="D", list_likes=10),
    ]
    assert _urls(interleave_by_source(cards, kws)) == ["a1", "c1", "d1"]


def test_interleave_exhausted_group_does_not_block_others():
    kws = ["A", "B"]
    cards = [
        _card(url="a1", keyword="A", list_likes=10),
        _card(url="b1", keyword="B", list_likes=90),
        _card(url="b2", keyword="B", list_likes=80),
        _card(url="b3", keyword="B", list_likes=70),
    ]
    assert _urls(interleave_by_source(cards, kws)) == ["a1", "b1", "b2", "b3"]


def test_interleave_all_cards_no_duplicate():
    kws = ["A", "B"]
    cards = [
        _card(url=f"a{i}", keyword="A", list_likes=i) for i in range(5)
    ] + [_card(url=f"b{i}", keyword="B", list_likes=i) for i in range(3)]
    out = interleave_by_source(cards, kws)
    assert len(out) == 8
    assert len({c.url for c in out}) == 8
    assert {c.url for c in out} == {c.url for c in cards}


def test_interleave_unknown_source_goes_last_group():
    kws = ["A", "B"]
    cards = [
        _card(url="x1", keyword="不是本轮的词", list_likes=999),
        _card(url="empty", keyword="", list_likes=998),
        _card(url="a1", keyword="A", list_likes=1),
        _card(url="b1", keyword="B", list_likes=1),
        _card(url="x2", keyword="不是本轮的词", list_likes=1),
    ]
    assert _urls(interleave_by_source(cards, kws)) == [
        "a1", "b1", "x1", "empty", "x2",
    ]


def test_interleave_ties_keep_original_order():
    kws = ["A"]
    cards = [
        _card(url="first", keyword="A", list_likes=10),
        _card(url="second", keyword="A", list_likes=10),
        _card(url="third", keyword="A", list_likes=10),
    ]
    assert _urls(interleave_by_source(cards, kws)) == [
        "first", "second", "third",
    ]


def test_interleave_empty_inputs():
    assert interleave_by_source([], ["A", "B"]) == []
    cards = [_card(url="a1", keyword="A", list_likes=1)]
    assert _urls(interleave_by_source(cards, [])) == ["a1"]
