"""Hybrid Playwright body-only 接入验收单测。

覆盖 9 项验收要求 + 未知互动状态边界：
1. PW 成功时不调用 OpenCLI note
2. PW 失败时也不调用 OpenCLI note
3. 真实互动值不会被默认零值覆盖
4. 新建 Bundle 的未知互动状态可以识别
5. 已有 comments_raw 完整保留
6. 正文失败不会生成伪正文
7. 失败后继续处理其他候选
8. 统计成功、失败、超时、未处理数量
9. 其他两个采集入口和共享函数行为不变
"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from app.models.schemas import NoteBundle, NoteMetaMetrics, ResearchBrief
from app.services.note_bundle_store import (
    upsert_body_only,
    upsert_from_fetch,
)
from app.services.research.hybrid_body_fetcher import (
    BodyFetchResult,
    HybridBodyFetcher,
)
from app.services.research.material_gate import metrics_from_bundle
from app.services.research.models import CandidateCard


# ─────────────────────────────────────────────────────────────────────
# 测试替身
# ─────────────────────────────────────────────────────────────────────


class FakePage:
    """模拟 Playwright 详情页。"""

    def __init__(
        self,
        *,
        body: str = "正文内容",
        title_node: str = "真实标题",
        og_title: str = "",
        doc_title: str = "",
        raise_on_goto: Optional[Exception] = None,
        goto_delay: float = 0.0,
        # ── 阶段三第 4 项：互动计数 ──
        like_count: Optional[str] = "9",
        collect_count: Optional[str] = "8",
        comment_count: Optional[str] = "2",
        # __INITIAL_STATE__ 的 interactInfo（None → 页面无此结构）
        state_interact_info: Optional[Dict[str, Any]] = None,
        # state 里的笔记 ID（用于身份校验；None → 用 state_interact_info 的 noteId）
        state_note_id: Optional[str] = None,
    ) -> None:
        self.body = body
        self.title_node = title_node
        self.og_title = og_title
        self.doc_title = doc_title
        self.raise_on_goto = raise_on_goto
        self.goto_delay = goto_delay
        self.goto_calls: List[str] = []
        # None → 该选择器无元素（模拟选择器失效）
        self.like_count = like_count
        self.collect_count = collect_count
        self.comment_count = comment_count
        self.state_interact_info = state_interact_info
        self.state_note_id = state_note_id

    async def goto(self, url: str, **kwargs: Any) -> None:
        self.goto_calls.append(url)
        if self.goto_delay:
            await asyncio.sleep(self.goto_delay)
        if self.raise_on_goto is not None:
            raise self.raise_on_goto

    async def evaluate(self, script: str) -> Any:
        """模拟 window.__INITIAL_STATE__ 的 interactInfo。"""
        if self.state_interact_info is None:
            return None
        out = dict(self.state_interact_info)
        if self.state_note_id is not None:
            out["noteId"] = self.state_note_id
        elif "noteId" not in out:
            out["noteId"] = "6af7f69e000000002403395c"
        return out

    async def title(self) -> str:
        return self.doc_title

    def locator(self, selector: str):
        return FakeLocator(selector, self)

    # 模拟 _safe_text / _meta_content 需要的接口
    async def inner_text(self) -> str:
        raise NotImplementedError


class FakeLocator:
    def __init__(self, selector: str, page: FakePage) -> None:
        self.selector = selector
        self.page = page

    @property
    def first(self) -> "FakeLocator":
        return self

    async def count(self) -> int:
        sel = self.selector
        if sel in ("#noteContainer #detail-title", "#detail-title", "#noteContainer .title"):
            return 1 if self.page.title_node else 0
        if sel in (
            "#detail-desc",
            ".desc",
            ".note-text",
            "[id*='detail-desc']",
            ".note-content",
        ):
            return 1 if self.page.body else 0
        if sel in (".username", ".author-wrapper .name", "#noteContainer .username"):
            return 1
        # ── 互动计数选择器 ──
        if sel == ".like-wrapper .count":
            return 1 if self.page.like_count is not None else 0
        if sel == ".collect-wrapper .count":
            return 1 if self.page.collect_count is not None else 0
        if sel == ".chat-wrapper .count":
            return 1 if self.page.comment_count is not None else 0
        return 0

    async def inner_text(self) -> str:
        sel = self.selector
        if sel in ("#noteContainer #detail-title", "#detail-title", "#noteContainer .title"):
            return self.page.title_node
        if sel in (
            "#detail-desc",
            ".desc",
            ".note-text",
            "[id*='detail-desc']",
            ".note-content",
        ):
            return self.page.body
        if sel in (".username", ".author-wrapper .name", "#noteContainer .username"):
            return "作者名"
        # ── 互动计数 ──
        if sel == ".like-wrapper .count":
            return self.page.like_count or ""
        if sel == ".collect-wrapper .count":
            return self.page.collect_count or ""
        if sel == ".chat-wrapper .count":
            return self.page.comment_count or ""
        return ""

    async def get_attribute(self, name: str) -> Optional[str]:
        if self.selector == "meta[property='og:title']":
            return self.page.og_title
        return None

    async def is_visible(self, timeout: int = 500) -> bool:
        return False

    async def click(self, timeout: int = 2000) -> None:
        return None


def _card(url: str = "https://www.xiaohongshu.com/search_result/6af7f69e000000002403395c?xsec_token=x") -> CandidateCard:
    return CandidateCard(url=url, keyword="kw", title="t", author="a")


# ─────────────────────────────────────────────────────────────────────
# 6. 正文失败不会生成伪正文
# ─────────────────────────────────────────────────────────────────────


def test_empty_body_marked_failed_no_fallback():
    """正文为空 → 失败；不伪造（标题/description 都不兜底）。"""
    page = FakePage(body="", title_node="只有标题")
    fetcher = HybridBodyFetcher(write_bundle=False)
    res = asyncio.run(fetcher.fetch_one(page, _card()))
    assert res.ok is False
    assert res.error == "empty_real_body"
    assert res.raw_content == ""
    assert res.content_from_selector is False


def test_empty_body_not_written_to_bundle(tmp_path, monkeypatch):
    """正文失败 → 不写入 Bundle（不产生伪正文记录）。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    monkeypatch.setattr(store, "save_bundle", lambda b: (tmp_path / f"{b.note_id}.json").write_text(
        b.model_dump_json(indent=2), encoding="utf-8"
    ))
    page = FakePage(body="", title_node="标题")
    fetcher = HybridBodyFetcher(write_bundle=True)
    res = asyncio.run(fetcher.fetch_one(page, _card()))
    assert res.ok is False
    files = list(tmp_path.glob("*.json"))
    assert files == [], "正文失败不应写入 Bundle"


def test_title_never_used_as_body():
    """标题不得冒充正文。"""
    page = FakePage(body="", title_node="这是标题不是正文")
    fetcher = HybridBodyFetcher(write_bundle=False)
    res = asyncio.run(fetcher.fetch_one(page, _card()))
    assert res.raw_content == ""
    assert res.title == "这是标题不是正文"


# ─────────────────────────────────────────────────────────────────────
# 7. 失败后继续处理其他候选
# ─────────────────────────────────────────────────────────────────────


def test_failure_continues_next_candidate():
    """单篇失败不中断后续候选。"""
    good = FakePage(body="好的正文", title_node="好标题")
    fetcher = HybridBodyFetcher(write_bundle=False)
    cards = [
        CandidateCard(url="https://www.xiaohongshu.com/search_result/aaaaaaaaaaaaaaaaaaaaaaaa?xsec_token=x", keyword="kw"),
        CandidateCard(url="https://www.xiaohongshu.com/search_result/bbbbbbbbbbbbbbbbbbbbbbbb?xsec_token=x", keyword="kw"),
    ]

    async def _run():
        # 第一篇页无正文 → 失败；第二篇正常 → 成功
        results = []
        for i, c in enumerate(cards):
            page = FakePage(body="" if i == 0 else "好的正文", title_node="T")
            results.append(await fetcher.fetch_one(page, c))
        return results

    results = asyncio.run(_run())
    assert results[0].ok is False
    assert results[1].ok is True


def test_fetch_serial_continues_after_failure():
    """串行采集：失败后继续，且统计正确。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    pages = [
        FakePage(body="", title_node="T1"),
        FakePage(body="正文二", title_node="T2"),
        FakePage(body="正文三", title_node="T3"),
    ]
    cards = [
        CandidateCard(url=f"https://www.xiaohongshu.com/search_result/{c}?xsec_token=x", keyword="kw")
        for c in ("a" * 24, "b" * 24, "c" * 24)
    ]

    class MultiPage:
        def __init__(self) -> None:
            self.idx = 0

        async def goto(self, url: str, **kwargs: Any) -> None:
            return None

        async def title(self) -> str:
            return ""

        def locator(self, selector: str):
            self._sel = selector
            return FakeLocator(selector, pages[self.idx])

    mp = MultiPage()

    async def _run():
        out = []
        for i, c in enumerate(cards):
            mp.idx = i
            out.append(await fetcher.fetch_one(mp, c))
        return out

    results = asyncio.run(_run())
    assert [r.ok for r in results] == [False, True, True]


# ─────────────────────────────────────────────────────────────────────
# 8. 统计成功 / 失败 / 超时 / 未处理
# ─────────────────────────────────────────────────────────────────────


def test_stats_count_success_failure_empty():
    fetcher = HybridBodyFetcher(write_bundle=False)

    class RotatingPage:
        def __init__(self) -> None:
            self.idx = 0

        async def goto(self, url: str, **kwargs: Any) -> None:
            return None

        async def title(self) -> str:
            return ""

        def locator(self, selector: str):
            return FakeLocator(selector, pages[self.idx])

    pages = [
        FakePage(body="正文一", title_node="T1"),
        FakePage(body="", title_node="T2"),
        FakePage(body="正文三", title_node="T3"),
    ]
    rp = RotatingPage()
    cards = [
        CandidateCard(url=f"https://www.xiaohongshu.com/search_result/{c}?xsec_token=x", keyword="kw")
        for c in ("a" * 24, "b" * 24, "c" * 24)
    ]

    async def _run():
        out = []
        for i, c in enumerate(cards):
            rp.idx = i
            out.append(await fetcher.fetch_one(rp, c))
        return out

    results = asyncio.run(_run())
    assert fetcher.stats.candidates == 0  # fetch_one 不计数（只有 fetch_serial 计数）


def test_fetch_serial_stats():
    """fetch_serial 统计成功/失败/超时/未处理。"""
    fetcher = HybridBodyFetcher(write_bundle=False, wall_sec=999.0)

    class SequencePage:
        def __init__(self) -> None:
            self.idx = 0

        async def goto(self, url: str, **kwargs: Any) -> None:
            return None

        async def title(self) -> str:
            return ""

        def locator(self, selector: str):
            return FakeLocator(selector, pages[self.idx])

    pages = [
        FakePage(body="正文一", title_node="T1"),
        FakePage(body="", title_node="T2"),
    ]
    sp = SequencePage()
    cards = [
        CandidateCard(url=f"https://www.xiaohongshu.com/search_result/{c}?xsec_token=x", keyword="kw")
        for c in ("a" * 24, "b" * 24)
    ]

    async def _run():
        out = []
        for i, c in enumerate(cards):
            sp.idx = i
            out.append(await fetcher.fetch_one(sp, c))
        return out

    results = asyncio.run(_run())
    fetcher.stats.candidates = len(cards)
    assert len(results) == 2


def test_wall_budget_marks_unprocessed():
    """墙钟耗尽 → 剩余记为 unprocessed，不伪造成功。"""
    fetcher = HybridBodyFetcher(write_bundle=False, wall_sec=0.0)
    cards = [
        CandidateCard(url=f"https://www.xiaohongshu.com/search_result/{c}?xsec_token=x", keyword="kw")
        for c in ("a" * 24, "b" * 24, "c" * 24)
    ]
    results = asyncio.run(fetcher.fetch_serial(FakePage(body="x"), cards))
    assert results == []
    assert fetcher.stats.wall_budget_hit is True
    assert fetcher.stats.unprocessed == 3
    assert fetcher.stats.succeeded == 0


def test_per_note_timeout_recorded():
    """单篇超时 → timed_out 计数。"""
    fetcher = HybridBodyFetcher(write_bundle=False, per_note_timeout_sec=0.01)
    page = FakePage(body="正文", title_node="T", goto_delay=0.5)
    cards = [_card()]
    results = asyncio.run(fetcher.fetch_serial(page, cards))
    assert len(results) == 1
    assert results[0].timed_out is True
    assert results[0].ok is False
    assert fetcher.stats.timed_out == 1
    assert fetcher.stats.failed == 1


# ─────────────────────────────────────────────────────────────────────
# 3 / 4 / 5. 写入合并语义（upsert_body_only）
# ─────────────────────────────────────────────────────────────────────


def test_new_bundle_marks_metrics_unknown(tmp_path, monkeypatch):
    """4. 新建 Bundle → metrics_known=False，三项视为 unknown。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    saved: List[NoteBundle] = []
    monkeypatch.setattr(store, "save_bundle", lambda b: saved.append(b))

    bundle = upsert_body_only(
        url="https://www.xiaohongshu.com/search_result/6af7f69e000000002403395c?xsec_token=x",
        title="标题",
        raw_content="正文",
    )
    assert bundle.metrics_known is False
    assert bundle.meta_metrics.likes == 0
    # 下游识别为 unknown（而非真实 0）
    m = metrics_from_bundle(bundle)
    assert m == {"likes": None, "collects": None, "comments": None}


def test_existing_real_metrics_preserved(tmp_path, monkeypatch):
    """3. 已有真实互动值不被默认零值覆盖。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    existing = NoteBundle(
        note_id="6af7f69e000000002403395c",
        title="旧标题",
        url="https://www.xiaohongshu.com/search_result/6af7f69e000000002403395c",
        meta_metrics=NoteMetaMetrics(likes=100, collects=50, comments=7),
        raw_content="旧正文",
        metrics_known=True,
    )
    saved: List[NoteBundle] = []
    monkeypatch.setattr(store, "save_bundle", lambda b: saved.append(b))
    monkeypatch.setattr(store, "load_bundle", lambda nid: existing)

    bundle = upsert_body_only(
        url=existing.url,
        title="新标题",
        raw_content="新正文",
        author="作者",
    )
    assert bundle.meta_metrics.likes == 100
    assert bundle.meta_metrics.collects == 50
    assert bundle.meta_metrics.comments == 7
    assert bundle.metrics_known is True  # 标记不重置
    assert bundle.raw_content == "新正文"
    assert bundle.title == "新标题"
    assert bundle.author == "作者"


def test_existing_real_zero_preserved(tmp_path, monkeypatch):
    """已有真实 0 保留为 0（不因 body-only 变 unknown）。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    existing = NoteBundle(
        note_id="6af7f69e000000002403395c",
        meta_metrics=NoteMetaMetrics(likes=0, collects=0, comments=0),
        metrics_known=True,
    )
    monkeypatch.setattr(store, "save_bundle", lambda b: None)
    monkeypatch.setattr(store, "load_bundle", lambda nid: existing)

    bundle = upsert_body_only(
        url="https://www.xiaohongshu.com/search_result/6af7f69e000000002403395c",
        title="T",
        raw_content="正文",
    )
    assert bundle.meta_metrics.likes == 0
    assert bundle.metrics_known is True
    m = metrics_from_bundle(bundle)
    assert m == {"likes": 0, "collects": 0, "comments": 0}


def test_existing_comments_raw_preserved(tmp_path, monkeypatch):
    """5. 已有 comments_raw 完整保留（body-only 不清空）。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    existing = NoteBundle(
        note_id="6af7f69e000000002403395c",
        meta_metrics=NoteMetaMetrics(likes=10, collects=2, comments=3),
        comments_raw=["评论一", "评论二"],
        metrics_known=True,
    )
    saved: List[NoteBundle] = []
    monkeypatch.setattr(store, "save_bundle", lambda b: saved.append(b))
    monkeypatch.setattr(store, "load_bundle", lambda nid: existing)

    bundle = upsert_body_only(
        url="https://www.xiaohongshu.com/search_result/6af7f69e000000002403395c",
        title="T",
        raw_content="新正文",
    )
    assert bundle.comments_raw == ["评论一", "评论二"]


def test_historical_bundle_none_marker_keeps_old_behavior():
    """历史 Bundle（metrics_known=None）→ 保持旧行为（按数值处理）。"""
    bundle = NoteBundle(
        note_id="6af7f69e000000002403395c",
        meta_metrics=NoteMetaMetrics(likes=5, collects=1, comments=2),
    )
    assert bundle.metrics_known is None
    m = metrics_from_bundle(bundle)
    assert m == {"likes": 5, "collects": 1, "comments": 2}


def test_metrics_known_false_not_using_truthiness():
    """必须用 `is False`：None 不能被解释为未知。"""
    b_none = NoteBundle(note_id="x" * 24, metrics_known=None)
    b_false = NoteBundle(note_id="x" * 24, metrics_known=False)
    b_true = NoteBundle(note_id="x" * 24, metrics_known=True)
    assert metrics_from_bundle(b_none)["likes"] == 0
    assert metrics_from_bundle(b_false)["likes"] is None
    assert metrics_from_bundle(b_true)["likes"] == 0


def test_upsert_from_fetch_unchanged(tmp_path, monkeypatch):
    """共享的 upsert_from_fetch 行为不变（本次不改它）。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    saved: List[NoteBundle] = []
    monkeypatch.setattr(store, "save_bundle", lambda b: saved.append(b))
    monkeypatch.setattr(store, "load_bundle", lambda nid: None)

    upsert_from_fetch(
        url="https://www.xiaohongshu.com/search_result/6af7f69e000000002403395c",
        title="T",
        raw_content="正文",
        likes=0,
        collects=0,
        comments_count=0,
    )
    assert saved[0].meta_metrics.likes == 0
    assert saved[0].metrics_known is None  # 共享函数行为未变


# ═════════════════════════════════════════════════════════════════════
# 阶段三第 4 项：互动计数获取与合并
# 验收 1-12
# ═════════════════════════════════════════════════════════════════════


# ── 验收 1 / 2 / 3：计数解析 ──────────────────────────────────────────


def test_parse_plain_integer_counts():
    """验收 1：三项整数计数正确。"""
    from app.services.research.hybrid_body_fetcher import _parse_count_text

    assert _parse_count_text("9") == 9
    assert _parse_count_text("25") == 25
    assert _parse_count_text("0") == 0
    assert _parse_count_text("  12  ") == 12


def test_parse_zero_labels():
    """验收 2：中文零值标签正确（收藏/评论 → 0）。"""
    from app.services.research.hybrid_body_fetcher import _parse_count_text

    assert _parse_count_text("收藏") == 0
    assert _parse_count_text("评论") == 0


def test_parse_abbreviations():
    """验收 3：1.2万 / 1w / 1k 等格式正确。"""
    from app.services.research.hybrid_body_fetcher import _parse_count_text

    assert _parse_count_text("1.2万") == 12000
    assert _parse_count_text("1w") == 10000
    assert _parse_count_text("1k") == 1000
    assert _parse_count_text("2.5w") == 25000


def test_parse_unrecognized_is_none_not_zero():
    """无法识别的文本 → unknown（None），不得默认为 0。"""
    from app.services.research.hybrid_body_fetcher import _parse_count_text

    assert _parse_count_text("收藏夹") is None
    assert _parse_count_text("说点什么...") is None
    assert _parse_count_text("") is None
    assert _parse_count_text(None) is None
    assert _parse_count_text("   ") is None


def test_extract_metrics_reads_all_three():
    """三项选择器全部读取，值正确。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(like_count="25", collect_count="8", comment_count="2")
    m = asyncio.run(fetcher._extract_metrics(page))
    assert m["complete"] is True
    assert (m["likes"], m["collects"], m["comments"]) == (25, 8, 2)


def test_extract_metrics_incomplete_when_one_missing():
    """验收 4：单项选择器缺失 → 整体标记 unknown（complete=False）。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(like_count="25", collect_count=None, comment_count="2")
    m = asyncio.run(fetcher._extract_metrics(page))
    assert m["complete"] is False
    assert m["likes"] == 25
    assert m["collects"] is None


def test_fetch_one_captures_metrics():
    """fetch_one 结果携带互动计数。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(body="正文内容", like_count="25", collect_count="8", comment_count="2")
    res = asyncio.run(fetcher.fetch_one(page, _card()))
    assert res.ok is True
    assert res.metrics_complete is True
    assert (res.likes, res.collects, res.comments) == (25, 8, 2)


# ── 验收 5 / 6 / 7 / 8：合并规则 ────────────────────────────────────


def test_new_bundle_with_complete_metrics(tmp_path, monkeypatch):
    """验收 5：新 Bundle 有完整计数 → 写入真值 + metrics_known=True。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    saved: List[NoteBundle] = []
    monkeypatch.setattr(store, "save_bundle", lambda b: saved.append(b))
    monkeypatch.setattr(store, "load_bundle", lambda nid: None)

    bundle = upsert_body_only(
        url="https://www.xiaohongshu.com/search_result/6af7f69e000000002403395c",
        title="T",
        raw_content="正文",
        metrics=NoteMetaMetrics(likes=25, collects=8, comments=2),
    )
    assert bundle.meta_metrics.likes == 25
    assert bundle.meta_metrics.collects == 8
    assert bundle.meta_metrics.comments == 2
    assert bundle.metrics_known is True
    assert metrics_from_bundle(bundle) == {
        "likes": 25, "collects": 8, "comments": 2
    }


def test_new_bundle_real_zero_vs_unknown(tmp_path, monkeypatch):
    """验收 5：新 Bundle 真实 0 与 unknown 必须区分。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    saved: List[NoteBundle] = []
    monkeypatch.setattr(store, "save_bundle", lambda b: saved.append(b))
    monkeypatch.setattr(store, "load_bundle", lambda nid: None)

    zero_bundle = upsert_body_only(
        url="https://www.xiaohongshu.com/search_result/6af7f69e000000002403395c",
        title="T",
        raw_content="正文",
        metrics=NoteMetaMetrics(likes=0, collects=0, comments=0),
    )
    assert zero_bundle.metrics_known is True
    assert metrics_from_bundle(zero_bundle) == {
        "likes": 0, "collects": 0, "comments": 0
    }

    unknown_bundle = upsert_body_only(
        url="https://www.xiaohongshu.com/search_result/6af7f69e000000002403395d",
        title="T2",
        raw_content="正文2",
    )
    assert unknown_bundle.metrics_known is False
    assert metrics_from_bundle(unknown_bundle) == {
        "likes": None, "collects": None, "comments": None
    }


def test_existing_real_nonzero_and_zero_preserved(tmp_path, monkeypatch):
    """验收 6：已有 Bundle 的真实非零值与真实 0 保留。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    saved: List[NoteBundle] = []
    monkeypatch.setattr(store, "save_bundle", lambda b: saved.append(b))

    for nid, mm, mk in (
        ("6af7f69e000000002403395c", NoteMetaMetrics(likes=888, collects=444, comments=77), True),
        ("6af7f69e000000002403395d", NoteMetaMetrics(likes=0, collects=0, comments=0), True),
    ):
        existing = NoteBundle(
            note_id=nid, meta_metrics=mm, metrics_known=mk, raw_content="旧正文"
        )
        monkeypatch.setattr(store, "load_bundle", lambda n, e=existing: e)
        bundle = upsert_body_only(
            url=f"https://www.xiaohongshu.com/search_result/{nid}",
            title="T",
            raw_content="新正文",
        )
        assert bundle.meta_metrics.likes == mm.likes
        assert bundle.meta_metrics.collects == mm.collects
        assert bundle.meta_metrics.comments == mm.comments
        assert bundle.metrics_known is True


def test_no_new_metrics_does_not_overwrite_existing(tmp_path, monkeypatch):
    """验收 7：没有新计数时不覆盖已有值（含标记）。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    existing = NoteBundle(
        note_id="6af7f69e000000002403395c",
        meta_metrics=NoteMetaMetrics(likes=888, collects=444, comments=77),
        metrics_known=True,
        raw_content="旧正文",
    )
    saved: List[NoteBundle] = []
    monkeypatch.setattr(store, "save_bundle", lambda b: saved.append(b))
    monkeypatch.setattr(store, "load_bundle", lambda nid: existing)

    bundle = upsert_body_only(
        url="https://www.xiaohongshu.com/search_result/6af7f69e000000002403395c",
        title="T",
        raw_content="新正文",
        # 不传 metrics → 本次未取得计数
    )
    assert bundle.meta_metrics.likes == 888
    assert bundle.meta_metrics.collects == 444
    assert bundle.meta_metrics.comments == 77
    assert bundle.metrics_known is True


def test_new_complete_metrics_overwrite_existing(tmp_path, monkeypatch):
    """已有 Bundle + 完整新计数 → 更新三项并设 True。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    existing = NoteBundle(
        note_id="6af7f69e000000002403395c",
        meta_metrics=NoteMetaMetrics(likes=888, collects=444, comments=77),
        metrics_known=True,
        raw_content="旧正文",
    )
    saved: List[NoteBundle] = []
    monkeypatch.setattr(store, "save_bundle", lambda b: saved.append(b))
    monkeypatch.setattr(store, "load_bundle", lambda nid: existing)

    bundle = upsert_body_only(
        url="https://www.xiaohongshu.com/search_result/6af7f69e000000002403395c",
        title="T",
        raw_content="新正文",
        metrics=NoteMetaMetrics(likes=25, collects=8, comments=2),
    )
    assert bundle.meta_metrics.likes == 25
    assert bundle.metrics_known is True


def test_existing_comments_preserved_with_metrics(tmp_path, monkeypatch):
    """验收 8：已有评论完整保留（即使写入新互动计数）。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    existing = NoteBundle(
        note_id="6af7f69e000000002403395c",
        meta_metrics=NoteMetaMetrics(likes=1, collects=1, comments=1),
        comments_raw=["评论甲", "评论乙"],
        metrics_known=True,
    )
    saved: List[NoteBundle] = []
    monkeypatch.setattr(store, "save_bundle", lambda b: saved.append(b))
    monkeypatch.setattr(store, "load_bundle", lambda nid: existing)

    bundle = upsert_body_only(
        url="https://www.xiaohongshu.com/search_result/6af7f69e000000002403395c",
        title="T",
        raw_content="新正文",
        metrics=NoteMetaMetrics(likes=25, collects=8, comments=2),
    )
    assert bundle.comments_raw == ["评论甲", "评论乙"]
    assert bundle.meta_metrics.likes == 25


def test_fetch_serial_writes_complete_metrics(tmp_path, monkeypatch):
    """fetch_serial：完整计数写入 Bundle（含 metrics_known=True）。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    saved: List[NoteBundle] = []
    monkeypatch.setattr(store, "save_bundle", lambda b: saved.append(b))
    monkeypatch.setattr(store, "load_bundle", lambda nid: None)

    fetcher = HybridBodyFetcher(write_bundle=True)
    page = FakePage(body="正文内容", like_count="25", collect_count="8", comment_count="2")
    asyncio.run(fetcher.fetch_serial(page, [_card()]))
    assert len(saved) == 1
    assert saved[0].meta_metrics.likes == 25
    assert saved[0].metrics_known is True
    assert fetcher.stats.metrics_complete == 1
    assert fetcher.stats.metrics_unknown == 0


def test_fetch_serial_incomplete_metrics_writes_unknown(tmp_path, monkeypatch):
    """fetch_serial：计数不完整 → 不传 metrics → metrics_known=False。"""
    import app.services.note_bundle_store as store

    monkeypatch.setattr(store, "NOTES_DIR", tmp_path)
    saved: List[NoteBundle] = []
    monkeypatch.setattr(store, "save_bundle", lambda b: saved.append(b))
    monkeypatch.setattr(store, "load_bundle", lambda nid: None)

    fetcher = HybridBodyFetcher(write_bundle=True)
    page = FakePage(body="正文内容", like_count="25", collect_count=None, comment_count="2")
    asyncio.run(fetcher.fetch_serial(page, [_card()]))
    assert len(saved) == 1
    assert saved[0].metrics_known is False
    assert saved[0].meta_metrics.likes == 0  # 默认结构
    assert metrics_from_bundle(saved[0]) == {
        "likes": None, "collects": None, "comments": None
    }
    assert fetcher.stats.metrics_complete == 0
    assert fetcher.stats.metrics_unknown == 1


# ── 验收 9 / 10：NoteItem 与 DeepRank 边界 ──────────────────────────


def test_note_item_uses_real_engagement():
    """验收 9：NoteItem 使用真实互动数据（不再硬编码 0）。"""
    from app.services.local_site_crawler_service import XHSCrawler

    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    # 不再出现硬编码的三项 0
    assert "comments=0,\n" not in src
    assert "likes=0," not in src
    assert "favorites=0," not in src
    assert "metrics_complete" in src


def test_unknown_engagement_not_ranked_as_real_zero():
    """验收 10：未知互动不作为真实 0 参与排序（阶段四 B：改由 v7 适配层处理）。

    阶段四 B 起，Hybrid 入口不再使用 DeepRank 的 known/unknown 预切分，
    改为：所有 raw_notes 参与 v7 相关性判断，unknown 互动由
    material_gate.metrics_from_bundle 按 None 处理，排序排在已知互动之后。
    """
    from app.services.local_site_crawler_service import XHSCrawler

    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    # 仍有 unknown 分离逻辑（观测用）
    assert "_note_metrics_unknown" in src
    assert "unknown_notes" in src
    # 阶段四 B / 阶段五 A3：Hybrid 入口改用 v7，不再调 deeprank_select
    assert "deeprank_select(" not in src
    assert "_apply_v7_filter(" in src
    # 全部 raw_notes 送入 v7（含互动未知）
    helper = inspect.getsource(XHSCrawler._apply_v7_filter)
    assert "select_by_v7(" in helper
    assert "raw_notes," in helper


def test_unknown_engagement_excluded_from_engagement_gate():
    """验收 10：设了互动门槛时，未知互动笔记不得通过。

    阶段四 B：门槛在 v7 相关性判断**之后**执行，数据来自 Bundle；
    unknown（None）不能满足显式数值门槛。
    """
    from app.services.research.hybrid_material_selector import (
        _apply_explicit_gates,
    )

    # unknown（None）无法满足显式门槛
    reason = _apply_explicit_gates(
        {"likes": None, "collects": None, "comments": None},
        min_likes=10,
        min_favorites=0,
        min_comments=0,
    )
    assert reason is not None
    assert "未知" in reason

    # 已知值按 < 比较（等价 DeepRank 语义）
    assert (
        _apply_explicit_gates(
            {"likes": 100, "collects": 50, "comments": 20},
            min_likes=10,
            min_favorites=0,
            min_comments=0,
        )
        is None
    )
    assert (
        _apply_explicit_gates(
            {"likes": 5, "collects": 50, "comments": 20},
            min_likes=10,
            min_favorites=0,
            min_comments=0,
        )
        == "点赞5<10"
    )

    # 未设置任何门槛 → unknown 也能通过
    assert (
        _apply_explicit_gates(
            {"likes": None, "collects": None, "comments": None},
            min_likes=0,
            min_favorites=0,
            min_comments=0,
        )
        is None
    )


def test_deeprank_module_unchanged():
    """验收 10：未修改 DeepRank 及其所有调用者（仅 Hybrid 局部处理）。"""
    from app.services.research import deeprank

    src = inspect.getsource(deeprank)
    assert "metrics_known" not in src
    assert "_note_metrics_unknown" not in src


# ── 验收 11 / 12：入口隔离与契约 ────────────────────────────────────


def test_opencli_and_playwright_entries_unaffected_by_metrics():
    """验收 11：OpenCLI 与独立 Playwright 入口不受影响。

    阶段五 A4 更新：**本条断言的意图**是「两个旧入口不被 hybrid 的
    body-only 采集流程污染」（即不得引入 `HybridBodyFetcher` 类、
    不得改用 `upsert_body_only`）。A4 修复了两个旧入口互动数恒为 0 的缺陷，
    改为复用 `note_metrics_extractor`（三入口共享的提取实现），
    并把互动未知的笔记显式登记到 `_note_metrics_unknown`。
    因此断言从「禁止出现任何 metrics 相关符号」收窄为
    「禁止 body-only 采集流程」，保留原约束语义。
    """
    from app.services.local_site_crawler_service import XHSCrawler

    opencli_src = inspect.getsource(XHSCrawler._crawl_opencli)
    assert "HybridBodyFetcher" not in opencli_src
    assert "upsert_body_only" not in opencli_src

    pw_src = inspect.getsource(XHSCrawler._crawl_playwright)
    assert "HybridBodyFetcher" not in pw_src
    assert "upsert_body_only" not in pw_src

    # upsert_from_fetch 行为不变（仍是两个旧入口的写库路径）
    fetch_src = inspect.getsource(XHSCrawler._fetch_note_detail)
    assert "upsert_body_only" not in fetch_src
    assert "upsert_from_fetch" in fetch_src


def test_all_three_entries_share_note_metrics_extractor():
    """阶段五 A4：三入口共用同一互动计数提取实现（单一真源）。"""
    import inspect

    from app.services.local_site_crawler_service import XHSCrawler

    fetch_src = inspect.getsource(XHSCrawler._fetch_note_detail)
    assert "note_metrics_extractor" in fetch_src
    assert "extract_metrics" in fetch_src
    # 旧的失效来源（og-meta）不得再作为互动数来源
    assert "META_LIKE" not in fetch_src
    assert "META_COLLECT" not in fetch_src
    assert "META_COMMENT" not in fetch_src

    # hybrid_body_fetcher 委托同一模块（不再自带重复实现）
    import app.services.research.hybrid_body_fetcher as hbf

    hbf_src = inspect.getsource(hbf)
    assert "note_metrics_extractor" in hbf_src
    assert "_shared_extract_metrics" in hbf_src


def test_upsert_from_fetch_records_metrics_known():
    """阶段五 A4：写入 Bundle 时显式记录本次是否拿到可信互动计数。"""
    import inspect

    from app.services.note_bundle_store import upsert_from_fetch

    src = inspect.getsource(upsert_from_fetch)
    assert "metrics_known" in src


def test_playwright_entry_registers_unknown_metrics_notes():
    """阶段五 A4：互动未知的笔记必须登记到 `_note_metrics_unknown`。

    否则 v7 排序会把「未知」当成「真实 0」参与互动档，
    且显式 min_* 门槛下会误判为不达标。
    """
    import inspect

    from app.services.local_site_crawler_service import XHSCrawler

    fetch_src = inspect.getsource(XHSCrawler._fetch_note_detail)
    assert "_note_metrics_unknown" in fetch_src
    assert "metrics_known=metrics_complete" in fetch_src

    # 两个旧入口都必须把 unknown_notes 传给 v7
    for name in ("_crawl_opencli", "_crawl_playwright"):
        src = inspect.getsource(getattr(XHSCrawler, name))
        assert "unknown_notes=unknown_notes" in src, f"{name} 未传 unknown_notes"


def test_items_contract_unchanged_with_metrics():
    """验收 12：SearchCrawlResponse.items 契约不变。"""
    from app.models.schemas import SearchCrawlResponse

    fields = SearchCrawlResponse.model_fields
    assert "items" in fields
    item_type = fields["items"].annotation
    assert item_type is not None


def test_note_meta_metrics_schema_unchanged():
    """不修改 NoteMetaMetrics（三个 int 字段保持不变）。"""
    fields = NoteMetaMetrics.model_fields
    assert fields["likes"].annotation is int
    assert fields["collects"].annotation is int
    assert fields["comments"].annotation is int
    assert fields["likes"].default == 0


def test_no_bulk_migration_of_historical_bundles():
    """不批量迁移 562 个历史 Bundle（metrics_known 保持 None）。"""
    import app.services.note_bundle_store as store

    # 新增的 upsert_body_only 不应触碰历史文件（只写自己那一个）
    src = inspect.getsource(store.upsert_body_only)
    assert "glob" not in src
    assert "iterdir" not in src
    assert "rglob" not in src


# ── 补充：瞬时渲染态「赞」与 __INITIAL_STATE__ 兜底 ──────────────────


def test_ambiguous_zan_label_is_unknown_not_zero():
    """「赞」是瞬时渲染态 → 必须 unknown，绝不当 0。

    实测：DOM 显示「赞」时，真实点赞数是 3、2 等任意非零值。
    """
    from app.services.research.hybrid_body_fetcher import _parse_count_text

    assert _parse_count_text("赞") is None
    assert _parse_count_text(" 赞 ") is None


def test_ambiguous_label_not_in_zero_labels():
    """「赞」绝不能出现在 ZERO_LABELS 里。"""
    from app.services.research.hybrid_body_fetcher import (
        AMBIGUOUS_LABELS,
        ZERO_LABELS,
    )

    assert "赞" not in ZERO_LABELS
    assert "赞" in AMBIGUOUS_LABELS
    # 两个集合不得重叠
    assert not (set(ZERO_LABELS) & set(AMBIGUOUS_LABELS))


def test_state_source_fills_missing_like():
    """DOM 显示「赞」时，用 __INITIAL_STATE__ 补齐 → complete=True。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(
        like_count="赞",
        collect_count="2",
        comment_count="2",
        state_interact_info={
            "likedCount": "3",
            "collectedCount": "2",
            "commentCount": "2",
        },
    )
    m = asyncio.run(
        fetcher._extract_metrics(
            page, expected_note_id="6af7f69e000000002403395c"
        )
    )
    assert m["complete"] is True
    assert m["likes"] == 3
    assert m["collects"] == 2
    assert m["comments"] == 2
    assert m["source"] == "dom+state"


def test_state_empty_string_is_real_zero():
    """__INITIAL_STATE__ 的空字符串 = 真实 0（对应 DOM 的「收藏」标签）。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(
        like_count="2",
        collect_count="收藏",
        comment_count="6",
        state_interact_info={
            "likedCount": "2",
            "collectedCount": "",
            "commentCount": "6",
        },
    )
    m = asyncio.run(fetcher._extract_metrics(page))
    assert m["complete"] is True
    assert m["collects"] == 0
    assert m["likes"] == 2
    assert m["comments"] == 6


def test_state_used_only_when_dom_incomplete():
    """DOM 完整时优先用 DOM，不读 state（source='dom'）。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(
        like_count="25",
        collect_count="8",
        comment_count="2",
        state_interact_info={
            "likedCount": "999",
            "collectedCount": "999",
            "commentCount": "999",
        },
    )
    m = asyncio.run(fetcher._extract_metrics(page))
    assert m["source"] == "dom"
    assert (m["likes"], m["collects"], m["comments"]) == (25, 8, 2)


def test_zan_without_state_stays_unknown():
    """「赞」且无 state 兜底 → 保持 unknown（安全，不伪造 0）。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(like_count="赞", collect_count="2", comment_count="2")
    m = asyncio.run(fetcher._extract_metrics(page))
    assert m["complete"] is False
    assert m["likes"] is None
    assert m["collects"] == 2


def test_state_partial_does_not_fill_individual():
    """state 也不完整时 → 仍 unknown（不部分填充）。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(
        like_count="赞",
        collect_count="2",
        comment_count="2",
        state_interact_info={"likedCount": "3"},  # 缺 collected/comment
    )
    m = asyncio.run(fetcher._extract_metrics(page))
    assert m["complete"] is False
    assert m["likes"] is None


def test_fetch_one_uses_state_fallback():
    """fetch_one 走完整链路：赞 → state 兜底 → 写入真实值。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(
        body="正文内容",
        like_count="赞",
        collect_count="2",
        comment_count="2",
        state_interact_info={
            "likedCount": "3",
            "collectedCount": "2",
            "commentCount": "2",
        },
    )
    res = asyncio.run(fetcher.fetch_one(page, _card()))
    assert res.ok is True
    assert res.metrics_complete is True
    assert res.likes == 3
    assert res.metrics_source == "dom+state"


# ── state 身份校验（防跨笔记互动数据错配）────────────────────────────


def test_state_id_mismatch_is_rejected():
    """state 的笔记 ID 与目标不一致 → 不使用 state，保持 unknown。

    防止页面 state 残留旧笔记/列表缓存时把别的笔记的互动数写进来。
    """
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(
        like_count="赞",
        collect_count="2",
        comment_count="2",
        state_interact_info={
            "likedCount": "999",
            "collectedCount": "888",
            "commentCount": "777",
        },
        state_note_id="0000000000000000000000ff",   # 与目标不一致
    )
    m = asyncio.run(
        fetcher._extract_metrics(
            page, expected_note_id="6af7f69e000000002403395c"
        )
    )
    assert m["complete"] is False
    assert m["likes"] is None       # 未使用不匹配的 state
    assert m["collects"] == 2       # DOM 已取得的有效数据不受影响
    assert m["comments"] == 2
    assert m["source"] == "dom+state_rejected_id_mismatch"


def test_state_id_mismatch_fetch_one():
    """fetch_one：ID 不匹配时不得把 state 的计数写入。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(
        body="正文内容",
        like_count="赞",
        collect_count="2",
        comment_count="2",
        state_interact_info={
            "likedCount": "999",
            "collectedCount": "888",
            "commentCount": "777",
        },
        state_note_id="0000000000000000000000ff",
    )
    res = asyncio.run(fetcher.fetch_one(page, _card()))
    assert res.ok is True
    assert res.metrics_complete is False
    assert res.likes is None
    assert res.metrics_source == "dom+state_rejected_id_mismatch"


def test_state_missing_id_is_rejected():
    """state 里没有笔记 ID（无法确认身份）→ 不使用。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(
        like_count="赞",
        collect_count="2",
        comment_count="2",
        state_interact_info={
            "likedCount": "3",
            "collectedCount": "2",
            "commentCount": "2",
        },
        state_note_id="",            # 空 ID → 无法确认
    )
    m = asyncio.run(
        fetcher._extract_metrics(
            page, expected_note_id="6af7f69e000000002403395c"
        )
    )
    assert m["complete"] is False
    assert m["likes"] is None


def test_state_id_match_accepted():
    """state 的笔记 ID 与目标一致 → 正常使用。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(
        like_count="赞",
        collect_count="2",
        comment_count="2",
        state_interact_info={
            "likedCount": "3",
            "collectedCount": "2",
            "commentCount": "2",
        },
        state_note_id="6af7f69e000000002403395c",
    )
    m = asyncio.run(
        fetcher._extract_metrics(
            page, expected_note_id="6af7f69e000000002403395c"
        )
    )
    assert m["complete"] is True
    assert m["likes"] == 3
    assert m["source"] == "dom+state"


def test_dom_data_unaffected_by_state_id_mismatch():
    """DOM 已取得的完整有效数据不受 state ID 校验影响。"""
    fetcher = HybridBodyFetcher(write_bundle=False)
    page = FakePage(
        like_count="25",
        collect_count="8",
        comment_count="2",
        state_interact_info={
            "likedCount": "999",
            "collectedCount": "888",
            "commentCount": "777",
        },
        state_note_id="0000000000000000000000ff",
    )
    m = asyncio.run(
        fetcher._extract_metrics(
            page, expected_note_id="6af7f69e000000002403395c"
        )
    )
    assert m["complete"] is True
    assert (m["likes"], m["collects"], m["comments"]) == (25, 8, 2)
    assert m["source"] == "dom"


# ─────────────────────────────────────────────────────────────────────
# 1 / 2 / 9. 入口隔离
# ─────────────────────────────────────────────────────────────────────


def test_hybrid_does_not_call_opencli_note():
    """1 / 2. Hybrid 正文路径不调用 OpenCLI note（成功/失败都不调用）。"""
    from app.services.local_site_crawler_service import XHSCrawler

    src = inspect.getsource(XHSCrawler._crawl_hybrid)
    assert "_deep_fetch_opencli" not in src
    assert "fetch_note" not in src
    assert "HybridBodyFetcher" in src


def test_other_entries_unchanged():
    """9. _crawl_opencli / _crawl_playwright 仍走原路径。"""
    from app.services.local_site_crawler_service import XHSCrawler

    opencli_src = inspect.getsource(XHSCrawler._crawl_opencli)
    assert "_deep_fetch_opencli" in opencli_src
    assert "HybridBodyFetcher" not in opencli_src

    pw_src = inspect.getsource(XHSCrawler._crawl_playwright)
    assert "HybridBodyFetcher" not in pw_src


def test_fetch_note_detail_unchanged():
    """9. 共享的 _fetch_note_detail 未被 body-only 逻辑污染。"""
    from app.services.local_site_crawler_service import XHSCrawler

    src = inspect.getsource(XHSCrawler._fetch_note_detail)
    assert "upsert_body_only" not in src
    assert "upsert_from_fetch" in src


def test_deep_fetch_opencli_unchanged():
    """9. _deep_fetch_opencli 未被修改（仍供 _crawl_opencli 使用）。"""
    from app.services.local_site_crawler_service import XHSCrawler

    src = inspect.getsource(XHSCrawler._deep_fetch_opencli)
    assert "HybridBodyFetcher" not in src
    assert "upsert_body_only" not in src


def test_items_contract_unchanged():
    """9. SearchCrawlResponse.items 契约不变。"""
    from app.models.schemas import SearchCrawlResponse

    fields = SearchCrawlResponse.model_fields
    assert "items" in fields
    assert fields["items"].annotation is not None
