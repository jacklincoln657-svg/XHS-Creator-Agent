# -*- coding: utf-8 -*-
"""S8 批次 1 端到端（受控数据）：Material Chat 的 Prompt **实际渲染结果**里带上了研究状态。

⚠️ 用 fake LLM 捕获**渲染后的 Prompt 文本**，**不调真实模型**。
⚠️ 这是**受控数据契约测试**，不是真人 E2E。
"""
from __future__ import annotations

import json
from pathlib import Path

import app.services.research.material_chat_service as mcs
from app.services.research.material_chat_service import run_material_chat
from app.services.research.research_state_block import build_research_state_block

SESSION_DIR = Path("data/raw/research_sessions")
SAN_NING_ID = "53fed4b09ee846d184de42a4cc9b07af"


def _install(monkeypatch, calls: list):
    """返回捕获列表：str 项 = 渲染后的 Prompt 文本，tuple 项 = digest 实参。"""
    from langchain_core.runnables import RunnableLambda

    def _fake_llm(payload):
        text = payload.to_string() if hasattr(payload, "to_string") else str(payload)
        calls.append(text)
        return json.dumps(
            {
                "assistant_reply": "好的，我看一下这些材料。",
                "intent_pack_patch": None,
                "need_supplement_crawl": False,
                "suggested_supplement_query": None,
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(mcs, "_build_llm", lambda: RunnableLambda(_fake_llm))

    def _fake_digest(**kwargs):
        from app.services.research.material_chat_service import ThoughtDigest

        calls.append(("digest", kwargs))
        return ThoughtDigest(user_point="用户这轮问了什么")

    monkeypatch.setattr(mcs, "run_thought_digest", _fake_digest)
    return calls


def _load(sid: str) -> dict:
    p = SESSION_DIR / f"{sid}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _prompt_texts(calls) -> list:
    return [c for c in calls if isinstance(c, str)]


def test_e2e_real_session_with_findings_reaches_prompt(monkeypatch):
    """有 research_topics 的真实会话 ⇒ 渲染后的 Prompt 必须含 Findings 与正反证据计数。

    ⚠️ **2026-12-03 加固**：旧实现用 `glob` 取**第一个**含反面证据的会话，
    却断言硬编码的「反面证据 1 条」
    ⇒ glob 顺序一变（真实数据里有 1 条的，也有 2 条的）就假失败。
    ⇒ 现在**自选**反面证据恰为 1 条的会话，并按**实际条数**断言。
    """
    target = None
    expected_counter = 0
    expected_support = 0
    for p in sorted(SESSION_DIR.glob("*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        rt = data.get("research_topics")
        if not (rt and rt.get("findings")):
            continue
        counter = sum(len(f.get("counter_evidence") or []) for f in rt["findings"])
        support = sum(len(f.get("supporting_evidence") or []) for f in rt["findings"])
        if counter == 1:
            target = data
            expected_counter = counter
            expected_support = support
            break
    assert target is not None, "需要一个含反面证据的真实会话"

    calls: list = []
    _install(monkeypatch, calls)

    run_material_chat(session=target, user_message="这个研究到底得出了什么结论？")

    texts = _prompt_texts(calls)
    assert texts, "应至少捕获到一次 Prompt 渲染"

    main = texts[-1]
    assert "【当前研究状态】" in main
    assert "已形成研究发现" in main
    assert "支持证据" in main
    assert "反面证据" in main
    # ⚠️ 按**实际条数**断言（不再硬编码 "1 条"）
    assert f"反面证据 {expected_counter} 条" in main
    assert f"支持证据 {expected_support} 条" in main

    digest_calls = [c for c in calls if isinstance(c, tuple) and c[0] == "digest"]
    assert digest_calls
    assert digest_calls[-1][1].get("research_state")


def test_e2e_san_ning_without_findings_reaches_prompt(monkeypatch):
    """《萨宁》会话（无 research_topics）⇒ 渲染后的 Prompt 必须**显式说没有**。"""
    sess = _load(SAN_NING_ID)
    assert sess.get("material_refs", {}).get("note_ids"), "应有采集材料"

    calls: list = []
    _install(monkeypatch, calls)

    run_material_chat(session=sess, user_message="研究得怎么样了？")

    main = _prompt_texts(calls)[-1]
    assert "尚未产生研究发现" in main
    assert "不是" in main and "研究结论" in main
    assert "已形成研究发现" not in main


def test_e2e_state_block_matches_prompt_payload(monkeypatch):
    """Prompt 里的研究状态必须与状态块构造器**完全一致**（同一来源）。"""
    sess = _load(SAN_NING_ID)
    calls: list = []
    _install(monkeypatch, calls)

    run_material_chat(session=sess, user_message="随便说说")

    main = _prompt_texts(calls)[-1]
    assert build_research_state_block(sess) in main


def test_e2e_no_placeholder_left_unfilled(monkeypatch):
    """{research_state} 不得以字面量形式漏进 Prompt。"""
    sess = _load(SAN_NING_ID)
    calls: list = []
    _install(monkeypatch, calls)

    run_material_chat(session=sess, user_message="测试")

    for text in _prompt_texts(calls):
        assert "{research_state}" not in text
        assert "{materials_block}" not in text
        assert "{thought_digest}" not in text


def test_e2e_label_block_also_carries_research_state(monkeypatch):
    """conversation_context（标签块）里也必须含研究状态计数。"""
    sess = _load(SAN_NING_ID)
    calls: list = []
    _install(monkeypatch, calls)

    run_material_chat(session=sess, user_message="随便说说")

    main = _prompt_texts(calls)[-1]
    assert "研究状态：尚无研究发现" in main
