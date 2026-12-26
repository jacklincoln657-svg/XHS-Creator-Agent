# -*- coding: utf-8 -*-
"""S8 批次 1：Agent 能看见真实研究状态。

覆盖验收：
- A2  旧《萨宁》会话**没有** research_topics ⇒ 状态块必须如实说"没有"，
     且**不得**把 material_refs 里的普通笔记说成 Findings。
- A2b 有 research_topics 的会话 ⇒ 状态块必须带出 Findings / 支持 / 反面 / 局限。
- A3  支持证据与反面证据的**数量**及基本情况都能进入上下文。
- A5  缺研究状态时如实说明，不把采集材料误称为 Findings。

⚠️ 本文件是**受控数据契约测试** —— 不代表真人 E2E。
"""
from __future__ import annotations

import json
from pathlib import Path

from app.services.research.conversation_memory import build_tag_block
from app.services.research.research_state_block import (
    build_research_state_block,
    build_research_state_summary,
    research_gaps,
    research_state_snapshot,
)

SESSION_DIR = Path("data/raw/research_sessions")
SAN_NING_ID = "53fed4b09ee846d184de42a4cc9b07af"


def _load(sid: str) -> dict:
    p = SESSION_DIR / f"{sid}.json"
    if not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def _controlled_session() -> dict:
    """受控会话：有 Findings，且**同时**有支持证据与反面证据。"""
    return {
        "research_topics": {
            "summary": "受控样例：狐狸解读存在正反两种读法。",
            "findings": [
                {
                    "finding_id": "rf_01",
                    "title": "受控发现A",
                    "finding": "狐狸的解读存在两种方向。",
                    "why": "评论中出现两种相反表述。",
                    "kind": "observation",
                    "confidence_phrase": "证据有限",
                    "evidence_strength": "medium",
                    "supporting_evidence": [
                        {"evidence_id": "e1", "kind": "comment"},
                        {"evidence_id": "e2", "kind": "comment"},
                    ],
                    "counter_evidence": [{"evidence_id": "e3", "kind": "comment"}],
                    "supporting_note_count": 2,
                    "note_count": 3,
                    "comment_evidence_count": 3,
                    "limitations": "仅覆盖 3 篇笔记，不能推断全网。",
                    "scope_hint": "单篇材料，不构成跨帖共性。",
                },
                {
                    "finding_id": "rf_02",
                    "title": "受控发现B",
                    "finding": "第二条受控结论。",
                    "why": "另一组材料。",
                    "kind": "fact",
                    "evidence_strength": "weak",
                    "supporting_evidence": [{"evidence_id": "e4", "kind": "body"}],
                    "counter_evidence": [],
                    "note_count": 1,
                    "limitations": "",
                },
            ],
            "scope": {
                "notes_used": 20,
                "comments_shown": 165,
                "sampling": "engagement_order",
                "evidence_attribution_verified": False,
            },
            "limitations": ["材料按互动量排序，可能偏向热门笔记。"],
            "degraded": ["summary_missing:综合未产出总体概括"],
            "note_ids_used": ["n1", "n2"],
        },
        "research_topics_input_fingerprint": "fp-controlled",
    }


# ── A2：旧《萨宁》会话的真实状态 ────────────────────────────────────


def test_a2_san_ning_session_has_no_research_topics():
    """真实会话核实：《萨宁》**确实没有** research_topics。

    ⚠️ 这不是"通过"，而是对事实的记录 —— 批次 2 接线前它不可能有。
    """
    sess = _load(SAN_NING_ID)
    assert sess, "《萨宁》会话文件应存在"
    assert not sess.get("research_topics"), "《萨宁》会话预期没有 research_topics"
    assert sess.get("material_refs", {}).get("note_ids"), "但它有采集材料"


def test_a5_no_research_result_says_so_explicitly():
    """A5：无研究结果 ⇒ 状态块显式声明没有，且不得暗示有结论。"""
    sess = _load(SAN_NING_ID)
    block = build_research_state_block(sess)

    assert "尚未产生研究发现" in block
    assert "没有 Findings" in block
    # 必须说清"原始材料 ≠ 研究结论"
    assert "不是" in block and "研究结论" in block
    # 不得出现"研究发现 N 条"
    assert "已形成研究发现" not in block

    snap = research_state_snapshot(sess)
    assert snap["has_result"] is False
    assert snap["findings_total"] == 0


def test_a5_material_refs_alone_never_become_findings():
    """A5 关键：只有 material_refs（无 research_topics）不得被当作 Findings。"""
    sess = {
        "material_refs": {
            "note_ids": ["a", "b", "c"],
            "notes": [{"note_id": "a"}, {"note_id": "b"}],
        },
        "research_brief": {"task_goal": "研究《萨宁》里妹妹的争议"},
    }
    snap = research_state_snapshot(sess)
    assert snap["has_result"] is False
    assert snap["findings"] == []

    summary = build_research_state_summary(sess)
    assert "尚无研究发现" in summary
    # 不得出现笔记条数冒充研究结果
    assert "3 条" not in summary

    gaps = research_gaps(sess)
    assert gaps == ["尚未形成研究结论"]


# ── A2b / A3：有研究结果时的读取契约 ────────────────────────────────


def test_a2b_real_session_with_findings_is_read():
    """A2b：真实存在 research_topics 的会话必须被读出。"""
    # 先找出一个真的有 research_topics 的真实会话
    found = None
    for p in SESSION_DIR.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if data.get("research_topics"):
            found = data
            break
    assert found is not None, "应至少存在一个有 research_topics 的真实会话"

    snap = research_state_snapshot(found)
    assert snap["has_result"] is True
    assert snap["findings_total"] >= 1
    assert snap["scope"]["notes_used"] >= 1


def test_a3_supporting_and_counter_counts_enter_block():
    """A3：支持证据与反面证据的**数量**及基本情况都进上下文。"""
    block = build_research_state_block(_controlled_session())

    assert "已形成研究发现 **2 条**" in block
    # 受控数据：rf_01 支持 2 条、反面 1 条；rf_02 支持 1 条、反面 0 条
    assert "支持证据 2 条" in block
    assert "反面证据 1 条" in block
    assert "支持证据 1 条" in block
    assert "反面证据 0 条" in block
    # 基本情况：覆盖笔记、评论证据、类型、强度
    assert "覆盖笔记 2 篇" in block
    assert "其中评论证据 3 条" in block
    assert "类型=observation" in block
    assert "证据强度=medium" in block
    # 范围与局限
    assert "使用笔记 20 篇" in block
    assert "材料按互动量排序" in block
    # 结论正文
    assert "狐狸的解读存在两种方向" in block


def test_a3_counter_evidence_not_silently_dropped():
    """A3：反面证据不得被挤掉（与支持证据同时可见）。"""
    block = build_research_state_block(_controlled_session())
    rf01 = block.split("rf_02")[0]
    assert "支持证据 2 条" in rf01
    assert "反面证据 1 条" in rf01


def test_no_counter_evidence_is_not_absence_of_disagreement():
    """没有反面证据时，不得说成"没有争议"。"""
    sess = {
        "research_topics": {
            "findings": [
                {
                    "finding_id": "rf_x",
                    "title": "只有支持",
                    "finding": "只有支持证据的发现。",
                    "supporting_evidence": [{"evidence_id": "e1"}],
                    "counter_evidence": [],
                }
            ],
            "scope": {"notes_used": 3},
        }
    }
    block = build_research_state_block(sess)
    assert "没有发现反面证据" in block
    assert "不等于" in block and "没有争议" in block
    # ⚠️ 该短语只能出现在**禁止句**里（"不得据此断言…"），
    #    不得作为肯定断言出现。
    tail = block.split("⚠️ **本次研究没有发现反面证据**")[1]
    assert "不得据此断言「不存在反对意见」" in tail
    # 断言式表述（无禁止前缀）不得出现
    assert "不存在反对意见。" not in tail
    assert "没有反对意见" not in tail


def test_research_state_summary_is_lightweight():
    """摘要只给计数，不灌发现正文。"""
    summary = build_research_state_summary(_controlled_session())
    assert "研究发现 2 条" in summary
    assert "支持证据 3 条" in summary
    assert "反面证据 1 条" in summary
    assert "用 20 篇材料" in summary
    # 不得包含结论正文
    assert "狐狸的解读存在两种方向" not in summary


def test_gaps_come_from_result_only():
    """缺口只从研究结果自身推导。"""
    gaps = research_gaps(_controlled_session())
    assert any("仅覆盖 3 篇笔记" in g for g in gaps)
    assert any("互动量排序" in g for g in gaps)


# ── Conversation Memory：标签块含研究状态 ───────────────────────────


def test_tag_block_includes_research_state():
    """conversation_memory 的标签块必须含研究状态计数。"""
    tag = build_tag_block(_controlled_session())
    assert "研究状态：" in tag
    assert "研究发现 2 条" in tag
    assert "支持证据 3 条" in tag
    assert "反面证据 1 条" in tag
    assert "已知研究缺口：" in tag


def test_tag_block_without_result_says_none():
    sess = {"material_refs": {"note_ids": ["a", "b"]}}
    tag = build_tag_block(sess)
    assert "研究状态：尚无研究发现" in tag


def test_tag_block_keeps_existing_content():
    """只加不改：既有标签块内容必须保留。"""
    sess = {
        "intent_pack": {"confirmed_title": "狐狸解读", "confirmed_angle": "正反读法"},
        "research_brief": {"task_goal": "研究狐狸角色的不同解读"},
        "material_refs": {"note_ids": ["a"]},
    }
    tag = build_tag_block(sess)
    assert "题材：狐狸解读" in tag
    assert "角度：正反读法" in tag
    assert "创作目标：研究狐狸角色的不同解读" in tag
    assert "证据：参考笔记约 1 条" in tag


def test_tag_block_does_not_duplicate_raw_evidence():
    """不得把原始证据重复塞进对话上下文。"""
    tag = build_tag_block(_controlled_session())
    assert "e1" not in tag
    assert "受控样例" not in tag  # summary 正文不进标签块
