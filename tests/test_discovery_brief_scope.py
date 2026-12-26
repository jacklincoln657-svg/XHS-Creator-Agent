# -*- coding: utf-8 -*-
"""Discovery Brief 取料范围：按 run 全量，不跟 retained note_ids。"""
from __future__ import annotations

from app.services.research.discovery_brief_service import (
    build_creator_intent_block,
    build_run_materials_block,
    session_owns_run,
)


def test_build_creator_intent_uses_goal_and_recent_user():
    text = build_creator_intent_block(
        {
            "user_goal_raw": "术曲",
            "research_brief": {"subject": "Vocaloid", "task_goal": "入坑推荐"},
            "messages": [
                {"role": "user", "content": "术曲"},
                {"role": "assistant", "content": "…"},
                {"role": "user", "content": "术曲入坑推荐"},
            ],
        }
    )
    assert "术曲入坑推荐" in text
    assert "入坑推荐" in text
    assert "Vocaloid" in text


def test_session_owns_run_from_refs_and_run_ids():
    sess = {
        "run_ids": ["r" * 32],
        "material_refs": {"run_ids": ["s" * 32], "note_ids": ["only-kept"]},
    }
    assert session_owns_run(sess, "r" * 32) is True
    assert session_owns_run(sess, "s" * 32) is True
    assert session_owns_run(sess, "t" * 32) is False


def test_build_run_materials_block_uses_run_items_not_session_note_ids(monkeypatch):
    rid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    rows = [
        {"_note_id": "n1", "title": "A", "content": "正文A", "likes": 1, "favorites": 0, "comments": 0},
        {"_note_id": "n2", "title": "B", "content": "正文B", "likes": 2, "favorites": 0, "comments": 3},
        {"_note_id": "n3", "title": "C", "content": "正文C", "likes": 0, "favorites": 0, "comments": 0},
    ]

    def fake_load(run_id):
        assert run_id == rid
        return rows, None

    monkeypatch.setattr(
        "app.services.research.discovery_brief_service._load_run_items_indexed",
        fake_load,
    )
    monkeypatch.setattr(
        "app.services.research.discovery_brief_service.load_bundle",
        lambda _nid: None,
    )
    block, ids, err = build_run_materials_block(rid)
    assert err is None
    assert len(ids) == 3
    assert "正文A" in block and "正文B" in block and "正文C" in block
