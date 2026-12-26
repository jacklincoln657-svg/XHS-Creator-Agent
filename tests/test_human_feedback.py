# -*- coding: utf-8 -*-
"""最小人工反馈复盘闭环：持久化、隔离、注入、回退。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.models.schemas import AgentRunRequest, NoteItem
from app.services.human_feedback_store import (
    FEEDBACK_DIR,
    format_history_feedback_block,
    load_relevant_feedbacks,
    save_human_feedback,
    topics_related,
)


@pytest.fixture()
def feedback_root(tmp_path, monkeypatch):
    root = tmp_path / "human_feedback"
    monkeypatch.setattr(
        "app.services.human_feedback_store.FEEDBACK_DIR", root
    )
    return root


def test_persist_and_read_across_tasks(feedback_root):
    rec = save_human_feedback(
        {
            "account_id": "acct_wp",
            "research_subject": "职场新人入职适应",
            "content_angle": "试用期离职",
            "feedback_type": "reorganize",
            "reason": "更聚焦试用期想走的真实原因",
        }
    )
    assert rec["feedback_id"]
    path = feedback_root / "acct_wp" / f"{rec['feedback_id']}.json"
    assert path.is_file()
    loaded = load_relevant_feedbacks(
        account_id="acct_wp",
        research_subject="职场新人试用期适应困难",
        content_angle="离职考虑",
    )
    assert len(loaded) >= 1
    assert "试用期" in (loaded[0].get("reason") or "") or loaded[0].get(
        "feedback_type"
    )


def test_same_account_related_topic_reads(feedback_root):
    save_human_feedback(
        {
            "account_id": "a1",
            "research_subject": "职场新人",
            "content_angle": "内耗",
            "feedback_type": "skip_opportunity",
            "reason": "候选太泛",
        }
    )
    hit = load_relevant_feedbacks(
        account_id="a1",
        research_subject="职场新人去留",
        content_angle="内耗与成长",
    )
    assert hit


def test_cross_domain_no_bleed(feedback_root):
    save_human_feedback(
        {
            "account_id": "a1",
            "research_subject": "职场新人入职适应与离职",
            "content_angle": "试用期",
            "feedback_type": "reorganize",
            "reason": "只要职场痛点",
        }
    )
    anime = load_relevant_feedbacks(
        account_id="a1",
        research_subject="龙珠动漫角色讨论",
        content_angle="战斗力设定",
        task_goal="写一篇角色分析",
    )
    assert anime == []


def test_cross_account_isolation(feedback_root):
    save_human_feedback(
        {
            "account_id": "acct_private",
            "research_subject": "职场新人",
            "feedback_type": "select_opportunity",
            "reason": "选这个角度",
            "opportunity_title": "试用期想离职",
        }
    )
    other = load_relevant_feedbacks(
        account_id="acct_other",
        research_subject="职场新人",
        content_angle="试用期",
    )
    assert other == []


def test_no_account_no_inject(feedback_root):
    save_human_feedback(
        {
            "account_id": "a1",
            "research_subject": "职场新人",
            "feedback_type": "reorganize",
            "reason": "x",
        }
    )
    assert (
        load_relevant_feedbacks(
            account_id=None,
            research_subject="职场新人",
        )
        == []
    )


def test_corrupt_file_safe_fallback(feedback_root):
    d = feedback_root / "a1"
    d.mkdir(parents=True)
    (d / "bad.json").write_text("{not-json", encoding="utf-8")
    save_human_feedback(
        {
            "account_id": "a1",
            "research_subject": "职场新人适应",
            "feedback_type": "reorganize",
            "reason": "好记录",
        }
    )
    rows = load_relevant_feedbacks(
        account_id="a1", research_subject="职场新人适应困难"
    )
    assert any(r.get("reason") == "好记录" for r in rows)


def test_format_history_block_labeled():
    block = format_history_feedback_block(
        [
            {
                "feedback_type": "reorganize",
                "research_subject": "职场新人",
                "reason": "聚焦试用期",
            }
        ]
    )
    assert "历史人工反馈" in block
    assert "聚焦试用期" in block
    assert format_history_feedback_block([]) == ""


def test_topics_related_conservative():
    assert topics_related("职场新人试用期", "职场新人入职适应")
    assert not topics_related("职场新人试用期", "龙珠超赛亚人")
    assert not topics_related("", "职场新人")
    assert not topics_related("职场新人", "")


def test_writer_task_context_includes_history(feedback_root, monkeypatch):
    import asyncio
    from unittest.mock import patch

    from app.models.schemas import (
        AnalyzeResponse,
        ContentGenerateResponse,
        ContentItem,
        TitleFeatureStats,
        TopicGenerateResponse,
        TopicItem,
    )
    from app.services.writing_ammo import WritingAmmoPack

    save_human_feedback(
        {
            "account_id": "wp_acct",
            "research_subject": "职场新人入职适应",
            "content_angle": "试用期",
            "feedback_type": "reorganize",
            "reason": "不要泛化鸡汤，要具体经历",
        }
    )
    captured = {}

    def fake_topics(req):
        captured["task_context"] = req.task_context or ""
        return TopicGenerateResponse(topics=[TopicItem(title="t1", reason="r1")])

    def fake_contents(req):
        assert "历史人工反馈" in (req.task_context or "")
        assert "不要泛化鸡汤" in (req.task_context or "")
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="t",
                    body="b",
                    hashtags=[],
                    cta="",
                    image_suggestion="",
                    content_type="分享",
                )
            ]
        )

    with (
        patch(
            "app.services.agent_service.build_writing_ammo",
            return_value=WritingAmmoPack(),
        ),
        patch("app.services.agent_service.generate_topics", side_effect=fake_topics),
        patch(
            "app.services.agent_service.generate_contents", side_effect=fake_contents
        ),
        patch("app.services.agent_service.analyze_notes") as an,
        patch("app.services.debug_artifacts.save_stage"),
        patch("app.services.debug_artifacts.new_run_id", return_value="test_run"),
        patch("app.services.intent_analyzer.load_account_profile", return_value=None),
    ):
        an.return_value = AnalyzeResponse(
            total_count=1,
            top_notes=[],
            top_keywords=[],
            top_tags=[],
            title_feature_stats=TitleFeatureStats(
                average_title_length=0,
                titles_with_numbers=0,
                titles_with_recommendation_words=0,
                titles_with_question_marks=0,
            ),
            title_patterns=[],
            insight_points=[],
            summary="s",
        )
        from app.services.agent_service import run_agent_pipeline

        resp = asyncio.run(
            run_agent_pipeline(
                AgentRunRequest(
                    items=[
                        NoteItem(
                            title="职场新人",
                            content="入职试用期不适应想离职" * 5,
                            likes=1,
                        )
                    ],
                    account_id="wp_acct",
                    research_subject="职场新人入职适应",
                    task_goal="写分享",
                    content_angle="试用期",
                    topic_count=1,
                    content_count_per_topic=1,
                )
            )
        )
    assert "历史人工反馈" in captured["task_context"]
    assert resp.results


def test_direct_unaffected_without_history_inject(feedback_root, monkeypatch):
    """无相关主题时，历史职场反馈不得注入随笔任务。"""
    import asyncio
    from unittest.mock import patch

    from app.models.schemas import (
        AnalyzeResponse,
        ContentGenerateResponse,
        ContentItem,
        TitleFeatureStats,
        TopicGenerateResponse,
        TopicItem,
    )
    from app.services.writing_ammo import WritingAmmoPack

    save_human_feedback(
        {
            "account_id": "wp_acct",
            "research_subject": "职场新人",
            "feedback_type": "reorganize",
            "reason": "职场偏好",
        }
    )
    seen = {"tc": ""}

    def fake_topics(req):
        seen["tc"] = req.task_context or ""
        return TopicGenerateResponse(topics=[TopicItem(title="t1", reason="r1")])

    def fake_contents(req):
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="t",
                    body="b",
                    hashtags=[],
                    cta="",
                    image_suggestion="",
                    content_type="分享",
                )
            ]
        )

    with (
        patch(
            "app.services.agent_service.build_writing_ammo",
            return_value=WritingAmmoPack(),
        ),
        patch("app.services.agent_service.generate_topics", side_effect=fake_topics),
        patch(
            "app.services.agent_service.generate_contents", side_effect=fake_contents
        ),
        patch("app.services.agent_service.analyze_notes") as an,
        patch("app.services.debug_artifacts.save_stage"),
        patch("app.services.debug_artifacts.new_run_id", return_value="test_run2"),
    ):
        an.return_value = AnalyzeResponse(
            total_count=1,
            top_notes=[],
            top_keywords=[],
            top_tags=[],
            title_feature_stats=TitleFeatureStats(
                average_title_length=0,
                titles_with_numbers=0,
                titles_with_recommendation_words=0,
                titles_with_question_marks=0,
            ),
            title_patterns=[],
            insight_points=[],
            summary="s",
        )
        from app.services.agent_service import run_agent_pipeline

        asyncio.run(
            run_agent_pipeline(
                AgentRunRequest(
                    items=[NoteItem(title="随便", content="正文足够长" * 10)],
                    account_id="wp_acct",
                    research_subject="",
                    task_goal="写一篇美食探店随笔",
                    topic_count=1,
                    content_count_per_topic=1,
                )
            )
        )
    assert "职场偏好" not in seen["tc"]

