# -*- coding: utf-8 -*-
"""S8 走查修正：材料正文读取回退 + 「保留」复选框尺寸。

## 两个独立缺陷

### 缺陷 1：材料点开读不到正文（后端）

`NoteBundle` 是**采集层的原件存档**，`run.result.items` 是**研究层的入选快照**。
两者都可能缺失。实测：`scripts/_ab_walkthrough_session.py` 造的走查 Session
只写 run result、**从不写 Bundle** ⇒ 20 篇材料全部点不开（404「读不到正文」）。

⇒ 修正：`list_note_index` / `read_note_detail` 在 Bundle 缺失时
**回退到本 Session 自己的 run result**；两边都没有才如实 404。

⚠️ 回退**只在本 Session 的 run** 内找 —— 绝不借用别的任务/run 的材料。
⚠️ run result 的 `content` 就是采集时的**完整正文**（未截断），
   所以回退读到的是真实原文，不是摘要。

### 缺陷 2：「保留」复选框被拉成横条（前端 CSS）

全局 `textarea, input { width: 100%; ... }` **没有排除 checkbox / radio**
⇒ 复选框被拉成 23.9px 宽的横条 ⇒「保留」两字挤成两行 ⇒ chip 高 46px（应为 ~28px）。
实测同一规则还把页面上另外两个复选框拉成 325px / 129px 宽。

⇒ 修正：输入框样式排除 checkbox/radio，并单独给回原生尺寸。

## 纪律

⚠️ **只断言可观察行为**，不绑定实现细节。
⚠️ **不为了让测试通过而修改生产代码** —— 本文件**只读**生产代码。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.services.research import handoff_store, session_store
from app.services.research.run_store import (
    create_run_record,
    new_run_id,
    save_result,
)

# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture()
def api_root(tmp_path, monkeypatch):
    """把会话 / 交接 / run / note 存储指向临时目录，并给出真实 TestClient。"""
    sdir = tmp_path / "research_sessions"
    hdir = tmp_path / "creation_handoffs"
    rdir = tmp_path / "research_runs"
    ndir = tmp_path / "notes"
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", rdir)
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", ndir)

    from app.main import app

    return {"client": TestClient(app), "sessions": sdir, "handoffs": hdir}


def _ready_brief() -> dict:
    return {
        "status": "ready",
        "subject": "走查题材",
        "domain": "域",
        "task_goal": "任务目标",
        "content_angle": "",
        "search_keywords": ["k1"],
        "confidence": "medium",
        "creation_goal": "写一篇稿子",
    }


def _make_run_with_notes(n: int = 3) -> tuple[str, list[str], list[dict]]:
    """建一个 run，run result 里存 n 篇笔记（**不写 Bundle**）。"""
    rid = new_run_id()
    create_run_record(run_id=rid, request_payload={}, research_brief=_ready_brief())
    note_ids = [f"{i:024x}" for i in range(n)]
    items = [
        {
            "title": f"笔记{i}",
            "content": f"这是第 {i} 篇笔记的完整正文。" * 5,
            "author": f"作者{i}",
            "likes": 10 + i,
            "favorites": 2 + i,
            "comments": 7 + i,
            "tags": [],
            "url": f"https://www.xiaohongshu.com/explore/{nid}",
        }
        for i, nid in enumerate(note_ids)
    ]
    save_result(
        rid,
        {"target_count": n, "count": n, "used_keywords": [], "items": items},
    )
    return rid, note_ids, items


def _seed_session(*, note_ids: list[str], run_id: str, sid: str | None = None) -> str:
    """**直接写磁盘**（绕过 Pydantic），造出与真实走查一致的 Session。"""
    sid = sid or ("b" * 32)
    rec = {
        "research_session_id": sid,
        "user_goal_raw": "走查会话",
        "stage": "materials_ready",
        "messages": [],
        "research_brief": _ready_brief(),
        "material_refs": {
            "run_id": run_id,
            "run_ids": [run_id],
            "note_ids": list(note_ids),
            "notes": [
                {
                    "note_id": nid,
                    "crawl_phase": "exploratory",
                    "selected_for_writing": True,
                    "run_id": run_id,
                }
                for nid in note_ids
            ],
        },
    }
    session_store.save_session(rec)
    return sid


# ── 缺陷 1：材料正文读取回退 ───────────────────────────────────────────────


class TestNoteDetailRunResultFallback:
    """Bundle 缺失时回退到本 Session 的 run result。"""

    def test_detail_returns_body_when_bundle_missing(self, api_root):
        """Bundle 缺失 ⇒ 仍能读到正文（来自本 Session 的 run result）。"""
        client = api_root["client"]
        rid, note_ids, items = _make_run_with_notes()
        sid = _seed_session(note_ids=note_ids, run_id=rid)

        r = client.get(f"/research-sessions/{sid}/notes/{note_ids[0]}")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["has_body"] is True
        assert d["body"] == items[0]["content"], "必须返回完整正文，不得截断"
        assert d["title"] == items[0]["title"]
        assert d["author"] == items[0]["author"]

    def test_detail_returns_full_body_not_excerpt(self, api_root):
        """正文不得被截断（走查里点开必须看到全文）。"""
        client = api_root["client"]
        rid, note_ids, items = _make_run_with_notes()
        sid = _seed_session(note_ids=note_ids, run_id=rid)

        r = client.get(f"/research-sessions/{sid}/notes/{note_ids[1]}")
        assert r.status_code == 200, r.text
        assert len(r.json()["body"]) == len(items[1]["content"])

    def test_index_marks_items_available(self, api_root):
        """索引项必须标 available（否则前端知道「读不到」）。"""
        client = api_root["client"]
        rid, note_ids, _ = _make_run_with_notes()
        sid = _seed_session(note_ids=note_ids, run_id=rid)

        r = client.get(f"/research-sessions/{sid}/notes")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["count"] == len(note_ids)
        for item in body["items"]:
            assert item["available"] is True
            assert item["has_body"] is True
            assert item["body_length"] > 0

    def test_index_keeps_title_and_metrics(self, api_root):
        """回退时仍要给出标题 / 作者 / 互动数（索引的用处）。"""
        client = api_root["client"]
        rid, note_ids, items = _make_run_with_notes()
        sid = _seed_session(note_ids=note_ids, run_id=rid)

        r = client.get(f"/research-sessions/{sid}/notes")
        first = r.json()["items"][0]
        assert first["title"] == items[0]["title"]
        assert first["author"] == items[0]["author"]
        assert first["metrics"]["likes"] == items[0]["likes"]
        assert first["url"] == items[0]["url"]

    def test_no_comments_is_disclosed_honestly(self, api_root):
        """回退来源**没有评论** ⇒ 必须如实说明，不得假装有评论。"""
        client = api_root["client"]
        rid, note_ids, _ = _make_run_with_notes()
        sid = _seed_session(note_ids=note_ids, run_id=rid)

        r = client.get(f"/research-sessions/{sid}/notes/{note_ids[0]}")
        d = r.json()
        assert d["comments"] == []
        assert d["comments_state"] == "none"
        assert d["comments_collected"] == 0
        assert "没有获取到评论原文" in d["comments_note"]

    def test_fallback_discloses_source(self, api_root):
        """回退时必须标明来源（不得冒充原始存档）。"""
        client = api_root["client"]
        rid, note_ids, _ = _make_run_with_notes()
        sid = _seed_session(note_ids=note_ids, run_id=rid)

        r = client.get(f"/research-sessions/{sid}/notes/{note_ids[0]}")
        assert r.json()["capabilities"]["source"] == "run_result"

    def test_missing_everywhere_still_404(self, api_root):
        """Bundle 与 run result 都没有 ⇒ 如实 404（不得伪造内容）。"""
        client = api_root["client"]
        rid, note_ids, _ = _make_run_with_notes()
        # 指向一个不存在的 run ⇒ 没有任何可回退的来源
        sid = _seed_session(note_ids=note_ids, run_id="f" * 32)

        r = client.get(f"/research-sessions/{sid}/notes/{note_ids[0]}")
        assert r.status_code == 404, r.text

    def test_does_not_borrow_other_session_material(self, api_root):
        """⚠️ **绝不借用别的 Session 的材料**（与 handoff 的既有约束一致）。"""
        client = api_root["client"]
        rid_a, note_ids_a, items_a = _make_run_with_notes()
        sid_a = _seed_session(note_ids=note_ids_a, run_id=rid_a, sid="c" * 32)

        # 另一个 Session 的 run（**内容不同**，便于分辨来源）
        rid_b, note_ids_b, _ = _make_run_with_notes()
        save_result(
            rid_b,
            {
                "target_count": len(note_ids_b),
                "count": len(note_ids_b),
                "used_keywords": [],
                "items": [
                    {
                        "title": "别的会话的材料",
                        "content": "这是**别的会话**的正文，不该被借用。",
                        "author": "别人",
                        "likes": 0,
                        "favorites": 0,
                        "comments": 0,
                        "tags": [],
                        "url": f"https://www.xiaohongshu.com/explore/{note_ids_b[0]}",
                    }
                ],
            },
        )
        # 让 sid_a 的 run_ids 额外包含 rid_b（但 rid_b 的 note_id 不在 sid_a 的材料集合里）
        rec = session_store.load_session(sid_a) or {}
        rec["material_refs"]["run_ids"] = [rid_a, rid_b]
        session_store.save_session(rec)

        r = client.get(f"/research-sessions/{sid_a}/notes/{note_ids_a[0]}")
        assert r.status_code == 200, r.text
        # sid_a 自己的 run 也在 run_ids 里 ⇒ 必须回退到**自己**的内容
        assert r.json()["body"] == items_a[0]["content"]
        assert "别的会话" not in r.json()["body"]

    def test_note_outside_session_still_404(self, api_root):
        """归属校验不变：非本 Session 材料一律 404。"""
        client = api_root["client"]
        rid, note_ids, _ = _make_run_with_notes()
        sid = _seed_session(note_ids=note_ids, run_id=rid)

        r = client.get(f"/research-sessions/{sid}/notes/{'9' * 24}")
        assert r.status_code == 404, r.text


# ── 缺陷 2：「保留」复选框尺寸（前端 CSS）────────────────────────────────


class TestKeepCheckboxCss:
    """全局输入框样式**必须排除** checkbox / radio。"""

    @staticmethod
    def _html() -> str:
        here = Path(__file__).resolve().parents[1]
        return (here / "static" / "topic_research.html").read_text(encoding="utf-8")

    def test_input_rule_excludes_checkbox(self):
        """`width:100%` 的那条规则不得命中 checkbox / radio。"""
        html = self._html()
        import re

        for m in re.finditer(r"([^{}]*)\{([^}]*width:\s*100%[^}]*)\}", html):
            selector = m.group(1).strip()
            if "input" not in selector:
                continue
            assert ":not([type=\"checkbox\"])" in selector or (
                "input:not(" in selector
            ), f"命中 input 的 width:100% 规则必须排除 checkbox：{selector!r}"

    def test_checkbox_has_native_size_reset(self):
        """必须给 checkbox 单独一条「回到原生尺寸」的规则。"""
        html = self._html()
        assert 'input[type="checkbox"]' in html, "必须有 checkbox 专用尺寸规则"
        assert "width: auto" in html, "checkbox 必须回到 width:auto"

    def test_keep_label_never_wraps(self):
        """「保留」两字必须在同一行（nowrap 兜底）。"""
        html = self._html()
        assert ".s6-keep-label" in html
        idx = html.find(".s6-keep-label")
        block = html[idx : idx + 200]
        assert "white-space: nowrap" in block, ".s6-keep-label 必须加 white-space:nowrap"
