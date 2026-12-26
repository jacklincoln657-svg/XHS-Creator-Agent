# -*- coding: utf-8 -*-
"""对话记忆组装：用户原话不丢、暗桩不进、超限只砍旧助手。"""
from __future__ import annotations

from pathlib import Path

from app.services.research.conversation_memory import (
    CONTEXT_CHAR_LIMIT,
    assemble_conversation_context,
    clip_assistant,
)


def _u(text, action="material_chat", kind="chat"):
    return {"role": "user", "content": text, "action": action, "kind": kind}


def _a(text, action="material_chat", kind="chat"):
    return {"role": "assistant", "content": text, "action": action, "kind": kind}


def test_prompt_has_no_user_memory_placeholder():
    text = Path("app/prompts/material_chat_prompt.txt").read_text(encoding="utf-8")
    assert "{user_memory}" not in text
    assert "{locked_intent}" not in text
    assert "{conversation_context}" in text
    assert "{thought_digest}" in text


def test_first_user_line_survives_stakes_and_long_replies():
    long_a = "1）Moonlight Pale\n" + ("分析。" * 200)
    session = {
        "intent_pack": {
            "confirmed_title": "《小小梦魇 2》：暗黑童话氛围向的冷门优质解谜",
            "confirmed_angle": "氛围+解谜",
            "targeted_keywords": ["小小梦魇2"],
        },
        "messages": [
            _u("这次以小小梦魇 2为题材吧"),
            _a(long_a),
            {
                "role": "user",
                "content": "选择方向：Moonlight Pale 期待清单",
                "action": "select_opportunity",
                "kind": "action",
            },
            {
                "role": "assistant",
                "content": "开始找参考笔记了",
                "action": "start_run",
                "kind": "status",
            },
            {
                "role": "assistant",
                "content": "定向素材找好了",
                "action": "run_done_targeted",
                "kind": "status",
            },
            _u("我们不先聊一下你要做什么方向的吗"),
            _a("对，先把方向聊清楚。" + ("三类总表。" * 80)),
        ],
    }
    ctx = assemble_conversation_context(
        session, exclude_user_text="这篇具体往哪个方向写"
    )
    assert "这次以小小梦魇 2为题材吧" in ctx
    assert "Moonlight Pale 期待清单" not in ctx
    assert "开始找参考笔记了" not in ctx
    assert "[已采集参考笔记]" in ctx
    assert "以时间更晚的用户原话为准" in ctx
    assert "题材：《小小梦魇 2》" in ctx
    # 最近助手全文应还在清单锚点
    assert "1）Moonlight Pale" in ctx or "先把方向聊清楚" in ctx


def test_older_assistant_clipped_recent_full():
    old = "OLDHEAD" + ("x" * 400) + "OLDTAIL"
    recent = "RECENT_FULL_MARKER " + ("y" * 50)
    session = {
        "messages": [
            _u("第一句用户"),
            _a(old),
            _u("第二句用户"),
            _a(recent),
            _u("第三句用户"),
            _a(recent),
            _u("第四句用户"),
            _a(recent),
        ]
    }
    ctx = assemble_conversation_context(session, exclude_user_text="本轮")
    assert "1. 第一句用户" in ctx
    assert "OLDHEAD" in ctx
    assert "OLDTAIL" in ctx
    assert ("x" * 400) not in ctx
    assert ctx.count("RECENT_FULL_MARKER") == 3


def test_overflow_never_drops_user_lines():
    blob = "助" * 1800
    msgs = []
    for i in range(6):
        msgs.append(_u(f"用户句-{i}-小小梦魇2"))
        msgs.append(_a(blob + str(i)))
    ctx = assemble_conversation_context(
        {"messages": msgs},
        exclude_user_text="当前",
        max_chars=5000,
    )
    assert len(ctx) <= CONTEXT_CHAR_LIMIT
    for i in range(6):
        assert f"用户句-{i}-小小梦魇2" in ctx
    assert "【用户历次原话全集（防遗忘）】" in ctx


def test_retraction_keeps_both_user_lines():
    ctx = assemble_conversation_context(
        {
            "messages": [
                _u("这次以小小梦魇 2为题材吧"),
                _a("好，就写小小梦魇 2"),
                _u("不写小小梦魇2了，改写双人成行"),
                _a("改成双人成行"),
            ]
        }
    )
    assert "小小梦魇 2为题材吧" in ctx
    assert "改写双人成行" in ctx
    assert "以时间更晚的用户原话为准" in ctx


def test_clip_assistant_helper():
    s = "A" * 250 + "MID" + "B" * 100
    out = clip_assistant(s, head=250, tail=100)
    assert out.startswith("A" * 250)
    assert out.endswith("B" * 100)
    assert "MID" not in out
    assert "…" in out
