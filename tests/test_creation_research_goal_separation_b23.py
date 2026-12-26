# -*- coding: utf-8 -*-
"""B2.3：确认方向防偷换 + Assisted 写稿准入（离线）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from app.models.schemas import (
    AgentRunRequest,
    AnalyzeResponse,
    ContentGenerateRequest,
    ContentGenerateResponse,
    ContentItem,
    IntentPack,
    NoteItem,
    OpportunityCandidate,
    TitleFeatureStats,
    TopicGenerateRequest,
    TopicGenerateResponse,
    TopicItem,
)
from app.services.research.material_chat_confirm_guard import (
    genre_conflict,
    sanitize_intent_pack_patch,
    user_requests_direction_confirm,
)
from app.services.writing_intent import has_assisted_creation_commitment


def test_a_user_dispute_direction_not_swapped_to_howto():
    user = (
        "好，就改成这个方向：写一篇分析玩家对『余料建造』能力争议的文章。"
        "请确认这个方向，准备去写稿。"
    )
    assert user_requests_direction_confirm(user)
    bad = IntentPack(
        confirmed_title="余料建造到底怎么用：官方说法与玩家经验对照",
        confirmed_angle="先讲官方功能，再标玩家经验",
    )
    assert genre_conflict(user, bad.confirmed_title + bad.confirmed_angle)
    fixed, reason = sanitize_intent_pack_patch(user, bad)
    assert fixed is not None
    assert reason == "rewrote_divergent_confirm"
    text = (fixed.confirmed_title or "") + (fixed.confirmed_angle or "")
    assert "争议" in text
    assert "怎么用" not in text


def test_b_suggestion_without_accept_does_not_confirm():
    user = "有没有别的方向？比如官方与玩家经验对照怎么样？我还没决定。"
    patch = IntentPack(
        confirmed_title="官方说法与玩家经验对照",
        confirmed_angle="对照写法",
    )
    out, reason = sanitize_intent_pack_patch(user, patch)
    assert "stripped_unconfirmed" in reason
    if out is None:
        return
    assert not (out.confirmed_title or "").strip()
    assert not (out.confirmed_angle or "").strip()


def test_c_user_accepts_alternative_keeps_it():
    user = (
        "好，就按你建议的「官方说法与玩家经验对照」来写，"
        "确认这个方向，准备去写稿。"
    )
    patch = IntentPack(
        confirmed_title="余料建造：官方说法与玩家经验对照",
        confirmed_angle="面向新玩家对照官方与玩家经验",
    )
    out, reason = sanitize_intent_pack_patch(user, patch)
    assert out is not None
    assert reason == "ok_confirm"
    assert "对照" in (out.confirmed_title or "")


def _forced_confirmed() -> IntentPack:
    return IntentPack(
        confirmed_title="官方说法与玩家经验对照",
        confirmed_angle="对照写法",
    )


def test_fp_a_reject_null_stays_null():
    """A：先不要确认写稿方向 + raw=null → null。"""
    user = "先不要确认写稿方向。"
    assert not user_requests_direction_confirm(user)
    out, reason = sanitize_intent_pack_patch(user, None)
    assert out is None
    assert reason == "null"


def test_fp_b_reject_strips_nonempty_confirmed():
    """B：先不要确认写稿方向 + 非空 confirmed → 清除，不得 ok_confirm。"""
    user = (
        "你刚才建议改成『官方说法与玩家经验对照』。我还没决定，"
        "先继续聊聊材料缺口，先不要确认写稿方向。"
    )
    assert not user_requests_direction_confirm(user)
    out, reason = sanitize_intent_pack_patch(user, _forced_confirmed())
    assert "stripped_unconfirmed" in reason
    assert reason != "ok_confirm"
    if out is not None:
        assert not (out.confirmed_title or "").strip()
        assert not (out.confirmed_angle or "").strip()


def test_fp_c_undecided_strips():
    """C：我还没决定 + 非空 confirmed → 清除。"""
    user = "我还没决定。"
    assert not user_requests_direction_confirm(user)
    out, reason = sanitize_intent_pack_patch(user, _forced_confirmed())
    assert "stripped_unconfirmed" in reason
    if out is not None:
        assert not (out.confirmed_title or "").strip()


def test_fp_c1_direction_defer_strips():
    """C1：这个方向先不要确认 + 非空 confirmed → 清除。"""
    user = "这个方向先不要确认。"
    assert not user_requests_direction_confirm(user)
    out, reason = sanitize_intent_pack_patch(user, _forced_confirmed())
    assert "stripped_unconfirmed" in reason
    assert reason != "ok_confirm"


def test_fp_c2_dont_go_write_strips():
    """C2：先别去写稿 + 非空 confirmed → 清除。"""
    user = "先别去写稿。"
    assert not user_requests_direction_confirm(user)
    out, reason = sanitize_intent_pack_patch(user, _forced_confirmed())
    assert "stripped_unconfirmed" in reason
    assert reason != "ok_confirm"


def test_fp_d_accept_alternative_keeps():
    """D：明确接受替代 + 合法 confirmed → 保留。"""
    user = "好，就按你建议的对照来写，确认这个方向。"
    assert user_requests_direction_confirm(user)
    patch = IntentPack(
        confirmed_title="余料建造：官方说法与玩家经验对照",
        confirmed_angle="对照官方与玩家经验",
    )
    out, reason = sanitize_intent_pack_patch(user, patch)
    assert reason == "ok_confirm"
    assert "对照" in (out.confirmed_title or "")


def test_fp_e_rewrite_divergent_with_auth():
    """E：确认授权成立 + 偷换 confirmed → 纠回争议方向。"""
    user = "就写余料建造争议分析，请确认这个方向。"
    assert user_requests_direction_confirm(user)
    bad = IntentPack(
        confirmed_title="余料建造到底怎么用：官方说法与玩家经验对照",
        confirmed_angle="使用说明",
    )
    fixed, reason = sanitize_intent_pack_patch(user, bad)
    assert reason == "rewrote_divergent_confirm"
    text = (fixed.confirmed_title or "") + (fixed.confirmed_angle or "")
    assert "争议" in text
    assert "怎么用" not in text


def test_fp_f_ask_confirm_null_no_create():
    """F：请确认… + raw=null → 不创造（可假阴性）。"""
    user = "请确认争议分析方向。"
    # 仅锁定无指定 → 不授权；即使授权也不从 null 创造
    out, reason = sanitize_intent_pack_patch(user, None)
    assert out is None
    assert reason == "null"


def test_guard_no_create_empty_confirmed_no_fill():
    """收权保持：合法确认话术但 confirmed 空 → 不补写。"""
    user = "好，就按你建议的官方与玩家经验对照来写，确认这个方向。"
    empty = IntentPack(
        confirmed_title="",
        confirmed_angle="",
        targeted_keywords=["余料建造"],
    )
    out, reason = sanitize_intent_pack_patch(user, empty)
    assert reason == "empty_confirm_fields_kept"
    assert not (out.confirmed_title or "").strip()


def test_guard_no_create_null_even_when_user_asks_confirm():
    """收权保持：完整确认话术 + raw null → 仍 null。"""
    user = (
        "好，就改成这个方向：写一篇分析玩家对『余料建造』能力争议的文章。"
        "请确认这个方向，准备去写稿。"
    )
    assert user_requests_direction_confirm(user)
    out, reason = sanitize_intent_pack_patch(user, None)
    assert out is None
    assert reason == "null"


def test_d_assisted_pure_research_blocked():
    from app.services.agent_service import run_agent_pipeline

    req = AgentRunRequest(
        audience="读者",
        tone="真实分享",
        topic_count=1,
        content_count_per_topic=1,
        items=[
            NoteItem(
                title="萨宁讨论",
                content="评价正文足够长用于测试通过有用性检查" * 2,
                likes=1,
                url="https://www.xiaohongshu.com/explore/" + "a" * 24,
            )
        ],
        research_subject="《萨宁》",
        task_goal="了解真实读者评价",
        creation_goal="",
        assisted_entry=True,
    )
    with pytest.raises(ValueError, match="确认创作方向"):
        asyncio.run(run_agent_pipeline(req))


def test_e_direct_unaffected_without_assisted_flag(tmp_path, monkeypatch):
    """Direct / 旧通用：assisted_entry=False 时不因空 creation_goal 被拦。"""
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    captured = {}

    def fake_ammo(*a, **k):
        from app.services.writing_ammo import WritingAmmoPack

        return WritingAmmoPack(prompt_block="x")

    def fake_topics(req: TopicGenerateRequest):
        captured["ctx"] = req.task_context
        return TopicGenerateResponse(topics=[TopicItem(title="t", reason="r")])

    def fake_contents(req: ContentGenerateRequest):
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="t",
                    body="b" * 20,
                    hashtags=["a"],
                    cta="c",
                    image_suggestion="i",
                    content_type="分享",
                )
            ]
        )

    with (
        patch("app.services.agent_service.build_writing_ammo", side_effect=fake_ammo),
        patch("app.services.agent_service.generate_topics", side_effect=fake_topics),
        patch("app.services.agent_service.generate_contents", side_effect=fake_contents),
        patch("app.services.agent_service.analyze_notes") as an,
    ):
        an.return_value = AnalyzeResponse(
            total_count=1,
            summary="s",
            top_keywords=[],
            top_tags=[],
            title_patterns=[],
            insight_points=[],
            top_notes=[],
            title_feature_stats=TitleFeatureStats(
                average_title_length=4,
                titles_with_numbers=0,
                titles_with_recommendation_words=0,
                titles_with_question_marks=0,
            ),
        )
        from app.services.agent_service import run_agent_pipeline

        resp = asyncio.run(
            run_agent_pipeline(
                AgentRunRequest(
                    items=[
                        NoteItem(
                            title="n",
                            content="正文足够长用于测试通过有用性检查" * 2,
                            likes=1,
                            url="https://www.xiaohongshu.com/explore/" + "b" * 24,
                        )
                    ],
                    topic_count=1,
                    content_count_per_topic=1,
                    research_subject="主题",
                    task_goal="了解评价",
                    creation_goal="",
                    assisted_entry=False,
                )
            )
        )
    assert resp.results
    assert "创作目标：" not in (captured.get("ctx") or "")


def test_f_legacy_assisted_with_confirmed_snapshot_allowed(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")

    def fake_ammo(*a, **k):
        from app.services.writing_ammo import WritingAmmoPack

        return WritingAmmoPack(prompt_block="x")

    def fake_topics(req: TopicGenerateRequest):
        return TopicGenerateResponse(
            topics=[TopicItem(title="试用期吐槽", reason="确认方向")]
        )

    def fake_contents(req: ContentGenerateRequest):
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="t",
                    body="b" * 20,
                    hashtags=["a"],
                    cta="c",
                    image_suggestion="i",
                    content_type="分享",
                )
            ]
        )

    snap = OpportunityCandidate(
        index=0,
        title="试用期真实吐槽合集",
        audience_need="新人视角",
    )
    with (
        patch("app.services.agent_service.build_writing_ammo", side_effect=fake_ammo),
        patch("app.services.agent_service.generate_topics", side_effect=fake_topics),
        patch("app.services.agent_service.generate_contents", side_effect=fake_contents),
        patch("app.services.agent_service.analyze_notes") as an,
    ):
        an.return_value = AnalyzeResponse(
            total_count=1,
            summary="s",
            top_keywords=[],
            top_tags=[],
            title_patterns=[],
            insight_points=[],
            top_notes=[],
            title_feature_stats=TitleFeatureStats(
                average_title_length=4,
                titles_with_numbers=0,
                titles_with_recommendation_words=0,
                titles_with_question_marks=0,
            ),
        )
        from app.services.agent_service import run_agent_pipeline

        resp = asyncio.run(
            run_agent_pipeline(
                AgentRunRequest(
                    items=[
                        NoteItem(
                            title="n",
                            content="正文足够长用于测试通过有用性检查" * 2,
                            likes=1,
                            url="https://www.xiaohongshu.com/explore/" + "c" * 24,
                        )
                    ],
                    topic_count=1,
                    content_count_per_topic=1,
                    research_subject="职场试用期",
                    task_goal="搜集吐槽",
                    creation_goal="",
                    assisted_entry=True,
                    selected_opportunity_snapshot=snap,
                    enable_creation_core=True,
                )
            )
        )
    assert resp.results


def test_has_assisted_commitment_helpers():
    assert not has_assisted_creation_commitment(creation_goal="")
    assert has_assisted_creation_commitment(creation_goal="写入门介绍")
    assert has_assisted_creation_commitment(
        aligned_intent_context="【用户最终确认的创作承诺】\n敲定方向：余料建造争议分析"
    )
    assert not has_assisted_creation_commitment(aligned_intent_context="随便聊聊")


def test_direct_builder_still_sets_creation_from_snapshot():
    """P2-A：builder 不再用快照填充 creation_goal；角度仍来自确认快照。"""
    from app.services.direct.writer_service import build_agent_request_for_direct_task
    from app.services.writing_intent import infer_execution_goal

    req = build_agent_request_for_direct_task(
        {
            "subject": "萨宁",
            "user_goal": "了解评价",
            "writing_constraints": "",
            "angle_snapshot": {
                "index": 0,
                "title": "人物弧光分享",
                "angle": "人物弧光",
                "audience_need": "解读",
                "novelty": "",
                "limitations": "",
                "writer_opportunity_block": "w",
            },
            "research_brief": {"subject": "萨宁", "task_goal": "了解评价"},
        },
        notes=[],
    )
    assert req.assisted_entry is False
    assert req.creation_goal == ""
    assert req.content_angle == "人物弧光"
    inferred = infer_execution_goal(
        confirmed_title="人物弧光分享",
        confirmed_angle="人物弧光",
    )
    assert "人物弧光" in inferred or "人物弧光分享" in inferred
