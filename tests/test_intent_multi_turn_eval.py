"""
多轮澄清 / 门禁回归评测。

默认：确定性 Schema + Mock 单元测试（不耗 Token，CI 必过）。
可选：RUN_LIVE_INTENT_EVAL=1 时真实调用 resolve_research_brief_for_crawl。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.models.schemas import ResearchBrief, SearchCrawlRequest
from app.services.intent_analyzer import (
    RetrievalGateError,
    assert_brief_allows_retrieval,
    brief_allows_retrieval,
    compose_intent_query,
    resolve_research_brief_for_crawl,
)
from app.services.research.run_executor import ClarificationRequired as ExecClarify


# ── 场景夹具：user_query + conversation_context ─────────────────────────────

SCENARIO_A_VAGUE = {
    "id": "A_vague_first_turn",
    "user_query": "帮我写篇小红书",
    "conversation_context": "",
    "expect_status": "needs_clarification",
}

SCENARIO_B_READY = {
    "id": "B_concrete_after_clarify",
    "user_query": "主要是针对油痘肌大学生的平价水乳测评",
    "conversation_context": (
        "用户：帮我写篇小红书\n"
        "助手：你更想写护肤、职场还是探店？也可以说具体人群和品类。\n"
        "用户：主要是针对油痘肌大学生的平价水乳测评"
    ),
    "expect_status": "ready",
}

SCENARIO_C_META = {
    "id": "C_meta_memory",
    "user_query": "你能帮我干嘛？你有记忆吗？",
    "conversation_context": "",
    "expect_status": "needs_clarification",
}

SCENARIO_D_EXCLUDE_ON_CLARIFY = {
    "id": "D_exclude_forbidden_on_clarify",
}

SCENARIO_E_READY_MISSING_REPLY = {
    "id": "E_ready_backfill_assistant_reply",
}


def _mock_brief_for_scenario(scenario: Dict[str, Any]) -> ResearchBrief:
    sid = scenario["id"]
    if sid.startswith("A") or sid.startswith("C"):
        return ResearchBrief(
            status="needs_clarification",
            assistant_reply="可以呀，你想写哪一类？比如护肤测评、职场吐槽，还是探店打卡？",
            clarifying_question="可以呀，你想写哪一类？比如护肤测评、职场吐槽，还是探店打卡？",
        )
    if sid.startswith("B"):
        return ResearchBrief(
            status="ready",
            assistant_reply="明白，按油痘肌大学生平价水乳测评来找参考。确认后就可以开始找笔记。",
            subject="油痘肌大学生平价水乳测评",
            domain="美妆护肤",
            task_goal="搜集平价水乳测评向参考素材与切入角度",
            content_angle="平价/油痘肌/大学生",
            search_keywords=["油痘肌 水乳", "平价 水乳 测评", "学生党 护肤"],
        )
    raise AssertionError(f"no mock for {sid}")


# ── 确定性：Schema / compose / Mock resolve ─────────────────────────────────


def test_scenario_d_exclude_terms_rejected_on_clarification():
    """场景 D：澄清态带 exclude_terms → validator 拦截。"""
    with pytest.raises(ValidationError):
        ResearchBrief(
            status="needs_clarification",
            assistant_reply="你指哪一类护肤？",
            clarifying_question="你指哪一类护肤？",
            exclude_terms=["医美"],
        )


def test_scenario_e_ready_backfills_assistant_reply():
    """场景 E：ready 漏填 assistant_reply → 校验器兜底非空口语。"""
    brief = ResearchBrief(
        status="ready",
        subject="油痘肌平价水乳",
        domain="美妆",
        task_goal="找测评参考",
        search_keywords=["油痘肌 水乳 测评"],
        assistant_reply="",
    )
    assert (brief.assistant_reply or "").strip()
    assert "水乳" in brief.assistant_reply or "找参考" in brief.assistant_reply
    assert brief_allows_retrieval(brief)


def test_scenario_a_mock_resolve_needs_clarification():
    """场景 A：极度宽泛 → needs_clarification 且 assistant_reply 非空。"""
    sc = SCENARIO_A_VAGUE
    mock = _mock_brief_for_scenario(sc)

    def _fake_analyze(q, **kwargs):
        assert "帮我写篇小红书" in q
        return mock

    req = SearchCrawlRequest(
        user_query=sc["user_query"],
        conversation_context=sc["conversation_context"] or None,
        target_count=10,
    )
    with patch(
        "app.services.intent_analyzer.analyze_intent",
        side_effect=_fake_analyze,
    ):
        brief, composed = resolve_research_brief_for_crawl(req)
    assert brief.status == "needs_clarification"
    assert (brief.assistant_reply or "").strip()
    assert not brief_allows_retrieval(brief)
    with pytest.raises(RetrievalGateError):
        assert_brief_allows_retrieval(brief)
    # 主路径不脏拼 clarification
    assert "用户补充澄清" not in composed


def test_scenario_b_mock_resolve_ready_with_keywords():
    """场景 B：上下文已补具体品类 → ready + keywords。"""
    sc = SCENARIO_B_READY
    mock = _mock_brief_for_scenario(sc)
    req = SearchCrawlRequest(
        user_query=sc["user_query"],
        conversation_context=sc["conversation_context"],
        target_count=10,
    )
    with patch(
        "app.services.intent_analyzer.analyze_intent",
        return_value=mock,
    ):
        brief, composed = resolve_research_brief_for_crawl(req)
    assert brief.status == "ready"
    assert brief.search_keywords
    assert (brief.assistant_reply or "").strip()
    assert brief_allows_retrieval(brief)
    assert composed == sc["user_query"]


def test_scenario_c_meta_no_dirty_compose_or_exclude():
    """场景 C：元问题 → clarify；compose 无脏拼接；无 exclude。"""
    sc = SCENARIO_C_META
    mock = _mock_brief_for_scenario(sc)
    assert not mock.exclude_terms
    req = SearchCrawlRequest(
        user_query=sc["user_query"],
        clarification=None,
        conversation_context=None,
        target_count=10,
    )
    with patch(
        "app.services.intent_analyzer.analyze_intent",
        return_value=mock,
    ):
        brief, composed = resolve_research_brief_for_crawl(req)
    assert brief.status == "needs_clarification"
    assert (brief.assistant_reply or "").strip()
    assert composed == sc["user_query"]
    assert "用户补充澄清" not in composed
    # 旧兼容路径：元问题 + 题材补充时才丢弃元问题首轮
    composed2 = compose_intent_query("你能做什么", "我想做动漫题材")
    assert composed2 == "我想做动漫题材"
    assert "用户补充澄清" not in composed2


def test_clarification_required_before_preview_disk(
    tmp_path, monkeypatch
):
    """澄清轮抛 ClarificationRequired，create_preview_record 不得被调用。"""
    from app.services.research import run_executor as re

    sc = SCENARIO_A_VAGUE
    mock = _mock_brief_for_scenario(sc)
    called = {"preview": 0}

    def boom(*a, **k):
        called["preview"] += 1
        raise AssertionError("should not create preview on clarify")

    monkeypatch.setattr(
        "app.services.intent_analyzer.analyze_intent",
        lambda *a, **k: mock,
    )
    monkeypatch.setattr(
        "app.services.research.preview_store.create_preview_record",
        boom,
    )
    req = SearchCrawlRequest(user_query=sc["user_query"], target_count=10)
    with pytest.raises(ExecClarify):
        re.create_research_preview(req)
    assert called["preview"] == 0


# ── 可选真实 LLM ───────────────────────────────────────────────────────────

_LIVE = os.environ.get("RUN_LIVE_INTENT_EVAL", "").strip() == "1"


@pytest.mark.skipif(not _LIVE, reason="set RUN_LIVE_INTENT_EVAL=1 for live LLM eval")
@pytest.mark.parametrize(
    "scenario",
    [SCENARIO_A_VAGUE, SCENARIO_B_READY, SCENARIO_C_META],
    ids=lambda s: s["id"],
)
def test_live_resolve_multi_turn(scenario: Dict[str, Any]):
    req = SearchCrawlRequest(
        user_query=scenario["user_query"],
        conversation_context=scenario.get("conversation_context") or None,
        target_count=10,
    )
    brief, _composed = resolve_research_brief_for_crawl(req)
    assert brief.status == scenario["expect_status"]
    reply = (brief.assistant_reply or "").strip()
    assert reply, "assistant_reply must be non-empty"
    stiff = ("search_keywords", "task_goal", "subject=", "status=")
    assert not any(tok in reply for tok in stiff), f"stiff field names in reply: {reply!r}"
    if scenario["expect_status"] == "ready":
        assert brief.search_keywords
        assert brief_allows_retrieval(brief)
    else:
        assert not brief_allows_retrieval(brief)
