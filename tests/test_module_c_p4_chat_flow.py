# -*- coding: utf-8 -*-
"""模块 C · P4：洞察聊天端到端流程测试（stub-LLM，无真实 LLM / 无网络）。

## 为什么需要

`insight-chat` 端点串联了**路径守卫 → 消息落盘 → LLM → 落盘 → 响应**，
其中任一环节写错字段都会造成**跨路径污染**（洞察会话里出现创作字段）。

⇒ 用 stub-LLM 跑完整条链路，断言：
- 响应**不含**创作字段
- 会话里**没有**被写入创作字段
- 洞察报告**能被读进**状态块（Agent 看得见自己的发现）
"""

import asyncio

import pytest
from langchain_core.runnables import RunnableLambda


class _StubLLM(RunnableLambda):
    """最小 stub：**本身就是一个 Runnable**（链式 `prompt | llm | parser` 要求可管道化）。"""

    def __init__(self, payload: str):
        from langchain_core.messages import AIMessage

        super().__init__(lambda _x: AIMessage(content=payload))
        self.payload = payload


@pytest.fixture()
def insight_session(monkeypatch):
    from app.services.research import session_store

    created = session_store.create_session(
        user_goal_raw="想了解独居青年的真实困扰", research_path="insight"
    )
    yield created["research_session_id"]


def _patch_llm(monkeypatch, payload: str):
    from app.services.research import insight_chat_service

    monkeypatch.setattr(
        insight_chat_service, "_build_llm", lambda: _StubLLM(payload)
    )


def test_insight_chat_roundtrip(monkeypatch, insight_session):
    """⭐ 一轮洞察对话走通，且**不产生**任何创作字段。"""
    from app.api import routes_research_session as routes
    from app.services.research import session_store

    _patch_llm(
        monkeypatch,
        '{"assistant_reply":"我先按独居青年的居住体验摸一轮。",'
        '"need_supplement":false,"supplement_keywords":[],'
        '"supplement_reason":""}',
    )

    res = asyncio.new_event_loop().run_until_complete(
        routes.insight_chat(
            insight_session, routes.InsightChatRequest(message="隔音是不是主要问题")
        )
    )

    assert res.assistant_reply == "我先按独居青年的居住体验摸一轮。"
    # ⛔ 响应无创作字段
    assert not hasattr(res, "intent_pack")
    assert not hasattr(res, "selected_opportunity")

    rec = session_store.load_session(insight_session)
    # ⛔ 会话里没有被写入创作字段
    assert not rec.get("intent_pack")
    assert not rec.get("selected_opportunity")
    assert not rec.get("research_findings_selection")
    assert not rec.get("research_supplement")

    # ⭐ 用户消息 + 助手消息都落盘了
    roles = [m.get("role") for m in (rec.get("messages") or [])]
    assert "user" in roles
    assert "assistant" in roles


def test_insight_chat_reads_report_layer(monkeypatch, insight_session, tmp_path):
    """⭐ Agent 必须**看得见**自己的洞察报告（否则追问时会凭空回答）。

    ⚠️ 报告来源是**新研究报告** `report_layer.json`（不是旧 `exploration_report`）。
    """
    import json as _json

    from app.api import routes_research_session as routes
    from app.services.research import run_store, session_store

    monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path / "runs")
    run_dir = tmp_path / "runs" / "r1"
    run_dir.mkdir(parents=True)
    (run_dir / "report_layer.json").write_text(
        _json.dumps(
            {
                "run_id": "r1",
                "summary": "卡点不在方法而在启动。",
                "sections": [
                    {
                        "title": "居住体验",
                        "themes": [
                            {
                                "title": "隔音差是首要困扰",
                                "body": "隔音被反复提及。",
                                "source_refs": {"a": ["A1"], "b": ["B1"], "c": []},
                                "evidence_refs": [],
                            }
                        ],
                    }
                ],
                "open_questions": [],
                "limitations": [],
                "layer_states": {"a": "ok", "b": "ok", "c": "ok"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    session_store.patch_session(
        insight_session,
        {
            "run_ids": ["r1"],
            "active_run_id": "r1",
            "material_refs": {"run_ids": ["r1"], "run_id": "r1", "note_ids": ["n1"]},
            "report_run_id": "r1",
        },
    )

    captured = {}

    def _capture(*_a, **_kw):
        return _StubLLM(
            '{"assistant_reply":"隔音确实是首要困扰。",'
            '"need_supplement":false,"supplement_keywords":[],'
            '"supplement_reason":""}'
        )

    from app.services.research import insight_chat_service

    orig = insight_chat_service.run_insight_chat

    def _spy(**kwargs):
        from app.services.research.insight_context import assemble_insight_context
        from app.services.research.insight_state_block import (
            build_insight_state_block,
        )

        captured["state"] = build_insight_state_block(kwargs["session"])
        captured["ctx"] = assemble_insight_context(
            kwargs["session"], exclude_user_text="为什么是隔音"
        )
        return orig(**kwargs)

    monkeypatch.setattr(insight_chat_service, "run_insight_chat", _spy)
    monkeypatch.setattr(insight_chat_service, "_build_llm", _capture)

    asyncio.new_event_loop().run_until_complete(
        routes.insight_chat(
            insight_session, routes.InsightChatRequest(message="为什么是隔音")
        )
    )

    state = captured["state"]
    assert "隔音差是首要困扰" in state
    assert "隔音被反复提及" in state
    assert "居住体验" in state
    # ⭐ 状态块与上下文装配读同一份报告（上下文里出现同一份报告的总览）
    assert "卡点不在方法而在启动" in captured["ctx"]
    assert "尚未产生洞察报告" not in captured["ctx"]


def test_insight_chat_does_not_write_pending_supplement(monkeypatch, insight_session):
    """⭐ 需要补采时 ⇒ **不落盘** pending 状态（模块 C · P4 · A6）。

    ⚠️ 补采执行链路**尚不存在**（全仓无消费方）⇒ 落盘 `status="pending"`
        会让用户以为「补采已提交」，而实际上**无人执行**。

    ⇒ 本轮：**隐藏按钮**（前端）+ **不写** `insight_supplement`（后端）。
    ⚠️ `need_supplement` / `supplement_keywords` 仍**如实返回** ——
        Agent 可以在回复正文里说明「还缺什么」（纯信息，不落任务）。
    """
    from app.api import routes_research_session as routes
    from app.services.research import session_store

    _patch_llm(
        monkeypatch,
        '{"assistant_reply":"隔音这块还想再补一轮。",'
        '"need_supplement":true,"supplement_keywords":["隔音"],'
        '"supplement_reason":"样本里隔音讨论偏少"}',
    )

    res = asyncio.new_event_loop().run_until_complete(
        routes.insight_chat(
            insight_session,
            routes.InsightChatRequest(message="隔音方面还想再看看「隔音」"),
        )
    )

    # ✅ 建议仍如实返回（信息层）
    assert res.need_supplement is True
    assert "隔音" in (res.supplement_keywords or [])

    rec = session_store.load_session(insight_session)
    # ⛔ **不落盘** pending 任务状态
    assert not rec.get("insight_supplement")
    # ⛔ 创作侧补采字段**没被碰**
    assert not rec.get("research_supplement")
    # ✅ 助手回复仍落盘
    roles = [m.get("role") for m in (rec.get("messages") or [])]
    assert "assistant" in roles


def test_creation_session_is_rejected(monkeypatch):
    """⭐ 创作会话调洞察对话 ⇒ **422**。"""
    from fastapi import HTTPException

    from app.api import routes_research_session as routes
    from app.services.research import session_store

    created = session_store.create_session(
        user_goal_raw="创作任务", research_path="creation"
    )
    sid = created["research_session_id"]
    with pytest.raises(HTTPException) as exc:
        asyncio.new_event_loop().run_until_complete(
            routes.insight_chat(sid, routes.InsightChatRequest(message="你好"))
        )
    assert exc.value.status_code == 422
