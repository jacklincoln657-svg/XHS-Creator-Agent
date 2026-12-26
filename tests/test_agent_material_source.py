# -*- coding: utf-8 -*-
"""AgentRunRequest.material_source 输入契约（无线上 LLM）。"""
from __future__ import annotations

import pytest

from app.models.schemas import (
    AgentRunRequest,
    AnalyzeResponse,
    NoteItem,
    TitleFeatureStats,
    TopicGenerateResponse,
    TopicItem,
    ContentGenerateResponse,
    ContentItem,
)
from app.services.agent_service import resolve_pipeline_notes


def _note(title: str = "t1") -> NoteItem:
    return NoteItem(title=title, content="body")


def _empty_analysis() -> AnalyzeResponse:
    return AnalyzeResponse(
        total_count=0,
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
        summary="共分析 0 条内容。",
    )


def test_resolve_legacy_items_none_uses_sample(monkeypatch):
    called = {"n": 0}

    def fake_sample():
        called["n"] += 1
        return [_note("sample")]

    monkeypatch.setattr(
        "app.services.agent_service.load_sample_notes", fake_sample
    )
    req = AgentRunRequest(items=None)  # material_source 缺省
    notes = resolve_pipeline_notes(req)
    assert called["n"] == 1
    assert notes[0].title == "sample"


def test_resolve_legacy_empty_list_hard_fails(monkeypatch):
    monkeypatch.setattr(
        "app.services.agent_service.load_sample_notes",
        lambda: [_note("should_not")],
    )
    req = AgentRunRequest(items=[])
    with pytest.raises(ValueError, match="没有可用笔记"):
        resolve_pipeline_notes(req)


def test_resolve_items_requires_nonempty(monkeypatch):
    monkeypatch.setattr(
        "app.services.agent_service.load_sample_notes",
        lambda: [_note("sample")],
    )
    with pytest.raises(ValueError, match="material_source=items"):
        resolve_pipeline_notes(AgentRunRequest(material_source="items", items=None))
    with pytest.raises(ValueError, match="material_source=items"):
        resolve_pipeline_notes(AgentRunRequest(material_source="items", items=[]))
    notes = resolve_pipeline_notes(
        AgentRunRequest(material_source="items", items=[_note("u1")])
    )
    assert len(notes) == 1 and notes[0].title == "u1"


def test_resolve_demo_sample_missing_errors(monkeypatch):
    monkeypatch.setattr(
        "app.services.agent_service.load_sample_notes", lambda: []
    )
    with pytest.raises(ValueError, match="demo_sample"):
        resolve_pipeline_notes(AgentRunRequest(material_source="demo_sample"))


def test_resolve_demo_sample_ok(monkeypatch):
    monkeypatch.setattr(
        "app.services.agent_service.load_sample_notes",
        lambda: [_note("demo")],
    )
    notes = resolve_pipeline_notes(AgentRunRequest(material_source="demo_sample"))
    assert notes[0].title == "demo"


def test_resolve_theme_only_skips_sample(monkeypatch):
    called = {"n": 0}

    def boom():
        called["n"] += 1
        raise AssertionError("load_sample_notes must not be called")

    monkeypatch.setattr("app.services.agent_service.load_sample_notes", boom)
    notes = resolve_pipeline_notes(
        AgentRunRequest(
            material_source="theme_only",
            research_subject="主题A",
            items=None,
        )
    )
    assert notes == []
    assert called["n"] == 0


def test_pipeline_theme_only_requires_goal_and_skips_sample(monkeypatch):
    import asyncio

    from app.services import agent_service as ag

    monkeypatch.setattr(
        ag,
        "load_sample_notes",
        lambda: (_ for _ in ()).throw(AssertionError("sample")),
    )
    monkeypatch.setattr(ag, "analyze_notes", lambda notes, **kw: _empty_analysis())

    class FakeAmmo:
        prompt_block = ""
        content_material_block = ""
        audience_insight_block = ""
        degraded = []

        def to_dict(self):
            return {}

    monkeypatch.setattr(ag, "build_writing_ammo", lambda *a, **k: FakeAmmo())

    captured = {}

    def fake_topics(req):
        captured["task_context"] = req.task_context
        captured["summary"] = req.summary
        return TopicGenerateResponse(
            topics=[TopicItem(title="选题1", reason="基于任务目标")]
        )

    def fake_contents(req):
        captured["content_topic"] = req.topic
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="标题",
                    body="正文",
                    cta="",
                    hashtags=[],
                    image_suggestion="",
                    content_type="图文",
                )
            ]
        )

    monkeypatch.setattr(ag, "generate_topics", fake_topics)
    monkeypatch.setattr(ag, "generate_contents", fake_contents)
    monkeypatch.setattr(
        "app.services.debug_artifacts.save_stage", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "app.services.debug_artifacts.new_run_id", lambda *a, **k: "agent_test"
    )

    with pytest.raises(ValueError, match="theme_only"):
        asyncio.run(
            ag.run_agent_pipeline(
                AgentRunRequest(material_source="theme_only", research_subject="")
            )
        )

    resp = asyncio.run(
        ag.run_agent_pipeline(
            AgentRunRequest(
                material_source="theme_only",
                research_subject="职场试用期",
                task_goal="写一篇真实分享",
                topic_count=1,
                content_count_per_topic=1,
            )
        )
    )
    assert resp.results
    assert "职场试用期" in (captured.get("task_context") or "")
    assert "写一篇真实分享" in (captured.get("task_context") or "")


def test_pipeline_legacy_none_still_loads_sample(monkeypatch):
    import asyncio

    from app.services import agent_service as ag

    monkeypatch.setattr(ag, "load_sample_notes", lambda: [_note("legacy_sample")])
    monkeypatch.setattr(
        ag,
        "analyze_notes",
        lambda notes, **kw: AnalyzeResponse(
            total_count=1,
            top_notes=[],
            top_keywords=["k"],
            top_tags=["t"],
            title_feature_stats=TitleFeatureStats(
                average_title_length=1,
                titles_with_numbers=0,
                titles_with_recommendation_words=0,
                titles_with_question_marks=0,
            ),
            title_patterns=[],
            insight_points=[],
            summary="ok",
        ),
    )

    class FakeAmmo:
        prompt_block = ""
        content_material_block = ""
        audience_insight_block = ""
        degraded = []

        def to_dict(self):
            return {}

    monkeypatch.setattr(ag, "build_writing_ammo", lambda *a, **k: FakeAmmo())
    monkeypatch.setattr(
        ag,
        "generate_topics",
        lambda req: TopicGenerateResponse(
            topics=[TopicItem(title="t", reason="r")]
        ),
    )
    monkeypatch.setattr(
        ag,
        "generate_contents",
        lambda req: ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="a",
                    body="b",
                    cta="",
                    hashtags=[],
                    image_suggestion="",
                    content_type="图文",
                )
            ]
        ),
    )
    monkeypatch.setattr(
        "app.services.debug_artifacts.save_stage", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "app.services.debug_artifacts.new_run_id", lambda *a, **k: "agent_legacy"
    )

    resp = asyncio.run(
        ag.run_agent_pipeline(
            AgentRunRequest(topic_count=1, content_count_per_topic=1)
        )
    )
    assert len(resp.results) == 1
