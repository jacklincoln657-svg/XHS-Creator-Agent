# -*- coding: utf-8 -*-
"""S8 批次 5：审稿链路修复的**后端契约测试**。

## 为什么要有这一层

2026-12-01 走查发现：结果页「审稿过一遍」**恒显示「无变化」**。
三处根因之一在服务端：

> `POST /content/critic-revise` 的 `CriticReviseRequest` **没有** `strategy_reference` /
> `strategy_present` 字段，`routes_content.py` 也**没有**透传
> ⇒ `critic_and_revise(use_strategy=False)` ⇒ 走**旧版单段审稿 Prompt**
> ⇒ 判据变弱 ⇒ 修订不发生。

⚠️ **透传是纯代码路径，没有任何测试锁住** ——
以后有人改 `routes_content.py` 时很容易再次漏掉（这正是本次出问题的原因）。

## 本文件锁住什么

1. `CriticReviseRequest` **接受** `strategy_reference` / `strategy_present`（schema 层）
2. `POST /content/critic-revise` **真的**把它们透传给 `critic_and_revise`（路由层）
3. 不传时**不得**伪造策略感知（`strategy_present` 保持 False）
4. 其余既有入参**不得**因本次修复而丢失

## 边界

- ⚠️ **不发真实 LLM 请求**（`critic_and_revise` 被 monkeypatch 掉）
- ⚠️ **不跑真实采集**
- ⚠️ **不依赖运行中的服务**（用 `TestClient`）
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def client():
    """FastAPI TestClient（不发真实 LLM —— critic 被 stub）。"""
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


@pytest.fixture
def captured_critic(monkeypatch):
    """把 `routes_content.critic_and_revise` 换成记录器，返回记录字典。"""
    import app.api.routes_content as routes_content

    captured: Dict[str, Any] = {"kwargs": None, "calls": 0}

    def _fake_critic_and_revise(**kwargs):
        captured["calls"] += 1
        captured["kwargs"] = dict(kwargs)
        # 返回一个最小可用的 `CriticReviseResponse` 骨架
        return {
            "draft_a": {"title": "T", "body": "A"},
            "draft_b": {"title": "T", "body": "B"},
            "critic": {"overall": "revise", "summary": "s", "issues": []},
            "revise": {
                "change_summary": "c",
                "accepted_issue_quotes": [],
                "rejected_issue_quotes": [],
            },
            "revised": True,
            "changed": True,
            "adopted_ready": True,
            "review_status": "REVISED",
            "review_contract": None,
            "completeness": None,
        }

    monkeypatch.setattr(routes_content, "critic_and_revise", _fake_critic_and_revise)
    return captured


BASE_BODY = {
    "draft_title": "被短视频里的「林怼怼」骗了这么多年",
    "draft_body": "刷多了黛玉怼人合集，差点忘了她本来是什么样。",
    "topic": "为黛玉正名：敏感是清醒不是作",
    "audience": "大学生女性",
    "tone": "真实分享",
}


# ── 1. schema 层：字段存在且可传 ──────────────────────────────────────


def test_request_schema_accepts_strategy_fields():
    """`CriticReviseRequest` 必须接受这两个字段（否则前端传了会被 Pydantic 丢弃）。"""
    from app.models.schemas import CriticReviseRequest

    req = CriticReviseRequest(
        **BASE_BODY,
        strategy_reference="【表达策略】…",
        strategy_present=True,
    )
    assert req.strategy_reference == "【表达策略】…"
    assert req.strategy_present is True


def test_request_schema_defaults_to_no_strategy():
    """不传时必须保持「无策略感知」——不得默认为 True（否则老调用方行为会突变）。"""
    from app.models.schemas import CriticReviseRequest

    req = CriticReviseRequest(**BASE_BODY)
    assert req.strategy_reference == ""
    assert req.strategy_present is False


# ── 2. 路由层：真的透传 ────────────────────────────────────────────────


def test_endpoint_forwards_strategy_reference(client, captured_critic):
    """🔴 核心回归：`strategy_reference` / `strategy_present` 必须到达 `critic_and_revise`。"""
    resp = client.post(
        "/content/critic-revise",
        json={
            **BASE_BODY,
            "strategy_reference": "【Direct 表达策略（成文必须遵守）】\n- 文体 genre：分析",
            "strategy_present": True,
        },
    )
    assert resp.status_code == 200, resp.text
    assert captured_critic["calls"] == 1
    kwargs = captured_critic["kwargs"]
    assert kwargs["strategy_reference"] == "【Direct 表达策略（成文必须遵守）】\n- 文体 genre：分析"
    assert kwargs["strategy_present"] is True


def test_endpoint_forwards_strategy_present_false(client, captured_critic):
    """不传策略 ⇒ `strategy_present` 必须是 False（不得伪造策略感知）。"""
    resp = client.post("/content/critic-revise", json=dict(BASE_BODY))
    assert resp.status_code == 200, resp.text
    kwargs = captured_critic["kwargs"]
    assert kwargs["strategy_present"] is False
    assert kwargs["strategy_reference"] == ""


def test_endpoint_still_forwards_other_inputs(client, captured_critic):
    """⚠️ 加字段不得**挤掉**既有入参（这是最容易在补字段时犯的错）。"""
    resp = client.post(
        "/content/critic-revise",
        json={
            **BASE_BODY,
            "research_subject": "为黛玉正名：敏感是清醒不是作",
            "task_goal": "面向小红书读者做一篇林黛玉的人物分析笔记",
            "content_angle": "从被网红人设带偏切入，用原著细节翻案",
            "audience_insights": "【内容材料】- [内容] 笔记引述陈晓旭2006年北大演讲…",
            "writing_constraints": "",
            "aligned_intent_context": "",
        },
    )
    assert resp.status_code == 200, resp.text
    kwargs = captured_critic["kwargs"]
    assert kwargs["research_subject"] == "为黛玉正名：敏感是清醒不是作"
    assert kwargs["task_goal"] == "面向小红书读者做一篇林黛玉的人物分析笔记"
    assert kwargs["content_angle"] == "从被网红人设带偏切入，用原著细节翻案"
    assert "陈晓旭" in kwargs["audience_insights"]
    assert kwargs["writing_constraints"] == ""
    assert kwargs["aligned_intent_context"] == ""


def test_endpoint_rejects_empty_draft(client, captured_critic):
    """既有硬门槛不得被破坏（标题正文都空 ⇒ 400，且不得调 critic）。"""
    resp = client.post(
        "/content/critic-revise",
        json={"draft_title": "", "draft_body": "", "strategy_present": True},
    )
    assert resp.status_code == 400
    assert captured_critic["calls"] == 0


def test_response_shape_unchanged(client, captured_critic):
    """响应结构不得因新增入参而改变（前端 `renderCriticBox` 依赖它）。"""
    resp = client.post(
        "/content/critic-revise",
        json={**BASE_BODY, "strategy_reference": "S", "strategy_present": True},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    for key in (
        "draft_a",
        "draft_b",
        "critic",
        "revise",
        "revised",
        "changed",
        "adopted_ready",
        "review_status",
    ):
        assert key in data, f"响应缺少 {key}"
    assert data["draft_a"]["body"] == "A"
    assert data["draft_b"]["body"] == "B"
