# -*- coding: utf-8 -*-
"""摸底研讨 → Intent Pack → 证据筛选 → Writer 意向块（无 LLM / 无爬）。"""
from __future__ import annotations

from app.models.schemas import AgentRunRequest, IntentPack
from app.services.research.handoff_store import (
    merge_material_refs,
    writing_note_ids_from_refs,
)
from app.services.research.material_chat_service import (
    apply_kept_notes_to_refs,
    intent_pack_to_selected_opportunity,
    merge_intent_pack,
)
from app.services.writing_intent import (
    format_intent_pack_block,
    format_task_context,
    merge_writing_context_blocks,
)


def test_format_intent_pack_block_is_high_priority_text():
    block = format_intent_pack_block(
        {
            "confirmed_title": "叙事氛围向游戏分享",
            "confirmed_angle": "少清单、多场面",
            "writing_constraints": "不要打分表",
            "kept_sample_note_ids": ["n1", "n2"],
            "targeted_keywords": ["氛围游戏", "叙事向"],
        }
    )
    assert "【用户已确认的创作方向】" in block
    assert "用户最终确认的创作承诺" not in block
    assert "以本块为准" not in block
    assert "不得冒充或覆盖 Brief.creation_goal" in block
    assert "叙事氛围向游戏分享" in block
    assert "少清单、多场面" in block
    assert "不要打分表" in block
    assert "n1" in block
    assert format_intent_pack_block(None) == ""
    assert format_intent_pack_block({}) == ""


def test_aligned_intent_merges_ahead_of_brief_context():
    aligned = format_intent_pack_block({"confirmed_title": "只写第2类"})
    brief = format_task_context(
        research_subject="游戏",
        task_goal="写分享",
        creation_goal="写分享",
        content_angle="",
    )
    merged = merge_writing_context_blocks(aligned, brief)
    assert merged.index("只写第2类") < merged.index("研究主题：游戏")


def test_agent_run_request_carries_aligned_intent_context():
    req = AgentRunRequest(
        items=None,
        aligned_intent_context="【用户最终确认的创作承诺】\n敲定方向：氛围向",
    )
    assert "氛围向" in req.aligned_intent_context


def test_merge_intent_pack_keeps_readiness_and_trims_keywords():
    first = merge_intent_pack(
        None,
        IntentPack(
            confirmed_title="氛围向",
            ready_for_targeted_crawl=True,
            targeted_keywords=["氛围游戏推荐很长很长很长很长很长很长"],
        ),
    )
    assert first["ready_for_targeted_crawl"] is True
    assert all(len(k) <= 24 for k in first["targeted_keywords"])
    later = merge_intent_pack(
        first,
        IntentPack(confirmed_angle="少清单", ready_for_targeted_crawl=False),
    )
    assert later["ready_for_targeted_crawl"] is True
    assert later["confirmed_title"] == "氛围向"
    assert later["confirmed_angle"] == "少清单"


def test_writing_note_ids_ignore_unselected_exploratory():
    refs = {
        "run_id": "r1",
        "note_ids": ["a", "b", "c"],
        "notes": [
            {"note_id": "a", "crawl_phase": "exploratory", "selected_for_writing": False},
            {"note_id": "b", "crawl_phase": "exploratory", "selected_for_writing": False},
            {"note_id": "c", "crawl_phase": "targeted", "selected_for_writing": True},
        ],
    }
    assert writing_note_ids_from_refs(refs) == ["c"]
    empty = writing_note_ids_from_refs(
        {
            "note_ids": ["a", "b"],
            "notes": [
                {"note_id": "a", "crawl_phase": "exploratory", "selected_for_writing": False},
                {"note_id": "b", "crawl_phase": "exploratory", "selected_for_writing": False},
            ],
        }
    )
    assert empty == []
    # 旧会话无 notes：回退全量
    assert writing_note_ids_from_refs({"note_ids": ["a", "b"]}) == ["a", "b"]


def test_merge_material_refs_targeted_does_not_auto_select_old_samples():
    old = {
        "run_id": "r1",
        "run_ids": ["r1"],
        "note_ids": ["a"],
        "notes": [
            {
                "note_id": "a",
                "crawl_phase": "exploratory",
                "selected_for_writing": False,
                "run_id": "r1",
            }
        ],
    }
    new = {
        "run_id": "r2",
        "run_ids": ["r2"],
        "note_ids": ["b"],
        "notes": [
            {
                "note_id": "b",
                "crawl_phase": "targeted",
                "selected_for_writing": True,
                "run_id": "r2",
            }
        ],
    }
    merged = merge_material_refs(old, new, crawl_phase="targeted")
    by_id = {n["note_id"]: n for n in merged["notes"]}
    assert by_id["a"]["selected_for_writing"] is False
    assert by_id["b"]["selected_for_writing"] is True
    assert writing_note_ids_from_refs(merged) == ["b"]


def test_apply_kept_notes_and_chat_consensus_snapshot():
    refs = apply_kept_notes_to_refs(
        {
            "note_ids": ["n1", "n2"],
            "notes": [
                {"note_id": "n1", "crawl_phase": "exploratory", "selected_for_writing": False},
                {"note_id": "n2", "crawl_phase": "exploratory", "selected_for_writing": False},
            ],
        },
        ["n2"],
    )
    assert writing_note_ids_from_refs(refs) == ["n2"]
    sel = intent_pack_to_selected_opportunity(
        {"confirmed_title": "氛围向", "confirmed_angle": "少清单"}
    )
    assert sel["title"] == "氛围向"
    assert sel["snapshot"]["title"] == "氛围向"
    assert intent_pack_to_selected_opportunity({}) is None
