# -*- coding: utf-8 -*-
"""洞察聊天上下文：新研究报告 `report_layer.json` 接管（stub 模型，无网络）。

## 为什么需要

2026-12-16 验收发现：报告页面与聊天入口读的是**新**报告，而聊天上下文
（状态块 + 上下文装配）仍读旧 `exploration_report` ⇒ 用户读到的结论与
聊天回答依据的结论**不是同一份**。

本文件锁住迁移后的契约：

1. 有有效 `report_run_id` ⇒ 能读到新报告并形成上下文。
2. 没有 `report_run_id` ⇒ 明确「没有报告」，**不**误读其他 run 或旧报告。
3. `report_run_id` 指向无效/缺失 run ⇒ 明确处理，**绝不 fallback**。
4. 追问只更新消息：不触发采集、A/B/C 分析或报告生成。
5. 状态块与上下文装配使用**同一份**报告。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict

import pytest
from langchain_core.runnables import RunnableLambda


class _StubLLM(RunnableLambda):
    """最小 stub：本身就是一个 Runnable（链式 `prompt | llm | parser` 要求可管道化）。"""

    def __init__(self, payload: str):
        from langchain_core.messages import AIMessage

        super().__init__(lambda _x: AIMessage(content=payload))
        self.payload = payload


_REPLY = (
    '{"assistant_reply":"按报告说。","need_supplement":false,'
    '"supplement_keywords":[],"supplement_reason":""}'
)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    from app.core.config import settings
    from app.services.research import run_store, session_store

    runs = tmp_path / "runs"
    sessions = tmp_path / "sessions"
    for d in (runs, sessions):
        d.mkdir()
    monkeypatch.setattr(run_store, "RUNS_DIR", runs)
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sessions)
    return {"runs": runs, "sessions": sessions}


def _write_report(run_id: str, *, summary: str = "卡点不在方法而在启动。") -> None:
    from app.services.research import run_store

    root = run_store.run_dir(run_id)
    root.mkdir(parents=True, exist_ok=True)
    (root / "report_layer.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "summary": summary,
                "sections": [
                    {
                        "title": "卡在哪里",
                        "themes": [
                            {
                                "title": "讨论与亲历者不在同一层",
                                "body": "讨论停在策略，亲历者卡在执行。",
                                "source_refs": {"a": ["A1"], "b": ["B1"], "c": ["C1"]},
                                "evidence_refs": ["n1#1"],
                            }
                        ],
                    }
                ],
                "open_questions": ["补采能否解决"],
                "limitations": ["样本偏热"],
                "layer_states": {"a": "ok", "b": "ok", "c": "ok"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _session(
    monkeypatch: pytest.MonkeyPatch,
    *,
    run_ids: list,
    report_run_id: str = "",
    legacy: bool = False,
) -> str:
    from app.services.research import session_store

    created = session_store.create_session(
        user_goal_raw="想了解独居青年的真实困扰", research_path="insight"
    )
    sid = created["research_session_id"]
    patch: Dict[str, Any] = {
        "research_brief": {
            "status": "ready",
            "subject": "独居",
            "task_goal": "了解困扰",
            "search_keywords": ["独居", "出租屋"],
        },
        "run_ids": list(run_ids),
        "active_run_id": run_ids[-1] if run_ids else "",
        "material_refs": {
            "run_ids": list(run_ids),
            "run_id": run_ids[-1] if run_ids else "",
            "note_ids": ["n1"],
        },
    }
    if report_run_id:
        patch["report_run_id"] = report_run_id
    if legacy:
        patch["exploration_report"] = {
            "findings": [{"finding_id": "ef_OLD", "title": "旧报告的结论"}],
            "scope": {"notes_used": 3, "distinct_authors": 2},
        }
    session_store.patch_session(sid, patch)
    return sid


def _patch_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.research import insight_chat_service

    monkeypatch.setattr(insight_chat_service, "_build_llm", lambda: _StubLLM(_REPLY))


def _contexts(sid: str) -> Dict[str, str]:
    """按聊天真实入口取出状态块与上下文装配结果。"""
    from app.services.research import insight_chat_service, session_store
    from app.services.research.insight_context import assemble_insight_context
    from app.services.research.insight_state_block import build_insight_state_block

    session = session_store.load_session(sid)
    captured: Dict[str, str] = {}
    orig = insight_chat_service.run_insight_chat

    def _spy(**kwargs):
        captured["state"] = build_insight_state_block(kwargs["session"])
        captured["ctx"] = assemble_insight_context(
            kwargs["session"], exclude_user_text=kwargs["user_message"]
        )
        return orig(**kwargs)

    insight_chat_service.run_insight_chat = _spy
    try:
        insight_chat_service.run_insight_chat(
            session=session, user_message="为什么卡在启动"
        )
    finally:
        insight_chat_service.run_insight_chat = orig
    return captured


# ── 1. 有有效归属 ⇒ 新报告进入上下文 ─────────────────────────────────


def test_valid_report_run_id_feeds_state_and_context(env, monkeypatch) -> None:
    _write_report("r1")
    sid = _session(monkeypatch, run_ids=["r1"], report_run_id="r1")
    _patch_llm(monkeypatch)

    got = _contexts(sid)
    # 状态块：章节 + 主题标题 + 正文（真正的研究发现，不只有摘要）
    assert "卡在哪里" in got["state"]
    assert "讨论与亲历者不在同一层" in got["state"]
    assert "讨论停在策略，亲历者卡在执行" in got["state"]
    assert "卡点不在方法而在启动" in got["state"]
    # 上下文：同一份报告的总览（不在上下文里重复整份报告）
    assert "卡点不在方法而在启动" in got["ctx"]
    assert "尚未产生洞察报告" not in got["ctx"]


# ── 2. 没有归属 ⇒ 明确「没有报告」，不误读 ───────────────────────────


def test_no_report_run_id_declares_missing(env, monkeypatch) -> None:
    _write_report("other")
    sid = _session(monkeypatch, run_ids=[], report_run_id="")
    _patch_llm(monkeypatch)

    got = _contexts(sid)
    assert "尚未产生洞察报告" in got["state"]
    assert "尚无可用研究报告" in got["ctx"]
    assert "卡在哪里" not in got["state"]
    assert "卡在哪里" not in got["ctx"]
    assert "卡点不在方法而在启动" not in got["ctx"]


def test_no_report_run_id_does_not_read_other_run(env, monkeypatch) -> None:
    """其他 run 的报告存在，但与本会话无关 ⇒ 不得读取。"""
    _write_report("foreign", summary="别人的报告结论")
    sid = _session(monkeypatch, run_ids=[], report_run_id="")
    _patch_llm(monkeypatch)

    got = _contexts(sid)
    assert "别人的报告结论" not in got["state"]
    assert "别人的报告结论" not in got["ctx"]


# ── 3. 无效归属 ⇒ 明确处理，绝不 fallback ────────────────────────────


def test_invalid_report_run_id_does_not_fallback_to_legacy(env, monkeypatch) -> None:
    """`report_run_id` 指向不存在的 run，且会话里有旧报告 ⇒ 仍不得回退。"""
    sid = _session(monkeypatch, run_ids=["r_missing"], report_run_id="r_missing", legacy=True)
    _patch_llm(monkeypatch)

    got = _contexts(sid)
    assert "尚未产生洞察报告" in got["state"]
    assert "旧报告的结论" not in got["state"]
    assert "旧报告的结论" not in got["ctx"]
    assert "ef_OLD" not in got["state"]


def test_legacy_report_alone_does_not_feed_chat(env, monkeypatch) -> None:
    """只有旧报告、没有任何 run ⇒ 聊天明确说没有新报告。"""
    sid = _session(monkeypatch, run_ids=[], legacy=True)
    _patch_llm(monkeypatch)

    got = _contexts(sid)
    assert "尚未产生洞察报告" in got["state"]
    assert "旧报告的结论" not in got["ctx"]


# ── 4. 追问不触发研究 ───────────────────────────────────────────────


def test_follow_up_does_not_trigger_research(env, monkeypatch) -> None:
    """追问只写消息：不采集、不跑 A/B/C、不生成报告。"""
    from app.services.research import (
        insight_research_service as svc,
        run_store,
        session_store,
    )

    _write_report("r1")
    sid = _session(monkeypatch, run_ids=["r1"], report_run_id="r1")
    _patch_llm(monkeypatch)

    calls: Dict[str, int] = {"crawl": 0, "a": 0, "b": 0, "c": 0, "report": 0}

    def _count(name: str):
        def _fn(*_a, **_kw):
            calls[name] += 1
            raise AssertionError(f"{name} 不应在追问时被调用")

        return _fn

    monkeypatch.setattr(svc, "run_insight_research", _count("crawl"))
    monkeypatch.setattr(svc, "_run_a_layer", _count("a"))
    monkeypatch.setattr(svc, "_run_b_layer", _count("b"))
    monkeypatch.setattr(svc, "_run_c_layer", _count("c"))
    monkeypatch.setattr(svc, "_run_report_layer", _count("report"))

    run_dir = run_store.run_dir("r1")
    before = {p.name: p.stat().st_mtime_ns for p in run_dir.iterdir() if p.is_file()}
    msgs_before = len(session_store.load_session(sid).get("messages") or [])

    from app.api import routes_research_session as routes

    asyncio.new_event_loop().run_until_complete(
        routes.insight_chat(sid, routes.InsightChatRequest(message="为什么卡在启动"))
    )

    rec = session_store.load_session(sid)
    assert len(rec.get("messages") or []) == msgs_before + 2  # user + assistant
    after = {p.name: p.stat().st_mtime_ns for p in run_dir.iterdir() if p.is_file()}
    assert after == before, "追问改动了 run 目录"
    assert all(v == 0 for v in calls.values())
    assert rec.get("report_run_id") == "r1"  # 归属不变


def test_long_theme_body_is_kept_in_full(env, monkeypatch) -> None:
    """⭐ 正文超过 200 字也必须完整保留（不机械截断）。

    结论成立的条件、反例与分歧常在正文后半部分 ⇒ 截断会让模型只见结论不见边界。
    """
    from app.services.research import run_store
    from app.services.research.insight_state_block import build_insight_state_block

    run_id = "r1"
    long_body = "开头。" + "，" + "中间论述" * 120 + "，最后是关键反例：也有相反的情况。"
    assert len(long_body) > 400
    root = run_store.run_dir(run_id)
    root.mkdir(parents=True, exist_ok=True)
    (root / "report_layer.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "summary": "总览。",
                "sections": [
                    {
                        "title": "章节",
                        "themes": [{"title": "主题", "body": long_body, "source_refs": {}, "evidence_refs": []}],
                    }
                ],
                "open_questions": [],
                "limitations": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    text = build_insight_state_block({"run_ids": [run_id], "report_run_id": run_id})
    assert long_body in text
    assert "最后是关键反例" in text


# ── 5. 状态块与上下文同源 ───────────────────────────────────────────


def test_state_block_and_context_share_same_run(env, monkeypatch) -> None:
    """两个 run 都有报告 ⇒ 状态块与上下文都必须用归属的那一份。"""
    _write_report("r1", summary="第一份报告的结论")
    _write_report("r2", summary="第二份报告的结论")
    sid = _session(monkeypatch, run_ids=["r1", "r2"], report_run_id="r1")
    _patch_llm(monkeypatch)

    got = _contexts(sid)
    for text in (got["state"], got["ctx"]):
        assert "第一份报告的结论" in text
        assert "第二份报告的结论" not in text
