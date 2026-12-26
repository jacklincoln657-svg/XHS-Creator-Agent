# -*- coding: utf-8 -*-
"""阶段 B2：目标分离机制接通（离线；证明下游读哪个字段）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from app.models.schemas import (
    AgentRunRequest,
    AnalyzeResponse,
    ContentGenerateRequest,
    ContentGenerateResponse,
    ContentItem,
    CreationHandoffRecord,
    NoteItem,
    OpportunityCandidate,
    ResearchBrief,
    TitleFeatureStats,
    TopicGenerateRequest,
    TopicGenerateResponse,
    TopicItem,
)
from app.services.research import handoff_store
from app.services.research import research_authorization
from app.services.research.creation_commit import bind_creation_commit_task
from app.services.research_need_assessment import render_assessment_prompt
from app.services.writing_intent import (
    compose_ammo_goal,
    extract_goal_fields_from_brief,
    format_intent_pack_block,
    format_task_context,
)


# ── fixtures: 场景样例 ──────────────────────────────────────────────


def _zelda_mixed_brief(**extra) -> dict:
    """A：王国之泪入门——创作与研究混合；旧 content_angle 带污染。"""
    base = {
        "status": "ready",
        "assistant_reply": "方向清楚了。",
        "subject": "《塞尔达传说：王国之泪》",
        "domain": "主机游戏",
        "creation_goal": "面向新玩家介绍游戏玩法",
        "research_request": "核实官方玩法和相关资料",
        "task_goal": (
            "我想写一篇新玩家入门介绍，请帮我核实官方玩法和相关资料，"
            "不要将玩家猜测写成官方设定。"
        ),
        "content_angle": (
            "新玩家入门向：官方信息核实 + 玩法介绍，强调官方资料与玩家猜测的边界。"
        ),
        "search_keywords": ["王国之泪 新手入门"],
        "confidence": "high",
    }
    base.update(extra)
    return base


def _debunk_brief() -> dict:
    """B：明确辟谣——辨析可以是创作主轴。"""
    return {
        "status": "ready",
        "assistant_reply": "可以写辟谣。",
        "subject": "王国之泪滑翔伞获取",
        "task_goal": "写一篇辟谣帖对照官方与攻略说法",
        "creation_goal": "辨析『时之神殿直接送滑翔伞』是否属实",
        "research_request": "核实官方或游戏内关于滑翔伞获取的说明",
        "content_angle": "官方流程 vs 攻略说法对照",
        "search_keywords": ["滑翔伞"],
        "confidence": "high",
    }


def _character_brief() -> dict:
    """C：人物分析——外部事实服务分析，不替换目标。"""
    return {
        "status": "ready",
        "assistant_reply": "ok",
        "subject": "小说《萨宁》主人公",
        "creation_goal": "分析萨宁的人物弧光与读者共鸣点",
        "research_request": "补充作者背景与出版年份等可核验事实",
        "task_goal": "写人物分析帖，可核实作者与出版信息",
        "content_angle": "人物弧光",
        "search_keywords": ["萨宁 人物"],
        "confidence": "high",
    }


def _history_brief() -> dict:
    """D：历史科普——研究资料服务科普目标。"""
    return {
        "status": "ready",
        "assistant_reply": "ok",
        "subject": "丝绸之路",
        "creation_goal": "给普通读者写一篇丝绸之路入门科普",
        "research_request": "核实主要路线与朝代背景资料",
        "task_goal": "科普丝绸之路，核实基础史料",
        "content_angle": "路线与物产",
        "search_keywords": ["丝绸之路 科普"],
        "confidence": "high",
    }


def _pure_research_brief() -> dict:
    """F：纯研究——不强制 creation_goal。"""
    return {
        "status": "ready",
        "assistant_reply": "先摸底。",
        "subject": "王国之泪新玩家评价",
        "creation_goal": "",
        "research_request": "梳理新玩家最常提到的入门坑点",
        "task_goal": "搜集新玩家真实评价与吐槽",
        "content_angle": "入门吐槽",
        "search_keywords": ["王国之泪 新手"],
        "confidence": "medium",
    }


# ── A/B/C/D/F：写稿上下文读哪个字段 ───────────────────────────────


def test_a_zelda_creation_goal_controls_axis_not_polluted_angle():
    brief = _zelda_mixed_brief()
    fields = extract_goal_fields_from_brief(brief)
    assert fields["creation_goal"] == "面向新玩家介绍游戏玩法"
    assert "核实" in fields["research_request"]
    assert "官方资料与玩家猜测" in fields["content_angle"]

    block = format_task_context(
        research_subject=fields["research_subject"],
        task_goal=fields["task_goal"],
        content_angle=fields["content_angle"],
        creation_goal=fields["creation_goal"],
        research_request=fields["research_request"],
        writing_constraints="不要将玩家猜测写成官方设定",
    )
    # 创作主轴 = creation_goal，不是污染 angle
    assert "创作目标：面向新玩家介绍游戏玩法" in block
    assert "研究请求：核实官方玩法和相关资料" in block
    assert "最终创作要求：不要将玩家猜测写成官方设定" in block
    assert "任务背景（旧 task_goal，非创作承诺）" in block
    assert "不得单独将研究方法/核验过程升级为文章主题" in block
    # angle 仍可见但不标成创作目标行
    assert "内容角度：" in block and "官方信息核实" in block
    assert block.index("创作目标：面向新玩家") < block.index("内容角度：")

    ammo = compose_ammo_goal(
        research_subject=fields["research_subject"],
        task_goal=fields["task_goal"],
        content_angle=fields["content_angle"],
        creation_goal=fields["creation_goal"],
    )
    assert "面向新玩家介绍游戏玩法" in ammo
    # 有 creation_goal 时不把污染 angle 拼进 ammo 主轴
    assert "官方资料与玩家猜测的边界" not in ammo


def test_b_debunk_may_keep_verification_as_creation_axis():
    brief = _debunk_brief()
    block = format_task_context(
        **{
            **{k: v for k, v in extract_goal_fields_from_brief(brief).items() if k != "research_subject"},
            "research_subject": brief["subject"],
            "writing_constraints": "",
        }
    )
    assert "创作目标：辨析" in block
    assert "研究请求：核实" in block
    # 辟谣场景下 angle 含对照说法仍合法出现
    assert "对照" in block or "辨析" in block


def test_c_character_analysis_not_replaced_by_research_request():
    brief = _character_brief()
    fields = extract_goal_fields_from_brief(brief)
    block = format_task_context(
        research_subject=fields["research_subject"],
        task_goal=fields["task_goal"],
        content_angle=fields["content_angle"],
        creation_goal=fields["creation_goal"],
        research_request=fields["research_request"],
    )
    assert "创作目标：分析萨宁的人物弧光" in block
    assert "研究请求：补充作者背景" in block
    assert "研究请求只指导查证" in block
    # 研究请求不得冒充创作目标行
    assert "创作目标：补充作者背景" not in block


def test_d_history_research_serves_creation_goal():
    brief = _history_brief()
    fields = extract_goal_fields_from_brief(brief)
    block = format_task_context(
        research_subject=fields["research_subject"],
        task_goal=fields["task_goal"],
        content_angle=fields["content_angle"],
        creation_goal=fields["creation_goal"],
        research_request=fields["research_request"],
    )
    assert "创作目标：给普通读者写一篇丝绸之路入门科普" in block
    assert "研究请求：核实主要路线" in block
    ammo = compose_ammo_goal(
        research_subject=fields["research_subject"],
        creation_goal=fields["creation_goal"],
        task_goal=fields["task_goal"],
    )
    assert "入门科普" in ammo


def test_f_pure_research_creation_goal_empty_ok():
    brief = _pure_research_brief()
    fields = extract_goal_fields_from_brief(brief)
    assert fields["creation_goal"] == ""
    assert fields["research_request"]
    block = format_task_context(
        research_subject=fields["research_subject"],
        task_goal=fields["task_goal"],
        content_angle=fields["content_angle"],
        creation_goal=fields["creation_goal"],
        research_request=fields["research_request"],
    )
    # B2.1：无 creation_goal → 不得把 task_goal 标成创作目标；研究请求独立
    assert "创作目标：" not in block
    assert "任务背景（非自动创作承诺）：搜集新玩家真实评价与吐槽" in block
    assert "研究请求：梳理新玩家最常提到的入门坑点" in block
    rb = ResearchBrief.model_validate(brief)
    assert rb.creation_goal == ""


# ── G：历史 Handoff 无新字段仍可工作 ───────────────────────────────


def test_g_legacy_handoff_record_defaults_empty_new_fields():
    legacy = {
        "handoff_id": "a" * 32,
        "research_session_id": "b" * 32,
        "research_brief": {
            "status": "ready",
            "assistant_reply": "ok",
            "subject": "旧主题",
            "task_goal": "旧任务",
            "search_keywords": ["旧"],
            "confidence": "low",
        },
        "evidence_refs": {},
        "constraints": "少写方法论",
        "confirmed_at": "2026-01-01T00:00:00+00:00",
    }
    rec = CreationHandoffRecord.model_validate(legacy)
    assert rec.creation_goal == ""
    assert rec.research_request == ""
    assert rec.writing_constraints == ""
    assert rec.constraints == "少写方法论"
    assert rec.research_brief and rec.research_brief.task_goal == "旧任务"

    # B2.1：无 creation_goal 时不把 task_goal 标成创作目标；纪律仍独立
    block = format_task_context(
        research_subject="旧主题",
        task_goal="旧任务",
        writing_constraints=rec.constraints,
    )
    assert "创作目标：旧任务" not in block
    assert "任务背景（非自动创作承诺）：旧任务" in block
    assert "最终创作要求：少写方法论" in block


def test_handoff_create_persists_split_fields(tmp_path, monkeypatch):
    from app.services.research import session_store
    from app.services.research.run_store import create_run_record, new_run_id, save_result

    sdir = tmp_path / "research_sessions"
    hdir = tmp_path / "creation_handoffs"
    rdir = tmp_path / "research_runs"
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", rdir)

    rid = new_run_id()
    brief = _zelda_mixed_brief()
    create_run_record(run_id=rid, request_payload={}, research_brief=brief)
    save_result(
        rid,
        {
            "target_count": 1,
            "count": 1,
            "used_keywords": ["入门"],
            "items": [
                {
                    "title": "王国之泪新手",
                    "content": "玩法",
                    "url": "https://www.xiaohongshu.com/explore/" + "e" * 24,
                    "likes": 1,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                }
            ],
        },
    )
    sess = session_store.create_session(user_goal_raw="王国之泪入门")
    sid = sess["research_session_id"]
    session_store.patch_session(
        sid,
        {
            "research_brief": brief,
            "stage": "materials_ready",
            "append_run_id": rid,
            "material_refs": {
                "run_id": rid,
                "run_ids": [rid],
                "note_ids": ["e" * 24],
                "notes": [
                    {
                        "note_id": "e" * 24,
                        "crawl_phase": "targeted",
                        "selected_for_writing": True,
                        "run_id": rid,
                    }
                ],
            },
            "intent_pack": {
                "confirmed_title": "新玩家玩法入门",
                "confirmed_angle": "四项能力用途",
                "writing_constraints": "不要将玩家猜测写成官方设定",
            },
        },
    )
    # ── S8 批次 4 / 4.5 门禁对齐（2026-12-03）──────────────────────────
    # ⚠️ 本测试测的是「Handoff 拆分字段：creation_goal 归 Brief、
    #    research_request / writing_constraints 分开」⇒ 必须先过
    #    「当前任务创作承诺」门禁才能走到被测逻辑。
    # ⚠️ `intent_pack.confirmed_title` 存在 ⇒ 走 ②-b 分支
    #    ⇒ **必须**把承诺绑定到当前任务。
    task_id = "task_test_b2"
    direction = "新玩家玩法入门"
    rec = session_store.load_session(sid)
    rec["research_task_id"] = task_id
    rec["research_authorization"] = research_authorization.build_authorization(
        granted=True,
        task_id=task_id,
        run_id=rid,
        material_mode="new_crawl",
        source="test",
    )
    rec["intent_pack"] = bind_creation_commit_task(
        {
            "confirmed_title": direction,
            "confirmed_angle": "四项能力用途",
            "writing_constraints": "不要将玩家猜测写成官方设定",
        },
        task_id=task_id,
        fresh=True,
    )
    rec["deep_dive"] = {"direction": direction, "task_id": task_id}
    session_store.save_session(rec)

    rec = handoff_store.create_handoff_from_session(sid, constraints="")
    # P2-A：handoff.creation_goal 保留 Brief 用户承诺；IntentPack 不覆盖
    assert rec["creation_goal"] == "面向新玩家介绍游戏玩法"
    assert "核实官方玩法" in rec["research_request"]
    assert "不要将玩家猜测写成官方设定" in rec["writing_constraints"]
    assert rec["constraints"] == rec["writing_constraints"]
    assert (rec["research_brief"] or {}).get("creation_goal") == "面向新玩家介绍游戏玩法"
    assert "官方资料与玩家猜测" in (rec["research_brief"] or {}).get("content_angle", "")
    assert (rec.get("intent_pack") or {}).get("confirmed_title") == "新玩家玩法入门"

    validated = CreationHandoffRecord.model_validate(rec)
    assert validated.creation_goal == "面向新玩家介绍游戏玩法"
    assert validated.research_request


# ── Assessment：优先 research_request + creation_goal ─────────────


def test_assessment_prompt_surfaces_split_fields():
    from app.services.research_need_assessment import load_assessment_prompt

    template = load_assessment_prompt()
    rendered = render_assessment_prompt(
        template,
        topic="王国之泪",
        angle="污染角度：官方与攻略边界",
        task_goal="兼容总线含核实与入门",
        creation_goal="面向新玩家介绍游戏玩法",
        research_request="核实官方玩法和相关资料",
        material_summary="(无)",
        material_claims="(无)",
        comment_leads="(无)",
        existing_facts="(无)",
        open_gaps="(无)",
        trigger_hint="(无命中)",
    )
    assert "【创作目标 creation_goal（可空）】" in rendered
    assert "面向新玩家介绍游戏玩法" in rendered
    assert "【研究请求 research_request（可空；用户意图层，不是 targets）】" in rendered
    assert "核实官方玩法和相关资料" in rendered
    # 阶段六 A6-11 修正：断言按**语义**更新，不再匹配旧版整句。
    #
    # 旧 prompt 把本测试输入里的题材词「官方与攻略边界」硬编码进了规则条文
    # （"不要把「核验过程/官方与攻略边界」自动当成文章主题缺口"），
    # 新版改为**通用表述** + 例外条款，泛化性更好。
    #
    # 本测试要验证的语义（拆成 3 条，各自独立成立）：
    # ① 规则必须要求「核验过程」不得自动升格为文章主题；
    # ② 必须有「creation_goal 约束相关性」的限定；
    # ③ 必须保留「辨析/辟谣类交付」这一例外（否则会误杀辟谣选题）。
    assert "不要把「核验过程」自动当成文章主题" in rendered
    assert "研究是为完成创作交付" in rendered
    assert "除非 creation_goal 本身就是辨析/辟谣类交付" in rendered
    # 反向护栏：**prompt 模板**不得硬编码题材词（本测试的 angle 是输入，
    # 出现在 rendered 里是正常的；模板里出现才是问题）。
    assert "官方与攻略边界" not in template


def test_writing_ammo_passes_creation_and_research_into_assess(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    captured = {}

    def fake_assess(**kwargs):
        captured.update(kwargs)
        from app.models.external_facts import DECISION_SKIP
        from app.services.research_need_assessment import ResearchNeedAssessmentResult

        return ResearchNeedAssessmentResult(
            ok=True, decision=DECISION_SKIP, reason="test"
        )

    with patch(
        "app.services.research_need_assessment.assess_research_need",
        side_effect=fake_assess,
    ):
        from app.services.writing_ammo import build_writing_ammo

        build_writing_ammo(
            [],
            topic="王国之泪",
            angle="官方与攻略边界",
            task_goal="入门+核实混合",
            creation_goal="面向新玩家介绍游戏玩法",
            research_request="核实官方玩法",
            enable_external_research=True,
        )

    assert captured.get("creation_goal") == "面向新玩家介绍游戏玩法"
    assert captured.get("research_request") == "核实官方玩法"
    assert captured.get("task_goal") == "入门+核实混合"


# ── Assisted / Direct 组装：证明消费字段 ───────────────────────────


def test_assisted_pipeline_uses_creation_goal_in_task_context(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", Path(tmp_path) / "notes")
    captured = {}

    def fake_ammo(notes, *, audience="", goal="", **kw):
        captured["ammo_goal"] = goal
        captured["ammo_creation_goal"] = kw.get("creation_goal", "")
        captured["ammo_research_request"] = kw.get("research_request", "")
        from app.services.writing_ammo import WritingAmmoPack

        return WritingAmmoPack(prompt_block="【写作素材包】测试")

    def fake_topics(req: TopicGenerateRequest):
        captured["task_context"] = req.task_context
        return TopicGenerateResponse(
            topics=[TopicItem(title="新玩家玩法入门", reason="紧扣创作目标")]
        )

    def fake_contents(req: ContentGenerateRequest):
        captured["content_task_context"] = req.task_context
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="t",
                    body="b" * 20,
                    hashtags=["塞尔达"],
                    cta="c",
                    image_suggestion="i",
                    content_type="分享",
                )
            ]
        )

    notes = [
        NoteItem(
            title="王国之泪新手",
            content="玩法介绍足够长用于测试通过有用性检查" * 2,
            likes=1,
            url="https://www.xiaohongshu.com/explore/" + "a" * 24,
        )
    ]
    with (
        patch("app.services.agent_service.build_writing_ammo", side_effect=fake_ammo),
        patch("app.services.agent_service.generate_topics", side_effect=fake_topics),
        patch("app.services.agent_service.generate_contents", side_effect=fake_contents),
        patch("app.services.agent_service.analyze_notes") as an,
    ):
        an.return_value = AnalyzeResponse(
            total_count=1,
            summary="s",
            top_keywords=["玩法"],
            top_tags=[],
            title_patterns=[],
            insight_points=[],
            top_notes=[],
            title_feature_stats=TitleFeatureStats(
                average_title_length=8,
                titles_with_numbers=0,
                titles_with_recommendation_words=0,
                titles_with_question_marks=0,
            ),
        )
        from app.services.agent_service import run_agent_pipeline

        brief = _zelda_mixed_brief()
        resp = asyncio.run(
            run_agent_pipeline(
                AgentRunRequest(
                    audience="游戏玩家",
                    tone="真实分享",
                    topic_count=1,
                    content_count_per_topic=1,
                    items=notes,
                    research_subject=brief["subject"],
                    task_goal=brief["task_goal"],
                    creation_goal=brief["creation_goal"],
                    research_request=brief["research_request"],
                    content_angle=brief["content_angle"],
                    writing_constraints="不要将玩家猜测写成官方设定",
                )
            )
        )

    assert "面向新玩家介绍游戏玩法" in captured["ammo_goal"]
    assert "官方资料与玩家猜测的边界" not in captured["ammo_goal"]
    assert captured["ammo_creation_goal"] == brief["creation_goal"]
    assert captured["ammo_research_request"] == brief["research_request"]
    ctx = captured["task_context"]
    assert "创作目标：面向新玩家介绍游戏玩法" in ctx
    assert "研究请求：核实官方玩法和相关资料" in ctx
    assert "最终创作要求：不要将玩家猜测写成官方设定" in ctx
    # 纪律未再被拼进「创作目标：」行
    assert "创作目标：不要将玩家猜测" not in ctx
    assert resp.results


def test_direct_assembly_keeps_legacy_when_no_new_fields():
    from app.services.direct.writer_service import build_agent_request_for_direct_task

    snap = {
        "index": 0,
        "title": "直接写人物分析",
        "angle": "人物弧光",
        "audience_need": "想看人物解读",
        "novelty": "少见切口",
        "evidence_note_ids": [],
        "limitations": "样本有限",
        "writer_opportunity_block": "【确认】人物分析",
    }
    rec = {
        "subject": "萨宁",
        "user_goal": "写人物分析",
        "content_angle": "原始角度",
        "writing_constraints": "少清单",
        "angle_snapshot": snap,
        "research_brief": {
            "subject": "萨宁",
            "task_goal": "写人物分析",
            # 无 creation_goal / research_request
        },
    }
    req = build_agent_request_for_direct_task(
        rec,
        notes=[
            NoteItem(
                title="n",
                content="正文" * 20,
                likes=1,
                url="https://www.xiaohongshu.com/explore/" + "b" * 24,
            )
        ],
    )
    assert req.task_goal == "写人物分析"
    # P2-A：旧 Direct 无 Brief.creation_goal 时保持为空；确认快照不填入承诺
    assert req.creation_goal == ""
    assert req.research_request == ""
    assert req.writing_constraints == "少清单"
    assert req.content_angle == "人物弧光"  # 确认快照优先


def test_direct_assembly_passthrough_when_brief_has_split_fields():
    from app.services.direct.writer_service import build_agent_request_for_direct_task

    snap = {
        "index": 0,
        "title": "新玩家玩法入门",
        "angle": "玩法介绍",
        "audience_need": "入门",
        "novelty": "n",
        "evidence_note_ids": [],
        "limitations": "",
        "writer_opportunity_block": "block",
    }
    brief = _zelda_mixed_brief()
    rec = {
        "subject": brief["subject"],
        "user_goal": brief["task_goal"],
        "content_angle": brief["content_angle"],
        "writing_constraints": "不要将玩家猜测写成官方设定",
        "angle_snapshot": snap,
        "research_brief": brief,
    }
    req = build_agent_request_for_direct_task(rec, notes=[])
    assert req.creation_goal == "面向新玩家介绍游戏玩法"
    assert "核实官方玩法" in req.research_request
    assert req.task_goal == brief["task_goal"]
    assert req.writing_constraints.startswith("不要将玩家猜测")


def test_direct_pipeline_format_uses_split_fields():
    """Direct：有新字段时组装 + format_task_context / ammo_goal 读 creation_goal。"""
    from app.services.direct.writer_service import build_agent_request_for_direct_task

    brief = _character_brief()
    snap = {
        "index": 0,
        "title": "萨宁人物弧光",
        "angle": "人物弧光",
        "audience_need": "人物解读",
        "novelty": "少见切口",
        "limitations": "样本有限",
        "writer_opportunity_block": "【确认】人物分析",
    }
    agent_req = build_agent_request_for_direct_task(
        {
            "subject": brief["subject"],
            "user_goal": brief["task_goal"],
            "writing_constraints": "语气克制",
            "angle_snapshot": snap,
            "research_brief": brief,
        },
        notes=[
            NoteItem(
                title="萨宁讨论",
                content="人物分析正文足够长用于测试通过有用性检查" * 2,
                likes=1,
                url="https://www.xiaohongshu.com/explore/" + "c" * 24,
            )
        ],
    )
    assert agent_req.creation_goal == brief["creation_goal"]
    assert "作者背景" in agent_req.research_request

    ctx = format_task_context(
        research_subject=agent_req.research_subject,
        task_goal=agent_req.task_goal,
        content_angle=agent_req.content_angle,
        creation_goal=agent_req.creation_goal,
        research_request=agent_req.research_request,
        writing_constraints=agent_req.writing_constraints,
    )
    assert "创作目标：分析萨宁的人物弧光" in ctx
    assert "研究请求：补充作者背景" in ctx
    assert "最终创作要求：语气克制" in ctx

    ammo = compose_ammo_goal(
        research_subject=agent_req.research_subject,
        task_goal=agent_req.task_goal,
        content_angle=agent_req.content_angle,
        creation_goal=agent_req.creation_goal,
    )
    assert "人物弧光" in ammo
    assert "作者背景" not in ammo  # 研究请求不进 ammo 主轴


# ── discovery / intent pack 约束文档 ───────────────────────────────


def test_discovery_and_material_chat_prompts_document_separation():
    root = Path(__file__).resolve().parents[1]
    discovery = (root / "app/prompts/discovery_brief_prompt.txt").read_text(encoding="utf-8")
    chat = (root / "app/prompts/material_chat_prompt.txt").read_text(encoding="utf-8")
    assert "创作目标" in discovery and "研究请求" in discovery
    assert "不得把「核实官方信息" in discovery or "核实官方信息" in discovery
    assert "静默替换" in discovery
    assert "创作交付" in chat
    assert "writing_constraints" in chat

    from app.services.research.discovery_brief_service import build_creator_intent_block

    block = build_creator_intent_block(
        {
            "user_goal_raw": "想写入门",
            "research_brief": _zelda_mixed_brief(),
            "intent_pack": {},
            "messages": [],
        }
    )
    assert "创作目标：面向新玩家介绍游戏玩法" in block
    assert "研究请求：核实官方玩法和相关资料" in block
    assert "素材角度：" in block
    assert "不得单独把核验" in block or "创作目标决定" in block


def test_intent_pack_block_marks_confirmed_as_creation_delivery():
    """P2-A2：IntentPack 是已确认创作方向，不是可覆盖 Brief 的交付承诺。"""
    text = format_intent_pack_block(
        {
            "confirmed_title": "新玩家玩法入门",
            "confirmed_angle": "四项能力",
            "writing_constraints": "勿写猜测当官方",
        }
    )
    assert "【用户已确认的创作方向】" in text
    assert "新玩家玩法入门" in text
    assert "四项能力" in text
    assert "用户最终确认的创作承诺" not in text
    assert "以本块为准" not in text
    assert "不得冒充或覆盖 Brief.creation_goal" in text
    assert "不得静默替换" in text
