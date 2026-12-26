"""跨笔记内容机会：证据收集、账号块、确定性兜底、管线注入（Mock）。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import (
    AgentRunRequest,
    AnalyzeResponse,
    CommentAnalysisSnapshot,
    ContentGenerateRequest,
    ContentGenerateResponse,
    ContentItem,
    NoteItem,
    TitleFeatureStats,
    TopicGenerateRequest,
    TopicGenerateResponse,
    TopicItem,
)
from app.services.content_opportunity import (
    ContentOpportunity,
    EvidenceRef,
    OpportunityPack,
    build_content_opportunities,
    format_account_for_writing,
    format_opportunities_block,
    gather_note_evidence,
    score_evidence_strength,
    _finalize_opportunities,
    _extract_focus_terms,
)
from app.services.intent_analyzer import load_account_profile
from app.services.writing_intent import (
    merge_writing_constraints_into_task_goal,
    merge_writing_context_blocks,
)


def _snap(**kw) -> CommentAnalysisSnapshot:
    base = dict(
        discussion_topic="重制画风",
        consensus="Z篇更硬朗",
        controversy="该不该重制旧内容",
        audience_dislikes="画得像贝吉塔",
        core_viewpoints=["想看人设还原", "质疑重制意义"],
        sentiment_trend="吐槽夹怀旧",
        golden_quotes=["这个犯傻就是孙的人设啊"],
    )
    base.update(kw)
    return CommentAnalysisSnapshot(**base)


def _note(nid: str, *, title="t", content="正文" * 20, likes=10) -> NoteItem:
    return NoteItem(
        title=title,
        content=content,
        likes=likes,
        url=f"https://www.xiaohongshu.com/explore/{nid}",
    )


def test_dragon_account_yaml_loads():
    profile = load_account_profile("dragon_anime_account")
    assert profile is not None
    block = format_account_for_writing(profile)
    assert "【账号定位】" in block
    assert "龙珠" in block
    assert "风格与方向参考" in block or "方向参考" in block
    # P0：不得再写成强制身份指令
    assert "你的身份" not in block
    assert "下面就是你本人" not in block
    assert "我是谁" not in block


def test_merge_writing_context_blocks_skips_empty():
    out = merge_writing_context_blocks("A", "", "  B  ")
    assert out == "A\n\nB"


def test_gather_evidence_uses_snapshot_and_comments(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch, write_comment_snapshot

    n1 = "aaaaaaaaaaaaaaaaaaaaaaaa"
    n2 = "bbbbbbbbbbbbbbbbbbbbbbbb"
    upsert_from_fetch(
        url=f"https://www.xiaohongshu.com/explore/{n1}",
        title="重制讨论帖",
        raw_content="龙珠超重制修正崩坏。" * 5,
        comments=["Z画风更好", "没必要改"],
    )
    write_comment_snapshot(n1, _snap())
    upsert_from_fetch(
        url=f"https://www.xiaohongshu.com/explore/{n2}",
        title="形态清单帖",
        raw_content="悟空形态变化一览。" * 5,
        comments=["超蓝好看吗", "自在极意功呢"],
    )

    ev = gather_note_evidence(
        [
            _note(n1, title="重制讨论帖", content="龙珠超重制"),
            _note(n2, title="形态清单帖", content="形态变化"),
        ]
    )
    assert len(ev["notes"]) == 2
    assert n1 in ev["note_ids_used"] and n2 in ev["note_ids_used"]
    assert any("争议" in f or "讨论焦点" in f for f in ev["observed_facts"])
    row2 = next(r for r in ev["notes"] if r["note_id"] == n2)
    assert "超蓝好看吗" in row2["comment_samples"]


def test_build_opportunities_no_hardcoded_fallback_card(tmp_path, monkeypatch):
    """use_llm=False 且无 LLM 机会时，不得再生成「人设/画风」硬编码兜底卡。"""
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch, write_comment_snapshot

    n1 = "cccccccccccccccccccccccc"
    n2 = "dddddddddddddddddddddddd"
    upsert_from_fetch(
        url=f"https://www.xiaohongshu.com/explore/{n1}",
        title="帖A",
        raw_content="正文A" * 10,
        comments=["评论A"],
    )
    write_comment_snapshot(n1, _snap())
    upsert_from_fetch(
        url=f"https://www.xiaohongshu.com/explore/{n2}",
        title="帖B",
        raw_content="正文B" * 10,
        comments=["评论B"],
    )
    write_comment_snapshot(n2, _snap(controversy="画风分歧"))

    pack = build_content_opportunities(
        [_note(n1, title="帖A"), _note(n2, title="帖B")],
        use_llm=False,
    )
    assert pack.opportunities == []
    assert "empty_llm_opportunities" in pack.degraded
    assert not any(
        "人设/画风" in str(o.title or "") for o in (pack.opportunities or [])
    )


def test_agent_defaults_keep_opportunity_off():
    req = AgentRunRequest(audience="大学生女性", tone="真实分享")
    assert req.account_id is None
    assert req.enable_content_opportunities is False
    assert req.opportunity_preview_id is None
    assert req.selected_opportunity_index is None


def _analysis_stub(an, n=2):
    an.return_value = AnalyzeResponse(
        total_count=n,
        summary="共分析",
        top_keywords=["龙珠"],
        top_tags=[],
        title_patterns=[],
        insight_points=["i"],
        top_notes=[],
        title_feature_stats=TitleFeatureStats(
            average_title_length=10,
            titles_with_numbers=0,
            titles_with_recommendation_words=0,
            titles_with_question_marks=0,
        ),
    )


def test_pipeline_injects_only_selected_opportunity(tmp_path, monkeypatch):
    """产品路径：preview + selected index，只注入选中条，不重跑机会分析。"""
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    monkeypatch.setattr(
        "app.services.opportunity_preview_store.PREVIEW_DIR",
        Path(tmp_path) / "opp_previews",
    )
    from app.services.opportunity_preview_store import create_opportunity_preview_record

    rec = create_opportunity_preview_record(
        opportunities=[
            {
                "index": 0,
                "title": "选中的战力站队机会",
                "audience_need": "想聊超4 vs 超蓝",
                "novelty": "讨论帖",
                "limitations": "样本小",
                "claim_type": "observed_fact",
                "evidence_strength": "medium",
                "evidence": [
                    {
                        "note_id": "n1",
                        "note_title": "形态档案",
                        "kind": "comment",
                        "text": "超4和超蓝那个强",
                    }
                ],
            },
            {
                "index": 1,
                "title": "未选中的纠错机会",
                "audience_need": "纠错",
                "novelty": "x",
                "limitations": "",
                "claim_type": "hypothesis",
                "evidence_strength": "weak",
                "evidence": [
                    {
                        "note_id": "n2",
                        "note_title": "图鉴",
                        "kind": "comment",
                        "text": "超二画错了",
                    }
                ],
            },
        ],
        account_id="dragon_anime_account",
        research_subject="龙珠",
        task_goal="写帖",
        content_angle="",
        note_ids=["n1", "n2"],
        degraded=[],
        limitations=[],
        observed_facts=[],
        pack_dict={},
    )

    captured = {}

    def fake_ammo(notes, *, audience="", goal="", **kw):
        from app.services.writing_ammo import WritingAmmoPack

        return WritingAmmoPack(prompt_block="【写作素材包】测试")

    def fake_topics(req: TopicGenerateRequest):
        captured["task_context"] = req.task_context
        return TopicGenerateResponse(
            topics=[TopicItem(title="账号向选题", reason="匹配定位")]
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
        _note("eeeeeeeeeeeeeeeeeeeeeeee", title="重制", content="龙珠重制"),
        _note("ffffffffffffffffffffffff", title="形态", content="悟空形态"),
    ]

    with (
        patch("app.services.agent_service.build_writing_ammo", side_effect=fake_ammo),
        patch("app.services.agent_service.generate_topics", side_effect=fake_topics),
        patch("app.services.agent_service.generate_contents", side_effect=fake_contents),
        patch("app.services.agent_service.analyze_notes") as an,
        patch("app.services.content_opportunity.build_content_opportunities") as build_opp,
        patch(
            "app.services.intent_analyzer.load_account_profile",
            return_value={
                "account_id": "dragon_anime_account",
                "profile": {
                    "niche": "龙珠讨论",
                    "target_audience": ["老粉"],
                    "content_directions": ["人设解读"],
                    "writing_preferences": ["口语"],
                    "constraints": ["不编造设定"],
                },
            },
        ),
    ):
        _analysis_stub(an)
        from app.services.agent_service import run_agent_pipeline

        req = AgentRunRequest(
            audience="二次元",
            tone="真实分享",
            topic_count=1,
            content_count_per_topic=1,
            items=notes,
            research_subject="龙珠孙悟空",
            task_goal="写分享帖",
            # 阶段六 A6-11 修正：本测试原本断言「【本次确认的创作任务】」，
            # 但**没有传 creation_goal** —— 前提不成立。
            # 产品语义（B2.1）：creation_goal 为空时，task_goal **不得**被
            # 升级成创作承诺，只作为「任务背景」呈现。
            # 本测试要验证的是「选中机会后 task_context 正确注入**创作目标**」，
            # 因此必须显式提供 creation_goal（= 创作目标），
            # task_goal 保留为兼容任务说明。
            creation_goal="写战力站队分析",
            account_id="dragon_anime_account",
            opportunity_preview_id=rec["preview_id"],
            selected_opportunity_index=0,
        )
        resp = asyncio.run(run_agent_pipeline(req))

    assert build_opp.call_count == 0  # 不重复分析
    ctx = captured["task_context"]
    assert "【本次确认的创作任务】" in ctx
    # 创作目标来自 creation_goal；task_goal 只作为任务背景（不冒充创作承诺）
    assert "创作目标：写战力站队分析" in ctx
    assert "【账号定位】" in ctx
    assert "【用户选中的内容机会】" in ctx
    assert "选中的战力站队机会" in ctx
    assert "超4和超蓝那个强" in ctx
    assert "未选中的纠错机会" not in ctx
    assert "【跨笔记内容机会" not in ctx  # 全量块不应出现
    # Writer 实际拿到的 task_context 在选题期 ctx 之上**追加**了策略块
    # （Strategy → Writer 接线，见 agent_service.run_shared_strategy 后的
    # merge_writing_context_blocks(task_context, strategy_block)）。
    # 因此两者不再相等；这里断言的是「选题期内容**仍在**」+「策略块已追加」。
    cctx = captured["content_task_context"]
    assert "【用户选中的内容机会】" in cctx
    assert "选中的战力站队机会" in cctx
    assert "未选中的纠错机会" not in cctx
    assert cctx.startswith(ctx) or ctx in cctx
    assert resp.results[0].topic.title == "账号向选题"


def test_pipeline_writing_constraints_in_task_goal_with_selected_opportunity(
    tmp_path, monkeypatch
):
    """research UI 并入 task_goal 的最终创作要求须进 Writer，且与选中机会块并存、不重复堆叠。"""
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    monkeypatch.setattr(
        "app.services.opportunity_preview_store.PREVIEW_DIR",
        Path(tmp_path) / "opp_previews",
    )
    from app.services.opportunity_preview_store import create_opportunity_preview_record

    rec = create_opportunity_preview_record(
        opportunities=[
            {
                "index": 0,
                "title": "学不到东西的去留",
                "audience_need": "纠结",
                "novelty": "原话对照",
                "limitations": "样本集中在单帖",
                "claim_type": "interpretation",
                "evidence_strength": "medium",
                "evidence": [
                    {
                        "note_id": "n1",
                        "note_title": "跳槽时机",
                        "kind": "comment",
                        "text": "学不到东西还要不要留",
                    }
                ],
            }
        ],
        account_id=None,
        research_subject="职场",
        task_goal="写分享",
        content_angle="",
        note_ids=["n1"],
        degraded=[],
        limitations=[],
        observed_facts=[],
        pack_dict={},
    )
    captured = {}

    def fake_ammo(*a, **k):
        from app.services.writing_ammo import WritingAmmoPack

        return WritingAmmoPack(prompt_block="【写作素材包】")

    def fake_topics(req: TopicGenerateRequest):
        captured["task_context"] = req.task_context
        return TopicGenerateResponse(topics=[TopicItem(title="t", reason="r")])

    def fake_contents(req: ContentGenerateRequest):
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="t",
                    body="b" * 20,
                    hashtags=[],
                    cta="c",
                    image_suggestion="i",
                    content_type="分享",
                )
            ]
        )

    merged_goal = merge_writing_constraints_into_task_goal(
        "基于真实讨论写去留分享", "不要使用打分表"
    )
    with (
        patch("app.services.agent_service.build_writing_ammo", side_effect=fake_ammo),
        patch("app.services.agent_service.generate_topics", side_effect=fake_topics),
        patch("app.services.agent_service.generate_contents", side_effect=fake_contents),
        patch("app.services.agent_service.analyze_notes") as an,
    ):
        _analysis_stub(an)
        from app.services.agent_service import run_agent_pipeline

        asyncio.run(
            run_agent_pipeline(
                AgentRunRequest(
                    audience="职场新人",
                    tone="真实分享",
                    topic_count=1,
                    content_count_per_topic=1,
                    items=[_note("gggggggggggggggggggggggg", title="跳槽", content="学不到")],
                    research_subject="职场新人成长",
                    task_goal=merged_goal,
                    # 阶段六 A6-11 修正：同 test_pipeline_injects_only_selected_opportunity。
                    # creation_goal 为空 → task_goal 只作「任务背景」，
                    # 不会被标成「创作目标：」行。原断言要验证的是
                    # 「最终创作要求须进 Writer，且与选中机会块并存、不重复堆叠」，
                    # 因此显式给出创作目标，task_goal 保持合并后的兼容说明。
                    creation_goal="基于真实讨论写去留分享",
                    opportunity_preview_id=rec["preview_id"],
                    selected_opportunity_index=0,
                )
            )
        )

    ctx = captured["task_context"]
    assert "最终创作要求：不要使用打分表" in ctx
    # 创作目标来自 creation_goal（显式创作承诺）
    assert "创作目标：基于真实讨论写去留分享" in ctx
    # task_goal 与 creation_goal 同文时**不重复输出**任务背景行
    # （见 writing_intent.format_task_context：goal_body != c_goal 才另起一行）
    assert "任务背景（旧 task_goal，非创作承诺）" not in ctx
    # 纪律只出现一次 —— 不重复堆叠
    assert ctx.count("不要使用打分表") == 1
    assert ctx.count("创作目标：基于真实讨论写去留分享") == 1
    assert "【用户选中的内容机会】" in ctx
    assert "学不到东西的去留" in ctx
    assert "补充检索某类用户" not in ctx


def test_pipeline_skip_opportunity_still_keeps_writing_constraints(tmp_path, monkeypatch):
    """跳过机会时，并入 task_goal 的最终创作要求仍须进入 task_context。"""
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    captured = {}

    def fake_ammo(*a, **k):
        from app.services.writing_ammo import WritingAmmoPack

        return WritingAmmoPack(prompt_block="")

    def fake_topics(req: TopicGenerateRequest):
        captured["task_context"] = req.task_context
        return TopicGenerateResponse(topics=[TopicItem(title="t", reason="r")])

    def fake_contents(req: ContentGenerateRequest):
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="t",
                    body="b" * 20,
                    hashtags=[],
                    cta="c",
                    image_suggestion="i",
                    content_type="分享",
                )
            ]
        )

    goal = merge_writing_constraints_into_task_goal("写分享帖", "不要使用打分表")
    with (
        patch("app.services.agent_service.build_writing_ammo", side_effect=fake_ammo),
        patch("app.services.agent_service.generate_topics", side_effect=fake_topics),
        patch("app.services.agent_service.generate_contents", side_effect=fake_contents),
        patch("app.services.agent_service.analyze_notes") as an,
    ):
        _analysis_stub(an)
        from app.services.agent_service import run_agent_pipeline

        asyncio.run(
            run_agent_pipeline(
                AgentRunRequest(
                    audience="a",
                    tone="真实分享",
                    topic_count=1,
                    content_count_per_topic=1,
                    items=[_note("hhhhhhhhhhhhhhhhhhhhhhhh")],
                    research_subject="主题",
                    task_goal=goal,
                    # 跳过：不传 preview / selected
                )
            )
        )
    ctx = captured["task_context"]
    assert "最终创作要求：不要使用打分表" in ctx
    assert "【用户选中的内容机会】" not in ctx


def test_agent_run_without_selected_opportunity_has_no_opportunity_block(tmp_path, monkeypatch):
    """Assisted 可不传机会卡；写稿上下文不得强塞机会块。"""
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    captured = {}

    def fake_ammo(notes, *, audience="", goal="", **kw):
        from app.services.writing_ammo import WritingAmmoPack

        return WritingAmmoPack(prompt_block="")

    def fake_topics(req: TopicGenerateRequest):
        captured["task_context"] = req.task_context
        return TopicGenerateResponse(topics=[TopicItem(title="跳过选题", reason="r")])

    def fake_contents(req: ContentGenerateRequest):
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="t",
                    body="b" * 20,
                    hashtags=[],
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
        patch("app.services.content_opportunity.build_content_opportunities") as build_opp,
    ):
        _analysis_stub(an, 1)
        from app.services.agent_service import run_agent_pipeline

        asyncio.run(
            run_agent_pipeline(
                AgentRunRequest(
                    items=[_note("hhhhhhhhhhhhhhhhhhhhhhhh")],
                    topic_count=1,
                    content_count_per_topic=1,
                    research_subject="主题",
                    task_goal="目标",
                    skipped_opportunity=True,
                )
            )
        )

    assert build_opp.call_count == 0
    assert "【用户选中的内容机会】" not in (captured["task_context"] or "")


def test_pipeline_without_flag_skips_opportunity(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    captured = {}

    def fake_ammo(notes, *, audience="", goal="", **kw):
        from app.services.writing_ammo import WritingAmmoPack

        return WritingAmmoPack(prompt_block="")

    def fake_topics(req: TopicGenerateRequest):
        captured["task_context"] = req.task_context
        return TopicGenerateResponse(topics=[TopicItem(title="旧路径选题", reason="r")])

    def fake_contents(req: ContentGenerateRequest):
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="t",
                    body="b" * 20,
                    hashtags=[],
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
        patch("app.services.content_opportunity.build_content_opportunities") as opp,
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
                average_title_length=1,
                titles_with_numbers=0,
                titles_with_recommendation_words=0,
                titles_with_question_marks=0,
            ),
        )
        from app.services.agent_service import run_agent_pipeline

        asyncio.run(
            run_agent_pipeline(
                AgentRunRequest(
                    items=[_note("gggggggggggggggggggggggg")],
                    topic_count=1,
                    content_count_per_topic=1,
                    research_subject="主题",
                    task_goal="目标",
                )
            )
        )

    assert opp.call_count == 0
    assert "【跨笔记内容机会" not in (captured["task_context"] or "")
    assert "【账号定位】" not in (captured["task_context"] or "")


def test_preview_request_feedback_optional_default_empty():
    from app.models.schemas import ContentOpportunityPreviewRequest

    req = ContentOpportunityPreviewRequest(items=[])
    assert req.user_feedback == ""


def test_extract_focus_keeps_chaolan_anchor():
    """长短语不得吞掉「超蓝」锚点，否则专题丢弃闸门无法命中标题。"""
    terms = _extract_focus_terms(
        "《龙珠》中孙悟空的角色设定与形态变化，重点补充超蓝相关讨论",
        "补充超蓝相关讨论，少写全形态清单",
        "聚焦超蓝形态的设定、表现与粉丝争议/共鸣点",
    )
    assert "超蓝" in terms


def test_score_strength_same_note_comment_plus_snapshot_not_strong():
    """龙珠病灶：同帖短评 + 带「争议」的 snapshot 不得抬升；snapshot 非独立来源。"""
    opp = ContentOpportunity(
        title="超蓝到底强不强？从「超4和超蓝哪个强」聊起",
        audience_need="粉丝想讨论超蓝战力",
        evidence=[
            EvidenceRef(
                "695fd1ed000000002202c8c9",
                "形态档案",
                "comment",
                "超4和超蓝那个强",
            ),
            EvidenceRef(
                "695fd1ed000000002202c8c9",
                "形态档案",
                "snapshot",
                "争议：关于超4与超蓝谁更强存在战力对比分歧",
            ),
        ],
        claim_type="interpretation",
    )
    strength = score_evidence_strength(opp, focus_terms=["超蓝", "SSB"])
    assert strength == "weak"


def test_finalize_drops_snapshot_only_topical_under_strict_feedback():
    """严格反馈：短评附带 + snapshot「争议」不得保住超蓝专题主推。"""
    pack = OpportunityPack()
    opp = ContentOpportunity(
        title="超蓝到底强不强？从「超4和超蓝哪个强」这条评论切入",
        audience_need="对超蓝战力定位的分歧",
        evidence=[
            EvidenceRef(
                "695fd1ed000000002202c8c9",
                "龙珠:悟空进化史，全形态进化档案",
                "comment",
                "超4和超蓝那个强",
            ),
            EvidenceRef(
                "695fd1ed000000002202c8c9",
                "龙珠:悟空进化史，全形态进化档案",
                "snapshot",
                "争议：关于超4与超蓝谁更强存在战力对比分歧",
            ),
        ],
        claim_type="interpretation",
        limitations="仅一条评论",
    )
    kept = _finalize_opportunities(
        [opp],
        pack=pack,
        focus_terms=["超蓝", "SSB"],
        user_feedback="不要把偶然提及当成专题证据；证据不足就写明，不要硬凑战力对比选题。",
    )
    assert kept == []
    assert any("dropped_incidental_topical" in d for d in pack.degraded)


def test_single_raw_direct_comment_can_be_medium_not_strong():
    """一条充分的 raw 评论可支持有限陈述（medium），不因缺第二帖而清空。"""
    opp = ContentOpportunity(
        title="学不到东西还要不要留",
        audience_need="纠结去留",
        evidence=[
            EvidenceRef(
                "n1",
                "跳槽时机",
                "comment",
                "除了没什么成长空间而且学不到什么东西以外，我现在这份工作很好，五险一金双休，朝九晚五，上班不忙，但也就六七千，还要跳吗",
            ),
        ],
        claim_type="interpretation",
    )
    assert score_evidence_strength(opp, focus_terms=["学不到", "跳槽"]) == "medium"


def test_score_strength_two_notes_direct_can_be_strong():
    opp = ContentOpportunity(
        title="学不到东西还要不要留",
        audience_need="纠结去留",
        evidence=[
            EvidenceRef(
                "n1",
                "跳槽时机",
                "comment",
                "除了没什么成长空间而且学不到什么东西以外，我现在这份工作很好，五险一金双休，朝九晚五，上班不忙，但也就六七千，还要跳吗",
            ),
            EvidenceRef(
                "n2",
                "另一帖",
                "comment",
                "我每天上班很痛苦就是因为学不到东西，但是跳槽时间太短，准备干到年后再走",
            ),
        ],
        claim_type="observed_fact",
    )
    assert score_evidence_strength(opp, focus_terms=["学不到", "跳槽"]) == "strong"


def test_universal_claim_cannot_be_strong_on_thin_evidence():
    opp = ContentOpportunity(
        title="大家都觉得学不到就该走",
        audience_need="普遍认为没成长就离开",
        evidence=[
            EvidenceRef("n1", "t", "comment", "学不到东西我就走了，这家没前途"),
        ],
        claim_type="observed_fact",
    )
    assert score_evidence_strength(opp, focus_terms=["学不到"]) == "weak"


def test_finalize_drops_incidental_topical_when_feedback_strict():
    pack = OpportunityPack()
    opp = ContentOpportunity(
        title="超蓝专题：粉丝到底怎么看超级赛亚人蓝色",
        audience_need="想看超蓝讨论",
        evidence=[
            EvidenceRef(
                "n1",
                "重制帖",
                "comment",
                "我都不敢想黑悟空重制 桃红和超蓝有多帅",
            )
        ],
        claim_type="interpretation",
        limitations="",
    )
    kept = _finalize_opportunities(
        [opp],
        pack=pack,
        focus_terms=["超蓝", "超级赛亚人蓝色"],
        user_feedback="不要把偶然提及当成专题证据，证据不足就说明。",
    )
    assert kept == []
    assert any("dropped_incidental_topical" in d for d in pack.degraded)


def test_finalize_caps_strong_when_limitations_admit_insufficiency():
    pack = OpportunityPack()
    # 两帖直接证据本可 strong，但 limitations 已承认不足 → 应封顶
    opp = ContentOpportunity(
        title="学不到东西的去留选择",
        audience_need="纠结",
        evidence=[
            EvidenceRef(
                "n1",
                "a",
                "comment",
                "学不到东西而且也没高薪，那何必留下来呢真的很无意义",
            ),
            EvidenceRef(
                "n2",
                "b",
                "comment",
                "入职后一直学不到东西，我在考虑要不要跳槽换环境",
            ),
        ],
        claim_type="interpretation",
        limitations="现有材料无法支持普遍结论，样本极少",
    )
    kept = _finalize_opportunities(
        [opp],
        pack=pack,
        focus_terms=["学不到", "跳槽"],
        user_feedback="",
    )
    assert len(kept) == 1
    assert kept[0].evidence_strength != "strong"


def test_build_opportunities_passes_user_feedback_to_llm(tmp_path, monkeypatch):
    """有反馈时必须进入 LLM 变量；空反馈时兼容旧路径。"""
    import json

    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    from app.services.note_bundle_store import upsert_from_fetch, write_comment_snapshot

    n1, n2 = "aaaaaaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbbbbbb"
    upsert_from_fetch(
        url=f"https://www.xiaohongshu.com/explore/{n1}",
        title="帖A",
        raw_content="正文A" * 10,
        comments=["评论A"],
    )
    write_comment_snapshot(n1, _snap())
    upsert_from_fetch(
        url=f"https://www.xiaohongshu.com/explore/{n2}",
        title="帖B",
        raw_content="正文B" * 10,
        comments=["评论B"],
    )
    write_comment_snapshot(n2, _snap(controversy="画风分歧"))

    captured = {}

    class FakeChain:
        def invoke(self, vars):
            captured["vars"] = vars
            return json.dumps(
                {
                    "opportunities": [
                        {
                            "title": "按反馈调整的角度",
                            "audience_need": "need",
                            "claim_type": "interpretation",
                            "novelty": "n",
                            "limitations": "lim",
                            "evidence": [
                                {
                                    "note_id": n1,
                                    "note_title": "帖A",
                                    "kind": "comment",
                                    "text": "评论A",
                                }
                            ],
                        }
                    ],
                    "limitations": [],
                },
                ensure_ascii=False,
            )

        def __or__(self, other):
            return self

    class PipeStart:
        def __or__(self, other):
            return FakeChain()

    with patch(
        "app.services.content_opportunity.ChatPromptTemplate.from_template",
        return_value=PipeStart(),
    ), patch("app.services.content_opportunity._build_llm", return_value=object()), patch(
        "app.services.content_opportunity.StrOutputParser", return_value=object()
    ):
        pack = build_content_opportunities(
            [_note(n1, title="帖A"), _note(n2, title="帖B")],
            user_feedback="更聚焦表情争议，少写清单",
            use_llm=True,
        )
    assert any("用户研究反馈" in x for x in pack.limitations)
    assert pack.opportunities
    assert captured["vars"]["user_feedback_block"] == "更聚焦表情争议，少写清单"

    pack2 = build_content_opportunities(
        [_note(n1, title="帖A"), _note(n2, title="帖B")],
        use_llm=False,
    )
    assert not any("用户研究反馈" in x for x in pack2.limitations)

