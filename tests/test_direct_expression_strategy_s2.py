# -*- coding: utf-8 -*-
"""阶段二：Direct 表达策略决策 UNIT 测试（非 LIVE 效果验证）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest

from app.models.expression_strategy import ExpressionStrategy, StrategyReasoning
from app.models.schemas import (
    AgentRunRequest,
    ContentGenerateRequest,
    ContentGenerateResponse,
    ContentItem,
    NoteItem,
)
from app.services.direct_expression_strategy import (
    conservative_fallback_strategy,
    decide_expression_strategy,
    format_strategy_constraint_block,
    validate_expression_strategy,
)
from app.services.direct.writer_service import (
    DIRECT_DEFAULT_TONE,
    build_agent_request_for_direct_task,
    run_direct_content_pipeline,
)


def _strategy(**kwargs) -> ExpressionStrategy:
    base = dict(
        genre="测评",
        stance="观察者",
        core_axis_reasoning="唯一主轴是帮读者判断适不适合入手，机制细节作论据。",
        structure="机制说明与适配人群判断",
        first_person_policy="optional",
        reasoning=StrategyReasoning(
            task_goal="判断适不适合入手",
            material_basis=["关卡机制讨论", "难度反馈"],
            audience_need="了解适配人群",
        ),
        uncertainties=[],
    )
    base.update(kwargs)
    return ExpressionStrategy(**base)


def test_validate_blocks_experiential_without_creator_experience():
    s = _strategy(stance="亲历者", first_person_policy="required")
    errs = validate_expression_strategy(
        s, has_creator_experience=False, allow_fictional_experience=False
    )
    assert "stance_experiential_without_creator_experience" in errs
    assert "first_person_required_without_creator_experience" in errs


def test_validate_allows_experiential_with_creator_experience():
    s = _strategy(stance="亲历者", first_person_policy="required")
    errs = validate_expression_strategy(s, has_creator_experience=True)
    assert errs == []


def test_validate_allows_experiential_when_fictional_authorized():
    s = _strategy(stance="亲历者", first_person_policy="required")
    errs = validate_expression_strategy(
        s, has_creator_experience=False, allow_fictional_experience=True
    )
    assert errs == []


def test_placeholder_experience_not_counted_as_provided():
    from app.services.direct_expression_strategy import build_strategy_input_snapshot

    snap = build_strategy_input_snapshot(
        topic="t",
        reason="r",
        task_goal="g",
        content_angle="",
        tone="真实分享",
        audience="",
        research_subject="s",
        creator_experience="（无）",
        audience_insights="",
        opportunity_summary="",
        allow_fictional_experience=False,
    )
    assert snap["has_creator_experience"] is False
    assert snap["allow_fictional_experience"] is False
    assert snap["creator_experience_excerpt"] == "（无）"


def test_validate_requires_uncertainty_when_no_material_basis():
    s = _strategy(
        reasoning=StrategyReasoning(task_goal="x", material_basis=[], audience_need="y"),
        uncertainties=[],
    )
    errs = validate_expression_strategy(s, has_creator_experience=False)
    assert "missing_material_basis_without_uncertainty" in errs


def test_validate_info_整理_and_测评_stances():
    review = _strategy(genre="测评", stance="观察者")
    assert validate_expression_strategy(review, has_creator_experience=False) == []
    info = _strategy(
        genre="信息整理",
        stance="整理者",
        structure="条目对照：类型/授权/范围",
    )
    assert validate_expression_strategy(info, has_creator_experience=False) == []


def test_resonance_optional_first_person_ok():
    s = _strategy(
        genre="经验分享",
        stance="观察者",
        structure="共鸣场景与可执行小建议",
        first_person_policy="optional",
    )
    assert validate_expression_strategy(s, has_creator_experience=False) == []


def test_format_strategy_block_contains_constraints():
    block = format_strategy_constraint_block(_strategy())
    assert "【Direct 表达策略" in block
    assert "测评" in block
    assert "观察者" in block
    assert "first_person_policy" in block


def test_format_strategy_block_includes_auth_when_provided():
    block = format_strategy_constraint_block(
        _strategy(),
        has_creator_experience=False,
        allow_fictional_experience=False,
    )
    assert "任务授权" in block
    assert "允许虚构第一人称亲历=否" in block
    assert "材料身份" in block
    assert "可借鉴" in block


def test_conservative_fallback_is_safe():
    fb = conservative_fallback_strategy(task_goal="整理信息", reason="parse_failed")
    assert fb.stance == "观察者"
    assert fb.first_person_policy == "optional"
    assert fb.stance != "亲历者"
    assert any("降级" in u for u in fb.uncertainties)


def test_decide_degrades_on_invalid_json(monkeypatch):
    class _Msg:
        content = "not-json{{"

    class _Chain:
        def invoke(self, _vars):
            return _Msg()

    class _Prompt:
        def __or__(self, _other):
            return self

        def invoke(self, _vars):
            return _Msg()

    with patch(
        "app.services.direct_expression_strategy.ChatPromptTemplate.from_template",
        return_value=_Prompt(),
    ), patch(
        "app.services.direct_expression_strategy.build_llm",
        return_value=MagicMock(),
    ):
        # force chain path: patch decide internals by replacing prompt|llm
        with patch(
            "app.services.direct_expression_strategy.ChatPromptTemplate.from_template"
        ) as ft:
            prompt = MagicMock()
            llm = MagicMock()
            chain = MagicMock()
            chain.invoke.return_value = _Msg()
            prompt.__or__ = MagicMock(return_value=chain)
            ft.return_value = prompt
            with patch(
                "app.services.direct_expression_strategy.build_llm", return_value=llm
            ):
                result = decide_expression_strategy(
                    topic="t",
                    reason="r",
                    task_goal="信息整理",
                    content_angle="清单",
                    tone="",
                    audience="读者",
                    max_attempts=2,
                )
    assert result.status == "degraded"
    assert result.strategy.stance == "观察者"
    assert result.attempts >= 1


def test_direct_default_tone_no_longer_真实分享():
    notes = [
        NoteItem(
            title="n",
            content="正文" * 30,
            likes=1,
            url="https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaa",
        )
    ]
    rec = {
        "subject": "测",
        "user_goal": "测评向说明",
        "content_angle": "机制",
        "writing_constraints": "少绝对词",
        "creator_experience": "",
        "account_id": None,
        "angle_snapshot": {
            "title": "选题",
            "angle": "机制",
            "why": "有依据",
            "caution": "弱",
            "writer_opportunity_block": "机会块",
            "opportunity": {
                "index": 0,
                "title": "选题",
                "audience_need": "判断适不适合",
                "novelty": "机制",
                "limitations": "弱",
                "claim_type": "interpretation",
                "evidence_strength": "medium",
                "evidence": [],
            },
        },
    }
    req = build_agent_request_for_direct_task(rec, notes=notes)
    assert req.tone == DIRECT_DEFAULT_TONE
    assert req.tone != "真实分享"


def test_pipeline_injects_strategy_into_writer_and_isolates_other_entries():
    """策略进入最终 Writer 请求；共享 generate_contents 默认行为未被改默认 Prompt。"""
    from app.models.expression_strategy import ExpressionStrategyDecisionResult
    from app.models.schemas import OpportunityCandidate

    notes = [
        NoteItem(
            title="关卡讨论",
            content="长腿叔叔追逐节奏和重开成本" * 10,
            likes=10,
            url="https://www.xiaohongshu.com/explore/bbbbbbbbbbbbbbbb",
        )
    ]
    agent_req = AgentRunRequest(
        audience="玩家",
        tone="",
        topic_count=1,
        content_count_per_topic=1,
        items=notes,
        material_source="items",
        research_subject="小小梦魇2",
        task_goal="整理关卡与氛围评价要点",
        content_angle="机制说明与适配判断",
        enable_content_opportunities=False,
        use_creator_memory=False,
        prompt_template_path=None,
        selected_opportunity_snapshot=OpportunityCandidate(
            index=0,
            title="适不适合你",
            audience_need="判断入手",
            novelty="机制",
            limitations="样本有限",
            claim_type="interpretation",
            evidence_strength="medium",
            evidence=[],
        ),
        aligned_intent_context="【写稿要求】\n不要通关日记",
    )

    fake_strategy = _strategy()
    captured: Dict[str, Any] = {}

    def _fake_generate_contents(req: ContentGenerateRequest) -> ContentGenerateResponse:
        captured["task_context"] = req.task_context
        captured["tone"] = req.tone
        captured["prompt_template_path"] = req.prompt_template_path
        return ContentGenerateResponse(
            contents=[
                ContentItem(
                    title="t",
                    body="b",
                    hashtags=["a", "b", "c"],
                    cta="c",
                    image_suggestion="i",
                    content_type="测评",
                )
            ]
        )

    with patch(
        "app.services.direct.writer_service.analyze_notes"
    ) as an, patch(
        "app.services.direct.writer_service.build_writing_ammo"
    ) as ammo, patch(
        "app.services.direct.writer_service.decide_expression_strategy"
    ) as dec, patch(
        "app.services.direct.writer_service.generate_contents",
        side_effect=_fake_generate_contents,
    ), patch(
        "app.services.debug_artifacts.save_stage", MagicMock()
    ), patch(
        "app.services.debug_artifacts.new_run_id", return_value="direct_writer_test"
    ):
        an.return_value = MagicMock(
            summary="s",
            top_keywords=[],
            top_tags=[],
            title_patterns=[],
            insight_points=[],
        )
        pack = MagicMock()
        pack.prompt_block = "材料：追逐战节奏"
        # 新版分块材料：内容材料（第三方笔记）与受众洞察（评论区）物理分区
        pack.content_material_block = "【内容材料（第三方笔记，未核实不得当作官方事实）】\n  - [内容] 追逐战节奏"
        pack.audience_insight_block = "【受众洞察（评论区）】\n  底下有人在意：\n    - 讨论焦点：追逐战节奏"
        pack.style_reference_block = "【写法参考（第三方笔记的组织方式；只供结构规划，禁止模仿口吻）】\n（本次无可用写法参考。）"
        pack.to_dict.return_value = {"prompt_block": pack.prompt_block}
        ammo.return_value = pack
        dec.return_value = ExpressionStrategyDecisionResult(
            strategy=fake_strategy,
            status="ok",
            raw_response="{}",
            attempts=1,
            model="mock",
            elapsed_ms=1,
        )
        resp, trace = run_direct_content_pipeline(agent_req, creator_experience="")

    assert resp.results
    assert "【Direct 表达策略" in (captured.get("task_context") or "")
    assert "测评" in (captured.get("task_context") or "")
    assert captured.get("tone") == "由表达策略与任务决定"
    # 阶段四后 Direct 读全局唯一正文 Prompt
    assert str(captured.get("prompt_template_path") or "") == (
        "app/prompts/content_generation_prompt.txt"
    )
    assert trace["status"] == "ok"
    assert trace["content_request_traces"][0]["task_context_has_strategy"] is True

    # 其他入口默认 Prompt 未改
    global_p = Path("app/prompts/content_generation_prompt.txt").read_text(encoding="utf-8")
    assert "仅当策略允许或共鸣任务需要时：可用第一人称观点" in global_p
    # ContentGenerateRequest 共享默认仍为真实分享（未改共享默认语义给其它入口）
    assert ContentGenerateRequest.model_fields["tone"].default == "真实分享"


def test_global_prompt_mentions_strategy_override():
    text = Path("app/prompts/content_generation_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert "【Direct 表达策略（成文必须遵守）】" in text
    assert "由表达策略与任务决定" in text


# ── 第 1 步：证据范围与收束结构约束 ──────────────────────────────────
def test_strategy_prompt_has_evidence_scope_rules():
    text = Path("app/prompts/direct_expression_strategy_prompt.txt").read_text(
        encoding="utf-8"
    )
    # R-A 证据范围匹配
    assert "证据范围匹配" in text
    # 关键：不得把「禁止跨作品归纳」写成硬禁令
    assert "确需跨作品归纳时" in text
    assert "单篇笔记内包含多部作品 ≠ 多篇独立来源" in text
    # R-B 不强制兜底结构
    assert "不强制兜底结构" in text
    assert "禁止项" in text
    # R-C 允许自然结束
    assert "允许自然结束" in text
    # 证据范围输入占位符
    assert "{evidence_scope}" in text


def test_strategy_prompt_does_not_ban_cross_work_synthesis():
    """验收口径：禁止「无依据扩张」，**不**禁止「有依据的跨作品归纳」。"""
    text = Path("app/prompts/direct_expression_strategy_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert "不得默认" in text
    assert "跨作品" in text
    # 不得出现「禁止跨作品」「不得跨作品」这类硬禁令
    assert "禁止跨作品" not in text
    assert "不得跨作品" not in text
    assert "不得做跨作品" not in text


def test_strategy_prompt_scope_block_is_not_a_verdict():
    """证据范围块必须声明「未替你判定充分性」。"""
    text = Path("app/prompts/direct_expression_strategy_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert "没有**替你判定证据是否充分" in text
    assert "充分与否由你依据该块自行判断" in text
    # 运行时渲染的证据范围块同样必须带边界声明
    from app.services.evidence_scope import format_evidence_scope

    rendered = format_evidence_scope(
        {
            "body_source_notes": 1,
            "body_notes_with_author_core_claims": 1,
            "comment_source_notes": 1,
            "comment_signal_total": 2,
            "max_single_note_comment_share": 1.0,
            "topic_relevant_notes": 1,
            "independent_evidence_count": "未知",
            "multi_work_single_note": "未知",
            "repost_or_duplicate_dedup": "未知",
            "duplicate_claim_estimate": 0,
            "known_limitations": "样本有限",
            "ammo_degraded": [],
            "notes": [],
        }
    )
    assert "仅供判断结论边界" in rendered
    assert "不得当作「证据充分」的结论" in rendered


def test_strategy_constraint_block_carries_scope_and_uncertainty():
    block = format_strategy_constraint_block(
        _strategy(
            uncertainties=["证据仅来自单篇笔记，不能推广到整个品类"]
        )
    )
    # P0：不确定项仍是硬约束，但标明「内部执行纪律，不要写进正文」
    assert "不确定与限制" in block
    assert "内部执行纪律" in block or "不要写进正文" in block
    assert "内部控制≠读者正文" in block
    assert "证据仅来自单篇笔记，不能推广到整个品类" in block
    # 结论范围约束必须进入约束块
    assert "结论范围约束" in block
    assert "多篇独立来源" in block


def test_strategy_prompt_has_no_step2_meta_term_rule():
    """Step2 规则 13（措辞不得带出系统元表述）已撤销。"""
    text = Path("app/prompts/direct_expression_strategy_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert "措辞不得带出系统元表述" not in text
    assert "默认直接描述内容本身" not in text
    # Step1 证据范围规则仍在
    assert "证据范围匹配" in text


def test_strategy_prompt_material_basis_prefers_lived_wording():
    """material_basis：有等价可感原文时优先引用，禁止只用术语摘要替代。"""
    text = Path("app/prompts/direct_expression_strategy_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert "material_basis 引用纪律" in text
    assert "必须优先直接引用" in text
    assert "没有更可感的等价说法时，允许保留材料原有表述" in text


def test_strategy_prompt_structure_anti_reporting():
    """structure 严禁规划「第三方笔记描述/引用评价」类来源标签。"""
    text = Path("app/prompts/direct_expression_strategy_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert "structure / uncertainties 反汇报" in text
    assert "以第三方笔记描述" in text
    assert "保真=不捏造事实" in text


def test_strategy_prompt_has_core_axis_alignment_rules():
    """Bucket C/D：主轴对齐 + 收编写法参考。"""
    text = Path("app/prompts/direct_expression_strategy_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert "主轴对齐与动态结构" in text
    assert "core_axis_reasoning" in text
    assert "禁止平权拼盘" in text
    assert "硬核说明" in text


def test_strategy_prompt_has_fictional_auth_and_material_isolation():
    text = Path("app/prompts/direct_expression_strategy_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert "allow_fictional_experience" in text
    assert "材料可借鉴、经历不能继承" in text
    assert "允许虚构自己的叙事 ≠ 伪造来源" in text or "允许虚构≠伪造" in text
    assert "{allow_fictional_experience}" in text


def test_strategy_prompt_has_action_effect_link_rule():
    """Bucket B 单变量：建议体动作节点须规划作用关联；教程豁免。"""
    text = Path("app/prompts/direct_expression_strategy_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert "动作节点的作用关联" in text
    assert "建议 / 共鸣 / 陪伴" in text
    assert "教程 / 操作步骤 / 信息盘点" in text
    assert "严禁捏造心理学理论" in text
    assert "只列动作、不讲作用" in text


def test_validate_requires_core_axis_reasoning():
    s = ExpressionStrategy.model_construct(
        genre="测评",
        stance="观察者",
        core_axis_reasoning="",
        structure="机制说明与适配人群判断",
        first_person_policy="optional",
        reasoning=StrategyReasoning(
            task_goal="x",
            material_basis=["a"],
            audience_need="y",
        ),
        uncertainties=[],
    )
    errs = validate_expression_strategy(s, has_creator_experience=False)
    assert "core_axis_reasoning_empty" in errs


def test_constraint_block_includes_core_promise_not_full_cot_label():
    block = format_strategy_constraint_block(_strategy())
    assert "核心承诺（整篇须服务这一条）" in block
    assert "帮读者判断适不适合入手" in block


def test_constraint_block_preserves_legacy_meta_terms_without_strip():
    """回退后不再 strip：旧策略里的「第三方笔记」原样进入约束块（对齐 233559）。"""
    from app.models.expression_strategy import ExpressionStrategy
    from app.services.direct_expression_strategy import (
        format_strategy_constraint_block,
    )

    block = format_strategy_constraint_block(
        ExpressionStrategy(
            genre="观点",
            stance="观察者",
            core_axis_reasoning="唯一主轴是说明可核对的光影现象，不作第二承诺。",
            structure="据第三方笔记切入",
            first_person_policy="optional",
            reasoning={
                "task_goal": "g",
                "material_basis": [
                    "第三方笔记称照明极其吝啬",
                    "据第三方笔记，材质高光勾出边界",
                ],
                "audience_need": "n",
            },
            uncertainties=["素材来自第三方笔记，未经核实"],
        )
    )
    assert "照明极其吝啬" in block
    assert "材质高光勾出边界" in block
    assert "第三方笔记" in block
    assert "表达口径" not in block


def test_content_block_header_restored_with_third_party_label():
    """回退至 233559：块头恢复「第三方笔记」历史口径。"""
    from app.services.material_blocks import CONTENT_BLOCK_HEADER

    assert "第三方笔记" in CONTENT_BLOCK_HEADER
    assert "未核实" in CONTENT_BLOCK_HEADER
    assert "不得当作官方事实" in CONTENT_BLOCK_HEADER


def test_strategy_input_snapshot_carries_evidence_scope():
    from app.services.direct_expression_strategy import build_strategy_input_snapshot

    snap = build_strategy_input_snapshot(
        topic="t",
        reason="r",
        task_goal="g",
        content_angle="a",
        tone="",
        audience="au",
        research_subject="s",
        creator_experience="",
        audience_insights="x",
        opportunity_summary="o",
        evidence_scope="证据范围（确定性统计…）",
    )
    assert "证据范围" in snap["evidence_scope"]
    assert "确定性统计" in snap["evidence_scope"]


def test_strategy_input_snapshot_evidence_scope_defaults():
    """新增参数必须带默认值，不破坏既有调用方。"""
    from app.services.direct_expression_strategy import build_strategy_input_snapshot

    snap = build_strategy_input_snapshot(
        topic="t",
        reason="r",
        task_goal="g",
        content_angle="a",
        tone="",
        audience="au",
        research_subject="s",
        creator_experience="",
        audience_insights="x",
        opportunity_summary="o",
    )
    assert snap["evidence_scope"]


def test_decide_expression_strategy_accepts_evidence_scope_default():
    """既有调用方（不传 evidence_scope）不得报错。"""
    import inspect

    from app.services.direct_expression_strategy import decide_expression_strategy

    sig = inspect.signature(decide_expression_strategy)
    assert "evidence_scope" in sig.parameters
    assert sig.parameters["evidence_scope"].default == ""
