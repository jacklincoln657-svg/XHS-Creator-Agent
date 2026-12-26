"""CreatorReference → Writer 最小正式接入：注入闭环测试。

覆盖用户要求的 7 项：
1. 未选择档案 → 最终 Prompt 不含参考档案内容，现有行为不变
2. 选择档案 → 最终 Prompt 含正确档案的写作指导
3. 注入的档案 ID / 版本与任务选择一致
4. 不同任务不串用其他任务的参考档案
5. 账号 YAML 与当前任务约束仍保留优先级
6. 不注入原博主原文、评论、检索字段
7. 档案指导不要求 Writer 编造素材中没有的事实

验证方式：走**实际写稿服务路径**（Direct / Agent），
Mock 掉 LLM（generate_contents），检查最终 `ContentGenerateRequest.task_context`。
不产生真实稿件。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.schemas import (
    AgentRunRequest,
    CreatorReferenceProfile,
    DirectTaskCreateRequest,
)
from app.services import creator_reference_store as cr_store
from app.services.direct import task_store as dt_store
from app.services.creator_reference_injection import (
    BLOCK_HEADER,
    build_reference_context,
    format_reference_guidance_block,
    reference_trace,
)
from app.services.direct.task_service import create_direct_task
from app.services.direct.task_store import load_task
from app.services.direct.writer_service import build_agent_request_for_direct_task

PROFILE_A = "prof_a111111111111111"
PROFILE_B = "prof_b222222222222222"


# ─────────────────────────── fixtures ───────────────────────────


@pytest.fixture
def isolated_tasks(tmp_path, monkeypatch):
    monkeypatch.setattr(dt_store, "TASKS_DIR", tmp_path / "tasks")
    return tmp_path


@pytest.fixture
def isolated_profiles(tmp_path, monkeypatch):
    """CreatorReference 档案落盘隔离到 tmp_path。"""
    monkeypatch.setattr(cr_store, "PROFILES_DIR", tmp_path / "creator_reference_profiles")
    return tmp_path


def _profile(
    *,
    profile_id: str = PROFILE_A,
    version: int = 1,
    status: str = "confirmed",
    creator_name: str = "外部作者甲",
    profile_name: str = "外部作者甲 参考卡",
) -> CreatorReferenceProfile:
    return CreatorReferenceProfile(
        profile_id=profile_id,
        version=version,
        status=status,
        profile_name=profile_name,
        creator_name=creator_name,
        homepage_url="https://example.invalid/x",
        tone_and_style={
            "tone": "学术理性，以论证支撑判断",
            "density": "信息密度高，概念密集",
            "emotional_pace": "整体平稳",
            "traits": ["概念提炼清晰", "论证复述有条理"],
            "taboos": ["避免无实质内容的吹捧"],
        },
        narrative_patterns={
            "organization": "引入 → 核心论点提炼 → 问题意识展开 → 评价延伸",
            "argument_flow": "提出问题—展开论点—给出评价",
            "information_order": "先定位再提炼最后评价",
            "reusable_structures": ["四段式书评结构", "以设问句引出核心问题"],
        },
        anti_copy={
            "may_reuse": ["抽象研究视角", "论证结构"],
            "must_not_copy": ["原文句子与段落", "标志性口头禅"],
        },
        # 检索用途字段：**不得**进入 Writer
        research_lens=[
            {
                "lens": "以理论概念为中心梳理问题意识",
                "priority": "default_primary",
                "applicability": "文学理论类",
                "evidence_refs": ["n1"],
                "confidence": "medium",
                "confidence_reason": "样本呈现一致",
            }
        ],
        discussion_signals={
            "recurring_topics": ["译者研究"],
            "reader_questions": ["这本书好在哪"],
            "disagreements": ["对慢节奏有争议"],
        },
        overall_confidence="medium",
    )


def _angle_snapshot() -> dict:
    return {
        "title": "《长城与明代朝政》：一本讲明代对蒙决策的书，值不值得读",
        "angle": "拆解作者的解释框架",
        "writer_opportunity_block": "",
        "selected_candidate_id": "cand_1",
        "evidence": [
            {
                "note_id": "n1",
                "note_title": "推荐给明史爱好者",
                "kind": "body",
                "quote": "城地孝《长城与明代朝政》",
            }
        ],
    }


# ───────────────── 1. 注入块本身的门槛与白名单 ─────────────────


def test_no_profile_id_injects_nothing():
    """未指定 profile_id → 空串（不读取、不注入）。"""
    assert build_reference_context(None) == ""
    assert build_reference_context("") == ""
    assert build_reference_context("   ") == ""


def test_missing_profile_injects_nothing(isolated_profiles):
    """档案不存在 → 空串（不猜、不回退）。"""
    assert build_reference_context("does-not-exist") == ""


def test_inject_block_contains_only_whitelisted_layers(isolated_profiles):
    """只注入 tone_and_style / narrative_patterns / anti_copy 三层。"""
    cr_store.save_profile(_profile())
    ctx = build_reference_context(PROFILE_A)
    assert ctx
    assert BLOCK_HEADER in ctx
    # 注入的三层
    assert "概念提炼清晰" in ctx
    assert "四段式书评结构" in ctx
    assert "标志性口头禅" in ctx
    # 检索/评论用途字段：**不得**出现
    assert "以理论概念为中心梳理问题意识" not in ctx
    assert "default_primary" not in ctx
    assert "译者研究" not in ctx
    assert "这本书好在哪" not in ctx
    assert "对慢节奏有争议" not in ctx


def test_inject_block_declares_priority_and_fact_boundary(isolated_profiles):
    """块内必须显式声明优先级与事实边界。"""
    cr_store.save_profile(_profile())
    ctx = build_reference_context(PROFILE_A)
    assert "不得覆盖" in ctx
    assert "不是事实来源" in ctx
    assert "不适用于当前选题时可以不采用" in ctx


def test_draft_profile_not_injected(isolated_profiles):
    """未确认档案（draft）不参与写稿。"""
    cr_store.save_profile(_profile(status="draft"))
    ctx = build_reference_context(PROFILE_A)
    # draft 档案本身可以读到，但本模块按 status 过滤 → 不注入
    assert ctx == "" or BLOCK_HEADER not in ctx


def test_version_is_respected(isolated_profiles):
    """指定版本 → 严格按该版本注入；版本不存在 → 空串。"""
    p1 = _profile(version=1)
    p2 = _profile(version=2)
    p2.tone_and_style.tone = "第二版特有的语气"
    cr_store.save_profile(p1)
    cr_store.save_profile(p2)

    ctx_v1 = build_reference_context(PROFILE_A, version=1)
    assert "学术理性" in ctx_v1
    assert "第二版特有的语气" not in ctx_v1

    ctx_v2 = build_reference_context(PROFILE_A, version=2)
    assert "第二版特有的语气" in ctx_v2

    assert build_reference_context(PROFILE_A, version=99) == ""


def test_reference_trace_reports_actual_profile(isolated_profiles):
    """留档信息与实际使用的档案一致。"""
    cr_store.save_profile(_profile())
    info = reference_trace(PROFILE_A, version=1)
    assert info["injected"] is True
    assert info["profile_id"] == PROFILE_A
    assert info["version"] == 1
    empty = reference_trace(None)
    assert empty["injected"] is False


# ───────────────── 2. Direct 链路透传 ─────────────────


def test_direct_task_stores_reference_choice(isolated_tasks):
    """档案选择写入任务存档。"""
    rec = create_direct_task(
        subject="历史书评",
        user_goal="写一篇明史书评",
        creator_reference_profile_id=PROFILE_A,
        creator_reference_version=2,
    )
    saved = load_task(rec["task_id"])
    assert saved["creator_reference_profile_id"] == PROFILE_A
    assert saved["creator_reference_version"] == 2


def test_direct_task_default_no_reference(isolated_tasks):
    """默认不选择 → 不记录任何档案。"""
    rec = create_direct_task(subject="历史书评", user_goal="写一篇明史书评")
    saved = load_task(rec["task_id"])
    assert not saved.get("creator_reference_profile_id")
    assert saved.get("creator_reference_version") is None


def test_direct_agent_request_carries_reference(isolated_tasks):
    """Writer 请求携带档案 id 与版本。"""
    rec = create_direct_task(
        subject="历史书评",
        user_goal="写一篇明史书评",
        creator_reference_profile_id=PROFILE_A,
        creator_reference_version=2,
    )
    rec["angle_snapshot"] = _angle_snapshot()
    req = build_agent_request_for_direct_task(rec, notes=[])
    assert req.creator_reference_profile_id == PROFILE_A
    assert req.creator_reference_version == 2


def test_legacy_task_without_reference_field(isolated_tasks):
    """存量任务（无该字段）→ 按未选择处理，不报错。"""
    rec = create_direct_task(subject="历史书评", user_goal="写一篇明史书评")
    rec["angle_snapshot"] = _angle_snapshot()
    rec.pop("creator_reference_profile_id", None)
    rec.pop("creator_reference_version", None)
    req = build_agent_request_for_direct_task(rec, notes=[])
    assert req.creator_reference_profile_id is None
    assert req.creator_reference_version is None


def test_api_request_model_defaults():
    """API 请求模型缺省不启用参考档案。"""
    req = DirectTaskCreateRequest(subject="x")
    assert req.creator_reference_profile_id is None
    assert req.creator_reference_version is None


def test_agent_run_request_accepts_reference():
    """AgentRunRequest 能承载档案 id 与版本。"""
    req = AgentRunRequest(
        audience="读者",
        tone="真实分享",
        items=[],
        research_subject="历史书评",
        creator_reference_profile_id=PROFILE_A,
        creator_reference_version=3,
    )
    assert req.creator_reference_profile_id == PROFILE_A
    assert req.creator_reference_version == 3


# ───────────────── 3. 实际写稿路径的 task_context 验证 ─────────────────


def _capture_direct_task_context(monkeypatch, rec) -> str:
    """跑 Direct 写稿路径，截获 Writer 实际收到的 task_context（全部 LLM 已 Mock）。"""
    from app.services.direct import writer_service as dws

    captured = {}

    def _fake_generate_contents(req):
        captured["task_context"] = req.task_context
        captured["prompt"] = dws.render_prompt(req)

        class _R:
            contents = []

        return _R()

    monkeypatch.setattr(dws, "generate_contents", _fake_generate_contents)
    monkeypatch.setattr(dws, "analyze_notes", lambda *a, **k: _fake_analysis())
    # 写作素材包（正文语义分析）走 LLM → Mock
    monkeypatch.setattr(dws, "build_writing_ammo", lambda *a, **k: _fake_ammo_pack())
    # 表达策略走 LLM → Mock（注入块与策略无关，不影响断言）
    monkeypatch.setattr(dws, "decide_expression_strategy", lambda *a, **k: _fake_strategy())
    dws.run_direct_content_pipeline(
        build_agent_request_for_direct_task(rec, notes=[]),
        creator_experience="",
        allow_fictional_experience=False,
        task_id=str(rec.get("task_id")),
    )
    return captured.get("task_context") or ""


def _fake_analysis():
    class _A:
        summary = ""
        top_keywords = []
        top_tags = []
        title_patterns = []
        insight_points = []

    return _A()


def _fake_strategy():
    """Mock 表达策略决策（避免真实 LLM 调用）。"""
    from app.models.expression_strategy import ExpressionStrategy
    from app.services.direct_expression_strategy import ExpressionStrategyDecisionResult

    es = ExpressionStrategy(
        genre="分析",
        stance="分析者",
        core_axis_reasoning="本文主轴是拆解作者的解释框架",
        structure="先定位再提炼论点最后给出评价",
        first_person_policy="avoid",
    )
    return ExpressionStrategyDecisionResult(
        strategy=es,
        status="ok",
        raw_response="{}",
        model="mock",
    )


def test_direct_writer_prompt_contains_reference_when_selected(
    isolated_tasks, isolated_profiles, monkeypatch
):
    """选了档案 → 最终 Writer Prompt 含该档案的创作指导。"""
    cr_store.save_profile(_profile())
    rec = create_direct_task(
        subject="历史书评",
        user_goal="写一篇明史书评",
        account_id="sim_history_creator",
        creator_reference_profile_id=PROFILE_A,
        creator_reference_version=1,
    )
    rec["angle_snapshot"] = _angle_snapshot()
    ctx = _capture_direct_task_context(monkeypatch, rec)
    assert BLOCK_HEADER in ctx
    assert "概念提炼清晰" in ctx
    assert "四段式书评结构" in ctx


def test_direct_writer_prompt_unchanged_when_not_selected(
    isolated_tasks, isolated_profiles, monkeypatch
):
    """没选档案 → 最终 Prompt 不含任何参考档案内容。"""
    cr_store.save_profile(_profile())
    rec = create_direct_task(
        subject="历史书评",
        user_goal="写一篇明史书评",
        account_id="sim_history_creator",
    )
    rec["angle_snapshot"] = _angle_snapshot()
    ctx = _capture_direct_task_context(monkeypatch, rec)
    assert BLOCK_HEADER not in ctx
    assert "概念提炼清晰" not in ctx
    assert "四段式书评结构" not in ctx


def test_direct_tasks_do_not_cross_use_each_other(
    isolated_tasks, isolated_profiles, monkeypatch
):
    """不同任务不串用其他任务的参考档案。"""
    cr_store.save_profile(_profile(profile_id=PROFILE_A, creator_name="外部作者甲",
                                  profile_name="甲卡"))
    cr_store.save_profile(_profile(profile_id=PROFILE_B, creator_name="外部作者乙",
                                  profile_name="乙卡"))

    rec_a = create_direct_task(
        subject="历史书评A",
        user_goal="写明史书评",
        creator_reference_profile_id=PROFILE_A,
    )
    rec_a["angle_snapshot"] = _angle_snapshot()
    ctx_a = _capture_direct_task_context(monkeypatch, rec_a)

    rec_b = create_direct_task(
        subject="历史书评B",
        user_goal="写明史书评",
    )
    rec_b["angle_snapshot"] = _angle_snapshot()
    ctx_b = _capture_direct_task_context(monkeypatch, rec_b)

    assert BLOCK_HEADER in ctx_a
    assert BLOCK_HEADER not in ctx_b


def test_account_and_task_constraints_keep_priority(
    isolated_tasks, isolated_profiles, monkeypatch
):
    """账号 YAML 与任务约束仍在；参考档案不得覆盖它们。"""
    cr_store.save_profile(_profile())
    rec = create_direct_task(
        subject="历史书评",
        user_goal="写一篇明史书评",
        account_id="sim_history_creator",
        writing_constraints="不得把少数笔记的判断写成学术定论",
        creator_reference_profile_id=PROFILE_A,
    )
    rec["angle_snapshot"] = _angle_snapshot()
    ctx = _capture_direct_task_context(monkeypatch, rec)
    # 任务约束仍在
    assert "不得把少数笔记的判断写成学术定论" in ctx
    # 参考档案块在，但明确写了「不得覆盖」
    assert BLOCK_HEADER in ctx
    assert "不得覆盖" in ctx


def _fake_ammo_pack():
    """Mock 掉写作素材包（避免真实正文语义分析调用 LLM）。"""
    from app.services.writing_ammo import WritingAmmoPack

    pack = WritingAmmoPack()
    pack.content_material_block = "【内容材料】\n  - [内容] 某历史著作的核心论点。"
    pack.audience_insight_block = ""
    pack.style_reference_block = ""
    pack.external_reference_block = ""
    return pack


def _fake_topics():
    """Mock 选题结果（返回 1 个选题，保证进入写稿循环）。"""
    from app.models.schemas import TopicItem

    class _R:
        topics = [
            TopicItem(
                title="《长城与明代朝政》：一本讲明代对蒙决策的书，值不值得读",
                reason="拆解作者的解释框架",
            )
        ]

    return _R()


def _run_agent_pipeline(ags, monkeypatch, **req_kwargs):
    """跑 Agent 写稿路径（全部 LLM 依赖已 Mock），截获 Writer 的 task_context。"""
    captured = {}

    def _fake_generate_contents(req):
        captured["task_context"] = req.task_context

        class _R:
            contents = []

        return _R()

    monkeypatch.setattr(ags, "generate_contents", _fake_generate_contents)
    monkeypatch.setattr(ags, "analyze_notes", lambda *a, **k: _fake_analysis())
    monkeypatch.setattr(ags, "build_writing_ammo", lambda *a, **k: _fake_ammo_pack())
    monkeypatch.setattr(ags, "generate_topics", lambda *a, **k: _fake_topics())

    import asyncio

    asyncio.run(
        ags.run_agent_pipeline(
            AgentRunRequest(
                audience="明史入门读者",
                tone="真实分享",
                topic_count=1,
                content_count_per_topic=1,
                items=[],
                material_source="theme_only",
                research_subject="《长城与明代朝政》书评",
                task_goal="写一篇明史书评",
                **req_kwargs,
            )
        )
    )
    return captured.get("task_context") or ""


def test_agent_pipeline_task_context_contains_reference(
    isolated_profiles, monkeypatch
):
    """Agent 路径同样注入（同一套注入逻辑）。"""
    from app.services import agent_service as ags

    cr_store.save_profile(_profile())
    ctx = _run_agent_pipeline(
        ags,
        monkeypatch,
        creator_reference_profile_id=PROFILE_A,
        creator_reference_version=1,
    )
    assert BLOCK_HEADER in ctx
    assert "概念提炼清晰" in ctx


def test_agent_pipeline_without_reference_has_no_block(
    isolated_profiles, monkeypatch
):
    """Agent 路径未选择 → 不注入。"""
    from app.services import agent_service as ags

    cr_store.save_profile(_profile())
    ctx = _run_agent_pipeline(ags, monkeypatch)
    assert BLOCK_HEADER not in ctx


# ───────────────── 4. 前端接线 ─────────────────


def test_frontend_passes_reference_to_both_paths():
    """前端两条写稿链路都要传档案 id。"""
    html = Path("static/generate.html").read_text(encoding="utf-8")
    assert "creatorReferenceSelect" in html
    assert "creator_reference_profile_id" in html
    assert "creator_reference_version" in html
    # 选择状态复用既有 localStorage key（不新建档案管理体系）
    assert "xhs_creator_reference" in html


def test_frontend_reuses_existing_profiles_api():
    """复用既有档案列表接口，不新增接口。"""
    html = Path("static/generate.html").read_text(encoding="utf-8")
    assert "/api/creator-reference/profiles" in html


def test_frontend_does_not_auto_enable_reference():
    """未选择时不得自动启用（默认不注入）。"""
    html = Path("static/generate.html").read_text(encoding="utf-8")
    assert '<option value="">不使用（默认）</option>' in html
