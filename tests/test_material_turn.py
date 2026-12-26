# -*- coding: utf-8 -*-
from pathlib import Path

from app.services.research.conversation_memory import assemble_conversation_context
from app.services.research.material_turn import infer_material_turn_kind, pack_is_locked


LOCKED = {
    "intent_pack": {
        "confirmed_title": "《小小梦魇 2》：暗黑童话氛围向的冷门优质解谜",
        "confirmed_angle": "氛围+解谜",
    }
}


def test_six_acceptance_routes():
    assert infer_material_turn_kind(LOCKED, "具体方向是什么样的") == "commit"
    assert infer_material_turn_kind(LOCKED, "这篇为什么值得写") == "commit"
    assert infer_material_turn_kind(LOCKED, "给我对照表") == "evidence"
    assert (
        infer_material_turn_kind(LOCKED, "结合第二篇笔记的评论，再具体化一下方向")
        == "evidence"
    )
    assert infer_material_turn_kind({}, "具体方向是什么") == "discuss"
    assert infer_material_turn_kind(LOCKED, "别给我表格，直接说这篇到底写什么") == "commit"


def test_commit_when_asking_specific_direction():
    assert infer_material_turn_kind(LOCKED, "那我们具体的方向是什么样的呢") == "commit"
    assert infer_material_turn_kind(LOCKED, "这篇往哪个方向写") == "commit"


def test_evidence_wins_over_commit():
    assert infer_material_turn_kind(LOCKED, "按风格分类并给对照表") == "evidence"
    assert infer_material_turn_kind(LOCKED, "样本里哪些笔记能用") == "evidence"


def test_direction_question_beats_table_wording():
    assert (
        infer_material_turn_kind(LOCKED, "具体方向是什么样的，对照表也看一眼")
        == "commit"
    )


def test_unlocked_direction_question_is_discuss():
    assert infer_material_turn_kind({}, "这篇往哪个方向写") == "discuss"


def test_pack_is_locked():
    assert pack_is_locked(LOCKED) is True
    assert pack_is_locked({}) is False


def test_commit_reply_drops_pasted_table():
    from app.services.research.material_chat_service import tighten_spoken_reply

    raw = (
        "**《小小梦魇 2》：暗黑童话氛围向解谜**\n\n"
        "就写这一款的氛围和解谜门槛。\n\n"
        "| 游戏 | 风格 |\n|---|---|\n| 小小梦魇 2 | 主推 |\n"
        "点名保留的篇目我会记进意向。"
    )
    out = tighten_spoken_reply(raw, "commit")
    assert "小小梦魇 2" in out
    assert "| 游戏 |" not in out


def test_commit_prompt_same_slots_no_new_vars():
    text = Path("app/prompts/material_chat_commit_prompt.txt").read_text(encoding="utf-8")
    for slot in (
        "{brief_summary}",
        "{conversation_context}",
        "{materials_block}",
        "{user_message}",
        "{next_move_hint}",
        "{thought_digest}",
        "{format_instructions}",
    ):
        assert slot in text
    assert "{user_memory}" not in text


def test_format_thought_digest_is_internal_scratchpad():
    from app.services.research.material_chat_service import (
        ThoughtDigest,
        format_thought_digest,
    )

    text = format_thought_digest(
        ThoughtDigest(
            user_point="这篇到底往哪写",
            holds=["样本里只有小小梦魇 2 的结局情绪"],
            thin="冷门度没有交叉口碑",
            say_one_thing="就围着这一部的压迫感写，别铺成冷门清单",
            do_not_say=["叙事向", "点下方按钮"],
        )
    )
    assert "这轮要答：这篇到底往哪写" in text
    assert "站得住：样本里只有小小梦魇 2 的结局情绪" in text
    assert "还薄：冷门度没有交叉口碑" in text
    assert "先说这句：就围着这一部的压迫感写" in text
    assert "别念：叙事向、点下方按钮" in text


def test_thought_digest_fallback_without_llm(monkeypatch):
    from app.services.research import material_chat_service as mcs

    def _boom():
        raise RuntimeError("no llm")

    monkeypatch.setattr(mcs, "_build_llm", _boom)
    d = mcs.run_thought_digest(
        kind="commit",
        user_message="具体方向是什么样的",
        brief_summary="",
        conversation_context="",
        materials_block="",
    )
    assert "具体方向" in d.user_point
    assert d.holds == []


def test_speak_prompts_require_digest_slot():
    discuss = Path("app/prompts/material_chat_prompt.txt").read_text(encoding="utf-8")
    digest = Path("app/prompts/material_chat_digest_prompt.txt").read_text(encoding="utf-8")
    assert "{thought_digest}" in discuss
    assert "禁止把本段原文贴给用户" in discuss
    assert "不要写给用户看的回复" in digest
    assert "{turn_kind}" in digest


def test_commit_context_clips_previous_dump():
    table = "| 游戏 | 风格 |\n| 小小梦魇 2 | 主推 |\n" + ("对照表行。" * 80)
    ctx = assemble_conversation_context(
        {
            **LOCKED,
            "messages": [
                {
                    "role": "user",
                    "content": "这篇往哪个方向写",
                    "kind": "chat",
                    "action": "material_chat",
                },
                {
                    "role": "assistant",
                    "content": table,
                    "kind": "chat",
                    "action": "material_chat",
                },
            ],
        },
        exclude_user_text="那我们具体的方向是什么样的呢",
        assistant_policy="all_clip",
    )
    assert "这篇往哪个方向写" in ctx
    assert "对照表行。" * 80 not in ctx
    assert "题材：《小小梦魇 2》" in ctx


def test_decision_summary_keeps_constraints_and_limits():
    from app.services.research.conversation_memory import build_tag_block

    block = build_tag_block(
        {
            "intent_pack": {
                "confirmed_title": "《小小梦魇 2》：暗黑童话氛围向的冷门优质解谜",
                "confirmed_angle": "氛围+解谜",
                "writing_constraints": "不要硬说它冷门",
            },
            "research_brief": {
                "audience_hint": "喜欢解谜的玩家",
                "task_goal": "写一篇氛围向推荐",
            },
            "material_refs": {"note_ids": ["a", "b", "c"]},
            "limitations": ["主推作品在样本里只有一句带过"],
        }
    )
    assert "不要硬说它冷门" in block
    assert "喜欢解谜的玩家" in block
    assert "参考笔记约 3 条" in block
    assert "主推作品在样本里只有一句带过" in block
