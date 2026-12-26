# -*- coding: utf-8 -*-
"""阶段六 A6-9 定向回归：三项修复的单元测试（不跑全量）。

覆盖：
1. **docstring 修正** —— `_is_blank` / `has_real_body` 的**实际语义**被固定下来
   （纯标签**不算** blank / **算**有正文），防止文档与实现再次漂移。
2. **v7 reason/evidence 落盘** —— `per_note_elapsed_ms` 每条都带 reason/evidence/error。
3. **title 被正文顶替的防御** —— `sanitize_title` + 两条写入路径（upsert_from_fetch /
   upsert_body_only）不再把正文写进 title；且**不破坏**「本次标题为空则沿用旧标题」的兜底。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pytest

from app.models.schemas import NoteBundle, NoteItem, NoteMetaMetrics, ResearchBrief
from app.services.note_bundle_store import has_real_body, sanitize_title
from app.services.research.material_gate import _is_blank


# ── 夹具 ──────────────────────────────────────────────────────────────────


def _brief() -> ResearchBrief:
    return ResearchBrief.model_validate({
        "status": "ready",
        "assistant_reply": "好的，开始搜集素材。",
        "subject": "测试主题",
        "task_goal": "研究测试主题的具体内容",
        "creation_goal": "写一篇测试主题的笔记",
        "content_angle": "关系变化",
        "aliases": ["别名A"],
        "search_keywords": ["测试主题"],
    })


def _note(url: str, *, title: str = "标题", content: str = "正文内容") -> NoteItem:
    return NoteItem(
        title=title,
        content=content,
        author="作者",
        comments=0,
        likes=0,
        favorites=0,
        tags=[],
        publish_time=None,
        url=url,
        content_type="图文",
        keyword_used="kw",
    )


@pytest.fixture(autouse=True)
def _isolate_bundle_dir(tmp_path, monkeypatch):
    """把 Bundle 落盘隔离到临时目录，避免污染真实数据。"""
    import app.services.note_bundle_store as nbs
    import app.services.research.hybrid_material_selector as hms

    d = tmp_path / "notes"
    d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(nbs, "NOTES_DIR", d)
    monkeypatch.setattr(nbs, "note_path",
                        lambda nid: d / f"{nid}.json")
    monkeypatch.setattr(hms, "load_bundle", nbs.load_bundle)
    yield


# ── 1. docstring 语义固化 ───────────────────────────────────────────────


class TestIsBlankSemantics:
    """`material_gate._is_blank` 的真实语义（曾被 docstring 写错）。"""

    def test_empty_is_blank(self):
        assert _is_blank("") is True

    def test_whitespace_only_is_blank(self):
        assert _is_blank("   \n\t\r  ") is True

    def test_tag_only_is_not_blank(self):
        """纯标签**不是** blank → 照常送 LLM 判断（不是 incomplete）。"""
        assert _is_blank("#龙珠 #卡卡罗特") is False

    def test_tag_only_with_emoji_is_not_blank(self):
        assert _is_blank("#龙珠#壁纸🔥") is False

    def test_real_text_is_not_blank(self):
        assert _is_blank("这是一段真实的正文内容") is False


class TestHasRealBodySemantics:
    """`note_bundle_store.has_real_body` 的真实语义。"""

    @staticmethod
    def _b(title: str = "", body: str = "") -> NoteBundle:
        return NoteBundle(
            note_id="nid_under_test_0001",
            title=title,
            raw_content=body,
            meta_metrics=NoteMetaMetrics(),
        )

    def test_empty_body_is_no_real_body(self):
        assert has_real_body(self._b(title="标题", body="")) is False

    def test_whitespace_body_is_no_real_body(self):
        assert has_real_body(self._b(title="标题", body="  \n ")) is False

    def test_tag_only_body_IS_real_body(self):
        """纯标签正文**算**有正文（内容极少但存在）→ 会被复用，不重复采集。"""
        assert has_real_body(self._b(title="标题", body="#龙珠 #卡卡罗特")) is True

    def test_body_equals_title_is_not_real_body(self):
        """标题兜底（body == title）→ 不算真实正文。"""
        assert has_real_body(self._b(title="正文兜底", body="正文兜底")) is False


# ── 2. sanitize_title：剔除被正文顶替的假标题 ───────────────────────────


class TestSanitizeTitle:
    def test_empty_title_stays_empty(self):
        assert sanitize_title("", "正文") == ""

    def test_normal_title_preserved(self):
        assert sanitize_title("贝吉塔的三次蜕变", "正文内容") == "贝吉塔的三次蜕变"

    def test_title_equal_to_body_is_dropped(self):
        """采集侧 title 落到正文首行 → 与正文完全相同 → 视为假标题，置空。"""
        t = "#龙珠 #卡贝 #空贝 #悟贝 就这个卡贝爽"
        assert sanitize_title(t, t) == ""

    def test_title_equal_to_body_after_sanitize_is_dropped(self):
        """清洗后相同也要丢弃（正文含 HTML 标签时）。"""
        assert sanitize_title("<p>同一段</p>", "<p>同一段</p>") == ""

    def test_title_is_prefix_of_body_is_kept(self):
        """真标题 + 正文重复开头 → 合法，保留。"""
        assert sanitize_title("标题", "标题\n正文继续") == "标题"

    def test_title_with_empty_body_kept(self):
        assert sanitize_title("标题", "") == "标题"

    def test_different_title_and_body_kept(self):
        assert sanitize_title("真标题", "完全不同的正文") == "真标题"

    def test_html_entity_in_title_not_unescaped(self):
        """标题里的 ``&amp;`` 是字面内容 → **不得**被反转义成 ``&``。"""
        t = "悟饭 &amp; 小林战斗力暴露"
        assert sanitize_title(t, "完全不同的正文") == t

    def test_quotes_entity_in_title_not_unescaped(self):
        t = "官方点赞95后新人&quot;四无婚礼&quot;，人齐就开席"
        assert sanitize_title(t, "别处") == t

    def test_title_equal_to_body_with_html_entity_dropped(self):
        """正文与标题都含实体 → 仍应识别为假标题并清空。"""
        t = "悟空&amp;琪琪"
        assert sanitize_title(t, t) == ""

    def test_whitespace_normalized_equality_dropped(self):
        """仅空白差异 → 仍视为相同 → 清空。"""
        assert sanitize_title("标题 正文", "标题\n正文") == ""


# ── 3. 写入路径：title 不再被正文顶替 + 保留旧标题兜底 ─────────────────


class TestUpsertTitleSanitization:
    def test_upsert_from_fetch_drops_body_like_title(self):
        from app.services.note_bundle_store import upsert_from_fetch, load_bundle

        t = "#龙珠 #卡贝 #空贝 #悟贝 就这个卡贝爽"
        upsert_from_fetch(
            url="https://www.xiaohongshu.com/explore/nidtitle000000000001",
            title=t,
            raw_content=t,
            likes=1, collects=1, comments_count=1,
        )
        b = load_bundle("nidtitle000000000001")
        assert b is not None
        assert b.title == "", "title 与正文完全相同 → 应被清空"

    def test_upsert_body_only_drops_body_like_title(self):
        from app.services.note_bundle_store import upsert_body_only, load_bundle

        t = "#龙珠 #卡贝 就这个卡贝爽"
        upsert_body_only(
            url="https://www.xiaohongshu.com/explore/nidtitle000000000002",
            title=t,
            raw_content=t,
        )
        b = load_bundle("nidtitle000000000002")
        assert b is not None
        assert b.title == "", "title 与正文完全相同 → 应被清空"

    def test_upsert_keeps_existing_title_when_new_title_empty(self):
        """本次标题为空 → 应沿用旧标题（不得被 sanitize 误清空）。"""
        from app.services.note_bundle_store import (
            load_bundle, upsert_body_only, upsert_from_fetch,
        )

        upsert_from_fetch(
            url="https://www.xiaohongshu.com/explore/nidtitle000000000003",
            title="真标题",
            raw_content="第一版正文",
            likes=1, collects=1, comments_count=1,
        )
        upsert_body_only(
            url="https://www.xiaohongshu.com/explore/nidtitle000000000003",
            title="",
            raw_content="第二版正文",
        )
        b = load_bundle("nidtitle000000000003")
        assert b is not None
        assert b.title == "真标题", "本次标题为空时应沿用旧标题"
        assert b.raw_content == "第二版正文"


# ── 4. v7 reason/evidence 落盘 ──────────────────────────────────────────


class TestV7ReasonPersistence:
    """`per_note_elapsed_ms` 必须带 reason / evidence / error。"""

    def test_per_note_contains_reason_and_evidence(self):
        from app.services.note_bundle_store import save_bundle
        from app.services.research.hybrid_material_selector import select_by_v7

        url = "https://www.xiaohongshu.com/explore/nidreason00000000001"
        nid = "nidreason00000000001"
        save_bundle(NoteBundle(
            note_id=nid,
            title="硬核科普！贝吉塔的三次蜕变",
            url=url,
            raw_content="贝吉塔的一生，完美诠释了人必须要经历的三次长大。",
            meta_metrics=NoteMetaMetrics(likes=100, collects=50, comments=10),
            metrics_known=True,
        ))
        note = _note(url, title="硬核科普！贝吉塔的三次蜕变",
                     content="贝吉塔的一生，完美诠释了人必须要经历的三次长大。")

        def _invoke(vars_):
            return {
                "status": "ok",
                "direction_level": "medium",
                "reason": "标题与正文均提供了具体的关系分析内容",
                "evidence": "标题：贝吉塔的三次蜕变；正文：……三次长大",
            }

        sel = select_by_v7([note], brief=_brief(), invoke_fn=_invoke)
        rows = sel.observation.to_dict()["per_note_elapsed_ms"]
        assert rows, "per_note_elapsed_ms 不应为空"
        for r in rows:
            assert "reason" in r, "per_note 缺 reason"
            assert "evidence" in r, "per_note 缺 evidence"
            assert "error" in r, "per_note 缺 error"
        assert rows[0]["reason"], "reason 不应为空"
        assert rows[0]["evidence"], "evidence 不应为空"

    def test_failed_eval_keeps_error(self):
        from app.services.note_bundle_store import save_bundle
        from app.services.research.hybrid_material_selector import select_by_v7

        url = "https://www.xiaohongshu.com/explore/nidreason00000000002"
        nid = "nidreason00000000002"
        save_bundle(NoteBundle(
            note_id=nid, title="标题", url=url, raw_content="正文内容",
            meta_metrics=NoteMetaMetrics(likes=1, collects=1, comments=1),
            metrics_known=True,
        ))
        note = _note(url)

        def _boom(vars_):
            raise RuntimeError("llm down")

        sel = select_by_v7([note], brief=_brief(), invoke_fn=_boom)
        rows = sel.observation.to_dict()["per_note_elapsed_ms"]
        assert rows
        assert rows[0]["status"] == "failed"
        assert rows[0]["error"], "failed 时 error 不应为空"
