"""清洗判定与「清洗 + 补采一轮」：不调真实 LLM、不跑真实采集。"""
from __future__ import annotations

import asyncio

from app.services.research.insight_collection import (
    InsightBudget,
    InsightCollectResult,
    NoteCollectRow,
    _cleanup_and_refill,
    judge_comment_cleanup,
)
from app.services.research.models import CandidateCard
from app.models.schemas import ResearchBrief


def _card(url: str) -> CandidateCard:
    return CandidateCard(url=url, keyword="k1", title=url)


def _brief() -> ResearchBrief:
    return ResearchBrief(
        status="ready",
        assistant_reply="ok",
        subject="求职",
        task_goal="了解求职者的处境",
        search_keywords=["求职"],
    )


def _fake_invoke(labels):
    """labels: 按批返回的 label 列表；每批都回同一形状。"""

    def _fn(vars_):
        block = vars_["comments_block"]
        n = len([ln for ln in block.splitlines() if ln.startswith("[")])
        return {
            "results": [
                {"idx": i, "label": labels[i] if i < len(labels) else "KEEP"}
                for i in range(n)
            ]
        }

    return _fn


def test_cleanup_keeps_everything_without_brief():
    keep = judge_comment_cleanup(["a", "b"], None, invoke_fn=_fake_invoke([]))
    assert keep == [True, True]


def test_cleanup_marks_noise_and_keeps_order():
    keep = judge_comment_cleanup(
        ["我也是", "失业半年了", "有道理"],
        _brief(),
        invoke_fn=_fake_invoke(["EXCLUDE_NOISE", "KEEP", "EXCLUDE_NOISE"]),
    )
    assert keep == [False, True, False]


def test_cleanup_bad_indexes_fall_back_to_keep():
    def _fn(_vars):
        return {"results": [{"idx": 99, "label": "EXCLUDE_NOISE"}]}

    keep = judge_comment_cleanup(["x", "y"], _brief(), invoke_fn=_fn)
    assert keep == [True, True]


def test_cleanup_exception_falls_back_to_keep():
    def _fn(_vars):
        raise RuntimeError("boom")

    keep = judge_comment_cleanup(["x"], _brief(), invoke_fn=_fn)
    assert keep == [True]


def test_cleanup_retries_with_backoff_then_succeeds(monkeypatch):
    """首次失败后应退避重试，而不是立即重试或直接放弃。"""
    sleeps = []
    monkeypatch.setattr(
        "app.services.research.insight_collection.time.sleep", sleeps.append
    )
    calls = {"n": 0}

    def _fn(_vars):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("429 rate limit")
        return {"results": [{"idx": 0, "label": "EXCLUDE_NOISE"}]}

    keep = judge_comment_cleanup(["x"], _brief(), invoke_fn=_fn)
    assert keep == [False]
    assert calls["n"] == 2
    assert sleeps == [1.0]


def test_cleanup_and_refill_moves_noise_to_excluded_and_refills(monkeypatch):
    async def _fake(comments, brief, **_k):
        return [c != "noise" for c in comments]

    monkeypatch.setattr(
        "app.services.research.insight_collection.judge_comment_cleanup_async",
        _fake,
    )
    card_a = _card("https://xhs/a")
    card_b = _card("https://xhs/b")
    collection = InsightCollectResult(
        rows=[
            NoteCollectRow(
                card=card_a,
                comments=["keep1", "noise", "keep2"],
                stop_reason="per_note_cap",
            ),
            NoteCollectRow(card=card_b, comments=[], stop_reason="unprocessed"),
        ],
        saved_comments=3,
        unprocessed=1,
    )

    async def fetch(url, limit, *, session, skip_open):
        return True, [f"{url}-c{i}" for i in range(min(limit, 1))], ""

    out = asyncio.run(
        _cleanup_and_refill(
            collection,
            [card_a, card_b],
            InsightBudget(first_collect=1, per_note_cap=10, global_cap=3),
            _brief(),
            fetch,
        )
    )
    first = out.rows[0]
    assert first.comments == ["keep1", "keep2"]
    assert first.excluded == ["noise"]
    # 腾出 1 条 → 补采 b，且 b 的 unprocessed 占位行被替换
    assert [r.card.url for r in out.rows] == ["https://xhs/a", "https://xhs/b"]
    assert out.rows[1].comments == ["https://xhs/b-c0"]
    assert out.unprocessed == 0


def test_cleanup_skips_noise_rows(monkeypatch):
    """noise 行（comments 已空、评论在 excluded）不参与清洗 ⇒ 不重复扣减、freed 不高估。"""
    calls = []

    async def _fake(comments, brief, **_k):
        calls.extend(comments)
        return [False for _ in comments]

    monkeypatch.setattr(
        "app.services.research.insight_collection.judge_comment_cleanup_async",
        _fake,
    )
    card_a = _card("https://xhs/a")
    collection = InsightCollectResult(
        rows=[
            NoteCollectRow(
                card=card_a,
                comments=[],
                excluded=["n1", "n2"],
                stop_reason="noise",
            ),
        ],
        saved_comments=0,
        noise_stop=1,
    )

    async def fetch(url, limit, *, session, skip_open):
        return True, [], ""

    out = asyncio.run(
        _cleanup_and_refill(
            collection,
            [card_a],
            InsightBudget(first_collect=1, per_note_cap=10, global_cap=2),
            _brief(),
            fetch,
        )
    )
    assert calls == []  # 未调用清理判断
    assert out.rows[0].comments == []  # noise 的评论不在 comments 中
    assert out.rows[0].excluded == ["n1", "n2"]  # 原样保留供审计
    assert out.saved_comments == 0  # 未被重复扣减
    assert out.noise_stop == 1


def test_cleanup_and_refill_does_not_recollect_fully_cleaned_note(monkeypatch):
    """整篇被删光时，该篇已采过，不得再次进入补采队列。"""

    async def _fake(comments, brief, **_k):
        return [False for _ in comments]

    monkeypatch.setattr(
        "app.services.research.insight_collection.judge_comment_cleanup_async",
        _fake,
    )
    card_a = _card("https://xhs/a")
    collection = InsightCollectResult(
        rows=[
            NoteCollectRow(
                card=card_a, comments=["x", "y"], stop_reason="per_note_cap"
            )
        ],
        saved_comments=2,
    )
    fetched = []

    async def fetch(url, limit, *, session, skip_open):
        fetched.append(url)
        return True, ["z"], ""

    asyncio.run(
        _cleanup_and_refill(
            collection,
            [card_a],
            InsightBudget(first_collect=1, per_note_cap=10, global_cap=2),
            _brief(),
            fetch,
        )
    )
    assert fetched == []
    assert len(collection.rows) == 1
    assert collection.rows[0].comments == []
    assert collection.rows[0].excluded == ["x", "y"]


def test_cleanup_and_refill_does_not_double_count_unprocessed(monkeypatch):
    """补采只够覆盖 1 篇时，其余篇的 unprocessed 不能被重复计数。"""

    async def _fake(comments, brief, **_k):
        return [c != "noise" for c in comments]

    monkeypatch.setattr(
        "app.services.research.insight_collection.judge_comment_cleanup_async",
        _fake,
    )
    card_a = _card("https://xhs/a")
    card_b = _card("https://xhs/b")
    card_c = _card("https://xhs/c")
    collection = InsightCollectResult(
        rows=[
            NoteCollectRow(
                card=card_a, comments=["keep", "noise"], stop_reason="per_note_cap"
            ),
            NoteCollectRow(card=card_b, comments=[], stop_reason="unprocessed"),
            NoteCollectRow(card=card_c, comments=[], stop_reason="unprocessed"),
        ],
        saved_comments=2,
        unprocessed=2,
    )

    async def fetch(url, limit, *, session, skip_open):
        return True, [f"{url}-c0"], ""

    out = asyncio.run(
        _cleanup_and_refill(
            collection,
            [card_a, card_b, card_c],
            InsightBudget(first_collect=1, per_note_cap=10, global_cap=2),
            _brief(),
            fetch,
        )
    )
    urls = sorted(r.card.url for r in out.rows)
    assert urls == ["https://xhs/a", "https://xhs/b", "https://xhs/c"]
    # b 被补采 → 不再算 unprocessed；c 仍未处理 → 只算 1 次
    assert out.unprocessed == 1
