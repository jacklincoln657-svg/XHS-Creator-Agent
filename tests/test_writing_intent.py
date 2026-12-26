"""创作意图传递：Brief → AgentRunRequest → ammo goal / topic task_context。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import (
    AgentRunRequest,
    ContentGenerateRequest,
    NoteItem,
    TopicGenerateRequest,
    TopicGenerateResponse,
    TopicItem,
    ContentGenerateResponse,
    ContentItem,
)
from app.services.writing_ammo import (
    MAX_NOTES,
    build_writing_ammo,
    rank_notes_for_ammo,
)
from app.services.writing_intent import (
    WRITING_CONSTRAINTS_HEADER,
    compose_ammo_goal,
    extract_intent_fields,
    format_task_context,
    has_writing_intent,
    merge_writing_constraints_into_task_goal,
    split_writing_constraints,
    strip_writing_constraints_block,
)


@pytest.fixture(autouse=True)
def _stub_default_body_analyze(monkeypatch):
    """隔离 `build_writing_ammo` 的默认正文分析 LLM 入口。

    `allow_body_analyze` 默认为 True，未显式传 `body_analyze_fn` 时
    `writing_ammo` 会惰性取 `analyze_bundle_body` 并发真实 LLM 请求。
    本文件验证意图传递与素材上限，不是正文语义分析，
    故在 `body_analysis_service` 这一默认实现处 stub。
    """
    from app.models.schemas import NoteBodyAnalysis

    def fake_body(bundle):
        body = str(getattr(bundle, "raw_content", "") or "")
        return NoteBodyAnalysis(
            note_id=str(getattr(bundle, "note_id", "") or ""),
            title=str(getattr(bundle, "title", "") or ""),
            body_chars=len(body),
            body_total_chars=len(body),
            notes="test stub: body analysis isolated",
        )

    monkeypatch.setattr(
        "app.services.body_analysis_service.analyze_bundle_body", fake_body
    )


def test_subject_and_task_goal_are_distinct_in_context():
    # B2.1：无 creation_goal 时 task_goal 不得标成「创作目标」
    block = format_task_context(
        research_subject="龙珠孙悟空角色设定",
        task_goal="收集形态变化讨论素材并写分享帖",
        content_angle="形态变化",
    )
    assert "研究主题：龙珠孙悟空角色设定" in block
    assert "创作目标：" not in block
    assert "任务背景（非自动创作承诺）：收集形态变化讨论素材并写分享帖" in block
    assert "内容角度：形态变化" in block
    assert "最终创作要求：" not in block

    # 有明确创作承诺时才出现「创作目标：」
    with_goal = format_task_context(
        research_subject="龙珠孙悟空角色设定",
        task_goal="收集形态变化讨论素材并写分享帖",
        creation_goal="写一篇形态变化分享帖",
        content_angle="形态变化",
    )
    assert "创作目标：写一篇形态变化分享帖" in with_goal
    assert "不得因某词统计频次高" in with_goal


def test_merge_writing_constraints_into_task_goal_roundtrip():
    merged = merge_writing_constraints_into_task_goal(
        "基于真实讨论写分享帖", "不要使用打分表"
    )
    assert WRITING_CONSTRAINTS_HEADER in merged
    assert "不要使用打分表" in merged
    assert "基于真实讨论写分享帖" in merged
    # 清空约束 → 去掉旧块
    assert merge_writing_constraints_into_task_goal(merged, "") == "基于真实讨论写分享帖"
    # 再合并不重复堆叠
    again = merge_writing_constraints_into_task_goal(merged, "不要使用打分表")
    assert again.count(WRITING_CONSTRAINTS_HEADER) == 1
    # 纯检索类反馈不应由本函数自动写入（调用方不传即可）
    body, cons = split_writing_constraints(
        merge_writing_constraints_into_task_goal("写分享", "")
    )
    assert body == "写分享" and cons == ""
    assert strip_writing_constraints_block(merged) == "基于真实讨论写分享帖"


def test_format_task_context_surfaces_writing_constraints_separately():
    goal = merge_writing_constraints_into_task_goal(
        "写职场去留分享", "不要使用打分表；少写方法论清单"
    )
    # 无 creation_goal：纪律可独立展示，task_goal 正文不升格为创作目标
    block = format_task_context(
        research_subject="职场新人",
        task_goal=goal,
        content_angle="学不到东西",
    )
    assert "创作目标：" not in block
    assert "任务背景（非自动创作承诺）：写职场去留分享" in block
    assert "最终创作要求：不要使用打分表；少写方法论清单" in block
    assert block.count("不要使用打分表") == 1
    assert "补充检索" not in block

    confirmed = format_task_context(
        research_subject="职场新人",
        task_goal=goal,
        creation_goal="写职场去留分享",
        content_angle="学不到东西",
    )
    assert "创作目标：写职场去留分享" in confirmed
    assert "最终创作要求：不要使用打分表；少写方法论清单" in confirmed


def test_empty_intent_degrades_to_empty_context():
    assert format_task_context() == ""
    assert compose_ammo_goal() == ""
    assert not has_writing_intent()


def test_extract_from_brief_dict_without_fabricating():
    fields = extract_intent_fields(
        brief={
            "subject": "悟空人设",
            "task_goal": "写测评帖",
            "content_angle": "",
        }
    )
    assert fields["research_subject"] == "悟空人设"
    assert fields["task_goal"] == "写测评帖"
    assert fields["content_angle"] == ""
    # 空 brief 不编造
    empty = extract_intent_fields(brief={})
    assert empty["research_subject"] == "" and empty["task_goal"] == ""


def test_legacy_agent_request_defaults():
    req = AgentRunRequest(audience="大学生女性", tone="真实分享")
    assert req.research_subject == ""
    assert req.task_goal == ""
    assert req.content_angle == ""
    t = TopicGenerateRequest(
        summary="s",
        top_keywords=["跳槽"],
        top_tags=[],
        title_patterns=[],
        insight_points=["i"],
    )
    assert t.task_context == ""
    c = ContentGenerateRequest(topic="t", reason="r")
    assert c.task_context == ""


def test_ammo_goal_reaches_ranker_preferring_on_theme_notes():
    """生产路径 compose_ammo_goal 非空时，相关笔记优先于无关笔记。"""
    goal = compose_ammo_goal(
        research_subject="龙珠孙悟空角色设定",
        task_goal="收集形态讨论素材",
    )
    assert "龙珠" in goal and "形态" in goal
    notes = [
        NoteItem(
            title="什么时候是最佳的跳槽时机",
            content="职场跳槽年终奖成长空间",
            likes=9000,
            url="https://www.xiaohongshu.com/explore/" + "a" * 24,
        ),
        NoteItem(
            title="悟空超蓝形态讨论",
            content="龙珠孙悟空自在极意功形态变化",
            likes=10,
            url="https://www.xiaohongshu.com/explore/" + "b" * 24,
        ),
        NoteItem(
            title="周末火锅探店",
            content="重庆火锅必点",
            likes=100,
            url="https://www.xiaohongshu.com/explore/" + "c" * 24,
        ),
    ]
    ranked = rank_notes_for_ammo(notes, audience="二次元爱好者", goal=goal)
    assert ranked[0][1].title.startswith("悟空")
    assert all(n.title.startswith("悟空") for _, n, _ in ranked[:1])


def test_pipeline_passes_goal_and_task_context(tmp_path, monkeypatch):
    """确认意图进入 build_writing_ammo(goal=) 与 TopicGenerateRequest.task_context。"""
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    captured = {}

    def fake_ammo(notes, *, audience="", goal="", **kw):
        captured["ammo_goal"] = goal
        captured["ammo_audience"] = audience
        from app.services.writing_ammo import WritingAmmoPack

        return WritingAmmoPack(prompt_block="【写作素材包】测试")

    def fake_topics(req: TopicGenerateRequest):
        captured["task_context"] = req.task_context
        captured["top_keywords"] = list(req.top_keywords)
        return TopicGenerateResponse(
            topics=[TopicItem(title="龙珠形态分享选题", reason="紧扣确认主题")]
        )

    def fake_contents(req: ContentGenerateRequest):
        captured["content_task_context"] = req.task_context
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="t",
                    body="b" * 20,
                    hashtags=["龙珠"],
                    cta="c",
                    image_suggestion="i",
                    content_type="分享",
                )
            ]
        )

    notes = [
        NoteItem(
            title="跳槽时机",
            content="跳槽年终奖",
            likes=1,
            url="https://www.xiaohongshu.com/explore/" + "d" * 24,
        ),
        NoteItem(
            title="悟空形态",
            content="龙珠超蓝",
            likes=1,
            url="https://www.xiaohongshu.com/explore/" + "e" * 24,
        ),
    ]

    with (
        patch("app.services.agent_service.build_writing_ammo", side_effect=fake_ammo),
        patch("app.services.agent_service.generate_topics", side_effect=fake_topics),
        patch("app.services.agent_service.generate_contents", side_effect=fake_contents),
        patch("app.services.agent_service.analyze_notes") as an,
    ):
        from app.models.schemas import AnalyzeResponse

        from app.models.schemas import TitleFeatureStats

        an.return_value = AnalyzeResponse(
            total_count=2,
            summary="共分析 2 条",
            top_keywords=["跳槽", "时机", "悟空", "形态"],
            top_tags=[],
            title_patterns=[],
            insight_points=["高频含跳槽"],
            top_notes=[],
            title_feature_stats=TitleFeatureStats(
                average_title_length=10,
                titles_with_numbers=0,
                titles_with_recommendation_words=0,
                titles_with_question_marks=0,
            ),
        )
        from app.services.agent_service import run_agent_pipeline

        req = AgentRunRequest(
            audience="二次元",
            tone="真实分享",
            topic_count=1,
            content_count_per_topic=1,
            items=notes,
            research_subject="龙珠孙悟空角色设定",
            task_goal="写形态变化讨论向分享帖",
            creation_goal="写形态变化讨论向分享帖",
            content_angle="形态变化",
        )
        resp = asyncio.run(run_agent_pipeline(req))

    assert "龙珠" in captured["ammo_goal"]
    assert "形态" in captured["ammo_goal"]
    assert "研究主题：" in captured["task_context"]
    assert "创作目标：" in captured["task_context"]
    assert captured["content_task_context"] == captured["task_context"]
    # 词频仍可含无关词，但选题 mock 证明 task_context 已注入（真实纠偏靠 Prompt+LLM）
    assert "跳槽" in captured["top_keywords"]
    assert resp.results[0].topic.title.startswith("龙珠")


def test_pipeline_without_intent_still_works(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    captured = {}

    def fake_ammo(notes, *, audience="", goal="", **kw):
        captured["goal"] = goal
        from app.services.writing_ammo import WritingAmmoPack

        return WritingAmmoPack()

    def fake_topics(req: TopicGenerateRequest):
        captured["ctx"] = req.task_context
        return TopicGenerateResponse(topics=[TopicItem(title="旧选题", reason="r")])

    def fake_contents(req: ContentGenerateRequest):
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="t",
                    body="body text enough",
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
        from app.models.schemas import AnalyzeResponse

        from app.models.schemas import TitleFeatureStats

        an.return_value = AnalyzeResponse(
            total_count=1,
            summary="s",
            top_keywords=["a"],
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
                            title="样本",
                            content="正文足够长用于测试通过有用性检查" * 2,
                            likes=1,
                            url="https://www.xiaohongshu.com/explore/" + "f" * 24,
                        )
                    ],
                    topic_count=1,
                    content_count_per_topic=1,
                )
            )
        )
    assert captured["goal"] == ""
    assert captured["ctx"] == ""
    assert resp.results


def test_ammo_limits_still_hold_with_goal(tmp_path, monkeypatch):
    """⚠️ **S8 批次 4.5 · 修复一**：本测试的语义已变。

    **旧行为**：断言 `len(pack.notes) <= MAX_NOTES`（= 3）—— 即「篇数截断」。
    **新行为**：篇数截断**已取消** ⇒ 全部 5 篇都进入素材包。
    排序仍生效（与 goal 更相关的「龙珠形态」排在前面），
    但**排序不再决定「谁被丢弃」，只决定「谁排在前面」**。

    ⚠️ 这是本次改动的**直接后果**，不是顺手改动。
    """
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch, write_comment_snapshot
    from app.models.schemas import CommentAnalysisSnapshot

    notes = []
    for i in range(5):
        nid = f"{'3' * 22}{i:02d}"
        title = f"龙珠形态{i}" if i < 3 else f"跳槽{i}"
        body = ("龙珠悟空形态" if i < 3 else "跳槽年终奖") * 40
        upsert_from_fetch(
            url=f"https://www.xiaohongshu.com/explore/{nid}",
            title=title,
            raw_content=body,
            comments=[{"text": "c", "likes": 1}],
        )
        write_comment_snapshot(
            nid,
            CommentAnalysisSnapshot(
                discussion_topic="t",
                consensus="c",
                controversy="",
                audience_dislikes="",
                core_viewpoints=[],
                sentiment_trend="",
                golden_quotes=[],
            ),
        )
        notes.append(
            NoteItem(
                title=title,
                content=body,
                likes=1,
                url=f"https://www.xiaohongshu.com/explore/{nid}",
            )
        )
    pack = build_writing_ammo(
        notes,
        audience="二次元",
        goal=compose_ammo_goal(
            research_subject="龙珠",
            task_goal="形态讨论",
        ),
        allow_on_demand_analyze=False,
    )
    # ⚠️ **S8 批次 4.5 · 修复一**：不再有篇数截断 ⇒ 5 篇全进。
    assert len(pack.notes) == 5
    # 排序仍生效：与 goal 更相关的「龙珠形态」排在前面（**只影响顺序，不影响取舍**）
    assert pack.notes[0].title.startswith("龙珠形态")
    # 相关度排序**不再**意味着「不相关的被丢弃」
    assert any(n.title.startswith("跳槽") for n in pack.notes)


def test_frontend_crawl_result_shape_preserves_brief_fields():
    """模拟 localStorage 中的 SearchCrawlResponse 形状可被读出意图。"""
    payload = {
        "count": 2,
        "items": [],
        "research_brief": {
            "subject": "龙珠悟空",
            "task_goal": "角色设定研究",
            "content_angle": "形态",
        },
    }
    fields = extract_intent_fields(brief=payload["research_brief"])
    assert fields["research_subject"] == "龙珠悟空"
    assert fields["task_goal"] == "角色设定研究"
