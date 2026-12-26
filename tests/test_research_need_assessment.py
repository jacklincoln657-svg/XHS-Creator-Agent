# -*- coding: utf-8 -*-
"""阶段 1：ResearchNeedAssessment + 模块二 writing_ammo 接线单元测试。"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from app.models.external_facts import (
    DECISION_REQUIRED,
    DECISION_SKIP,
    DECISION_USEFUL,
    EXECUTION_STATUS_PENDING,
    FACT_STATUS_PARTIAL,
    FACT_STATUS_SUPPORTED,
    FACT_STATUS_UNVERIFIED,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_SKIPPED,
    ContentResearchDirection,
    ExternalFactBlock,
    ExternalFactItem,
    ResearchNeedAssessmentResult,
    ResearchTarget,
)
from app.services.research_need_assessment import (
    assess_research_need,
    load_assessment_prompt,
    normalize_targets_to_claims,
    parse_assessment_payload,
    render_assessment_prompt,
    summarize_existing_facts,
)


def test_live_prompt_file_renders_without_keyerror():
    """真实 Prompt 文件必须能完成 format；JSON 示例花括号仍完整保留。"""
    template = load_assessment_prompt()
    rendered = render_assessment_prompt(
        template,
        topic="最终幻想七",
        angle="新玩家入门+官方事实核查",
        task_goal="核实发售时间/开发商/平台",
        creation_goal="给新人做入门介绍",
        research_request="(无)",
        writing_constraints="不写未核实数字",
        material_summary="10 篇摸底笔记",
        material_claims="- 新人科普帖",
        comment_leads="- 求游玩顺序",
        existing_facts="(无)",
        open_gaps="(无)",
        trigger_hint="(无命中)",
    )
    assert "最终幻想七" in rendered
    assert "新玩家入门+官方事实核查" in rendered
    assert "核实发售时间/开发商/平台" in rendered
    assert "给新人做入门介绍" in rendered
    assert "不写未核实数字" in rendered
    assert '"decision": "REQUIRED|USEFUL|SKIP"' in rendered
    assert '"research_targets"' in rendered
    assert '"content_directions"' in rendered
    assert '"claim": "具体待核验主张"' in rendered
    # 渲染后应是单层 JSON 花括号，不是转义残留 {{
    assert "{{" not in rendered
    assert "}}" not in rendered
    assert "{topic}" not in rendered
    assert "{trigger_hint}" not in rendered
    assert "{writing_constraints}" not in rendered


def test_assess_prompt_format_fail_returns_ok_false_no_raise(monkeypatch):
    """Prompt 渲染失败不得逃出 assess_research_need。"""

    def broken_load():
        return "broken {not_a_field} and {topic}"

    monkeypatch.setattr(
        "app.services.research_need_assessment.load_assessment_prompt",
        broken_load,
    )
    r = assess_research_need(topic="x", angle="y", task_goal="z")
    assert r.ok is False
    assert r.error.startswith("prompt_format_fail:")
    assert r.decision == DECISION_SKIP


def test_parse_required_with_targets():
    raw = """
    {
      "decision": "REQUIRED",
      "reason": "需要核实代表作归属",
      "research_targets": [
        {"claim": "鹿乃翻唱代表作及归属", "priority": "high", "purpose": "正文曲单"}
      ],
      "evidence_gaps": ["平台笔记未逐首核实"],
      "source_preferences": ["官方发行页"]
    }
    """
    r = parse_assessment_payload(raw)
    assert r.ok is True
    assert r.decision == DECISION_REQUIRED
    assert len(r.research_targets) == 1
    assert "翻唱" in r.research_targets[0].claim


def test_parse_skip_clears_targets():
    raw = (
        '{"decision":"SKIP","reason":"纯主观感受",'
        '"research_targets":[{"claim":"不该留下"}],'
        '"content_directions":[{"direction":"也不该留下"}]}'
    )
    r = parse_assessment_payload(raw)
    assert r.ok is True
    assert r.decision == DECISION_SKIP
    assert r.research_targets == []
    assert r.content_directions == []


def test_parse_legacy_json_missing_content_directions_defaults_empty():
    raw = """
    {
      "decision": "REQUIRED",
      "reason": "旧格式只有核验",
      "research_targets": [
        {"claim": "发行日期", "priority": "high", "purpose": "时间线"}
      ],
      "evidence_gaps": [],
      "source_preferences": []
    }
    """
    r = parse_assessment_payload(raw)
    assert r.ok is True
    assert r.content_directions == []
    assert len(r.research_targets) == 1


def test_parse_required_with_content_directions_only():
    raw = """
    {
      "decision": "REQUIRED",
      "reason": "入门介绍需要作品脉络",
      "content_directions": [
        {
          "direction": "梳理鹿乃不同阶段代表作品与音乐特色",
          "purpose": "帮助新听众建立认识入口",
          "expected_value": "候选曲目与阶段背景",
          "priority": "high"
        }
      ],
      "research_targets": [],
      "evidence_gaps": ["平台笔记无系统曲目"],
      "source_preferences": ["官方艺人页"]
    }
    """
    r = parse_assessment_payload(raw)
    assert r.ok is True
    assert r.decision == DECISION_REQUIRED
    assert r.research_targets == []
    assert len(r.content_directions) == 1
    d0 = r.content_directions[0]
    assert "代表作品" in d0.direction
    assert d0.execution_status == EXECUTION_STATUS_PENDING


def test_parse_required_both_empty_fails_without_forging():
    raw = '{"decision":"REQUIRED","reason":"需要研究","research_targets":[],"content_directions":[]}'
    r = parse_assessment_payload(raw)
    assert r.ok is False
    assert r.error == "empty_research_plan"
    assert r.research_targets == []
    assert r.content_directions == []


def test_normalize_ignores_content_direction_objects():
    claims = normalize_targets_to_claims(
        [
            ContentResearchDirection(direction="找入门曲"),
            ResearchTarget(claim="某专辑是否翻唱", priority="high"),
            {"direction": "背景脉络", "purpose": "x"},
        ]
    )
    assert len(claims) == 1
    assert claims[0]["claim"] == "某专辑是否翻唱"


def test_parse_invalid_decision_marks_failed():
    r = parse_assessment_payload('{"decision":"MAYBE","reason":"x"}')
    assert r.ok is False
    assert "invalid_decision" in r.error


def test_parse_unparseable_marks_failed():
    r = parse_assessment_payload("not json at all")
    assert r.ok is False


def test_normalize_targets_assigns_stable_claim_ids():
    claims = normalize_targets_to_claims(
        [
            ResearchTarget(claim="A", priority="high", purpose="p1"),
            {"claim": "B", "priority": "medium"},
            ResearchTarget(claim="A", priority="high"),  # dup
            ResearchTarget(claim="", priority="high"),
        ]
    )
    assert [c["claim_id"] for c in claims] == ["c1", "c2"]
    assert claims[0]["claim"] == "A"
    assert claims[0]["priority"] == "high"


def test_summarize_existing_facts_supported_vs_open():
    block = ExternalFactBlock(
        status=TASK_STATUS_COMPLETED,
        items=[
            ExternalFactItem(
                claim_id="c1",
                claim="发行日期 2015",
                status=FACT_STATUS_SUPPORTED,
                scope="单曲 Stella-rium",
            ),
            ExternalFactItem(
                claim_id="c2",
                claim="近况公司名",
                status=FACT_STATUS_PARTIAL,
            ),
            ExternalFactItem(
                claim_id="c3",
                claim="未核验曲目",
                status=FACT_STATUS_UNVERIFIED,
            ),
        ],
    )
    text, resolved, gaps = summarize_existing_facts(block)
    assert "supported" in text
    assert any("发行日期" in x for x in resolved)
    assert any("近况公司名" in g for g in gaps)
    assert any("未核验曲目" in g for g in gaps)


def test_ammo_skip_does_not_call_research_or_generate_claims(monkeypatch):
    import app.services.writing_ammo as wa

    calls = {"research": 0, "gen": 0}

    def fake_assess(*a, **kw):
        return ResearchNeedAssessmentResult(
            ok=True, decision=DECISION_SKIP, reason="主观分享"
        )

    def boom_research(*a, **kw):
        calls["research"] += 1
        raise AssertionError("should not research")

    def boom_gen(*a, **kw):
        calls["gen"] += 1
        raise AssertionError("should not generate_claims")

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", fake_assess
    )
    monkeypatch.setattr(
        "app.services.external_research_service.run_external_research", boom_research
    )
    monkeypatch.setattr(
        "app.services.external_research_service.generate_claims", boom_gen
    )

    pack = wa.build_writing_ammo(
        [],
        topic="喜欢鹿乃的原因",
        angle="个人感受",
        task_goal="写一篇喜欢她的主观分享",
        enable_external_research=True,
    )
    assert calls["research"] == 0
    assert calls["gen"] == 0
    assert "external_research:skipped" in pack.degraded
    assert pack.external_reference_block == ""


def test_ammo_required_valid_targets_skips_generate_claims(monkeypatch):
    import app.services.writing_ammo as wa

    gen_calls = {"n": 0}
    research_kwargs: Dict[str, Any] = {}

    def fake_assess(*a, **kw):
        return ResearchNeedAssessmentResult(
            ok=True,
            decision=DECISION_REQUIRED,
            reason="需核实曲目归属",
            research_targets=[
                ResearchTarget(claim="鹿乃代表作归属", priority="high", purpose="曲单")
            ],
        )

    def boom_gen(*a, **kw):
        gen_calls["n"] += 1
        raise AssertionError("generate_claims must be 0")

    def fake_research(**kw):
        research_kwargs.update(kw)
        return ExternalFactBlock(
            status=TASK_STATUS_COMPLETED,
            items=[
                ExternalFactItem(
                    claim_id="c1",
                    claim="鹿乃代表作归属",
                    status=FACT_STATUS_SUPPORTED,
                    conclusion="已核实",
                )
            ],
            research_meta={"claims_source": "precomputed"},
        )

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", fake_assess
    )
    monkeypatch.setattr(
        "app.services.external_research_service.generate_claims", boom_gen
    )
    monkeypatch.setattr(
        "app.services.external_research_service.run_external_research", fake_research
    )

    pack = wa.build_writing_ammo(
        [],
        topic="唱见鹿乃",
        angle="入门介绍",
        task_goal="补充代表作清单\n\n【最终创作要求】只写已确认曲目",
        enable_external_research=True,
    )
    assert gen_calls["n"] == 0
    assert research_kwargs.get("skip_trigger_gate") is True
    assert research_kwargs.get("assessment_decision") == DECISION_REQUIRED
    assert research_kwargs.get("precomputed_claims")
    assert research_kwargs["precomputed_claims"][0]["claim_id"] == "c1"
    assert "external_research_claims_source:assessment" in pack.degraded
    assert pack.external_reference_block  # supported 进入块


def test_ammo_useful_same_as_required_path(monkeypatch):
    import app.services.writing_ammo as wa

    seen = {"gate": None}

    def fake_assess(*a, **kw):
        return ResearchNeedAssessmentResult(
            ok=True,
            decision=DECISION_USEFUL,
            research_targets=[ResearchTarget(claim="票价区间")],
        )

    def fake_research(**kw):
        seen["gate"] = kw.get("skip_trigger_gate")
        return ExternalFactBlock(status=TASK_STATUS_COMPLETED, items=[])

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", fake_assess
    )
    monkeypatch.setattr(
        "app.services.external_research_service.run_external_research", fake_research
    )
    monkeypatch.setattr(
        "app.services.external_research_service.generate_claims",
        lambda **kw: (_ for _ in ()).throw(AssertionError("no gen")),
    )

    pack = wa.build_writing_ammo(
        [],
        topic="演唱会",
        enable_external_research=True,
        task_goal="介绍票价",
    )
    assert seen["gate"] is True
    assert "external_research_decision:USEFUL" in pack.degraded


def test_ammo_content_directions_only_runs_react_without_forging_claims(monkeypatch):
    """仅有内容方向时：不得 generate_claims，但应启动 ReAct（阶段 2）。"""
    import app.services.writing_ammo as wa

    gen_calls = {"n": 0}
    research_kwargs: Dict[str, Any] = {}

    def fake_assess(*a, **kw):
        return ResearchNeedAssessmentResult(
            ok=True,
            decision=DECISION_REQUIRED,
            reason="入门需要内容研究",
            research_targets=[],
            content_directions=[
                ContentResearchDirection(
                    direction="梳理代表作品与音乐特色",
                    purpose="新听众入门",
                    expected_value="候选曲目与脉络",
                    priority="high",
                )
            ],
        )

    def boom_gen(**kw):
        gen_calls["n"] += 1
        raise AssertionError("must not forge claims")

    def fake_research(**kw):
        research_kwargs.update(kw)
        return ExternalFactBlock(status=TASK_STATUS_COMPLETED, items=[])

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", fake_assess
    )
    monkeypatch.setattr(
        "app.services.external_research_service.generate_claims", boom_gen
    )
    monkeypatch.setattr(
        "app.services.external_research_service.run_external_research", fake_research
    )

    pack = wa.build_writing_ammo(
        [],
        topic="鹿乃",
        creation_goal="给第一次认识鹿乃的人做入门介绍",
        enable_external_research=True,
    )
    assert gen_calls["n"] == 0
    assert research_kwargs.get("content_directions")
    assert not research_kwargs.get("precomputed_claims")
    assert "external_research:content_directions_only" in pack.degraded
    assert "external_research_content_directions:1:pending" in pack.degraded
    assert "external_research:completed" in pack.degraded


def test_ammo_empty_targets_fallback_once(monkeypatch):
    import app.services.writing_ammo as wa

    gen_calls = {"n": 0}

    def fake_assess(*a, **kw):
        return ResearchNeedAssessmentResult(
            ok=True,
            decision=DECISION_REQUIRED,
            reason="需要研究但忘了写 targets",
            research_targets=[],
            content_directions=[],
        )

    def fake_gen(**kw):
        gen_calls["n"] += 1
        return [
            {
                "claim_id": "c1",
                "claim": "兜底目标",
                "priority": "medium",
                "purpose": "",
            }
        ]

    def fake_research(**kw):
        assert kw.get("precomputed_claims")
        return ExternalFactBlock(status=TASK_STATUS_COMPLETED, items=[])

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", fake_assess
    )
    monkeypatch.setattr(
        "app.services.external_research_service.generate_claims", fake_gen
    )
    monkeypatch.setattr(
        "app.services.external_research_service.run_external_research", fake_research
    )

    pack = wa.build_writing_ammo([], enable_external_research=True, topic="x")
    assert gen_calls["n"] == 1
    assert "external_research:claims_fallback" in pack.degraded


def test_ammo_assessment_failed_does_not_use_trigger(monkeypatch):
    import app.services.writing_ammo as wa

    called = {"research": 0}

    def fail_assess(*a, **kw):
        return ResearchNeedAssessmentResult(
            ok=False, error="llm_invoke_fail:Timeout", decision=DECISION_SKIP
        )

    def boom(**kw):
        called["research"] += 1
        raise AssertionError("must not react")

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", fail_assess
    )
    monkeypatch.setattr(
        "app.services.external_research_service.run_external_research", boom
    )

    # 即使旧规则会对「购票流程」命中，也不能偷偷研究
    pack = wa.build_writing_ammo(
        [],
        topic="大麦购票流程怎么操作",
        task_goal="写教程",
        enable_external_research=True,
    )
    assert called["research"] == 0
    assert "external_research:assessment_failed" in pack.degraded
    assert "external_research:skipped" not in pack.degraded  # 失败 ≠ 正常 SKIP


def test_ammo_skip_overrides_trigger_hit(monkeypatch):
    """detect_trigger 命中也不能推翻 Assessment SKIP。"""
    import app.services.writing_ammo as wa
    from app.services.external_research_service import detect_trigger

    assert detect_trigger("大麦购票流程怎么操作", "", "写教程")  # 旧规则会命中

    called = {"n": 0}

    def fake_assess(*a, **kw):
        return ResearchNeedAssessmentResult(
            ok=True, decision=DECISION_SKIP, reason="本次只写主观体验"
        )

    def boom(**kw):
        called["n"] += 1
        raise AssertionError("no research")

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", fake_assess
    )
    monkeypatch.setattr(
        "app.services.external_research_service.run_external_research", boom
    )

    pack = wa.build_writing_ammo(
        [],
        topic="大麦购票流程怎么操作",
        task_goal="写教程",
        enable_external_research=True,
    )
    assert called["n"] == 0
    assert "external_research:skipped" in pack.degraded
    assert any(d.startswith("external_research_trigger_hint:") for d in pack.degraded)


def test_ammo_required_even_if_trigger_misses(monkeypatch):
    """旧规则不命中时，Assessment REQUIRED 仍应进入研究。"""
    import app.services.writing_ammo as wa
    from app.services.external_research_service import detect_trigger

    topic, angle, goal = "唱见鹿乃入门", "代表作梳理", "补充曲目清单"
    assert detect_trigger(topic, angle, goal) == []

    seen = {"called": False, "skip_gate": None}

    def fake_assess(*a, **kw):
        return ResearchNeedAssessmentResult(
            ok=True,
            decision=DECISION_REQUIRED,
            research_targets=[ResearchTarget(claim="代表作归属")],
        )

    def fake_research(**kw):
        seen["called"] = True
        seen["skip_gate"] = kw.get("skip_trigger_gate")
        return ExternalFactBlock(status=TASK_STATUS_COMPLETED, items=[])

    monkeypatch.setattr(
        "app.services.research_need_assessment.assess_research_need", fake_assess
    )
    monkeypatch.setattr(
        "app.services.external_research_service.run_external_research", fake_research
    )

    wa.build_writing_ammo(
        [],
        topic=topic,
        angle=angle,
        task_goal=goal,
        enable_external_research=True,
    )
    assert seen["called"] is True
    assert seen["skip_gate"] is True


def test_run_external_research_legacy_still_skips_without_trigger():
    from app.services import external_research_service as ers

    block = ers.run_external_research(
        topic="唱见鹿乃",
        angle="入门",
        task_goal="代表作清单",
    )
    assert block.status == TASK_STATUS_SKIPPED


def test_run_external_research_precomputed_claims_source(monkeypatch):
    from app.services import external_research_service as ers

    monkeypatch.setattr(ers, "generate_claims", lambda **kw: (_ for _ in ()).throw(
        AssertionError("no gen")
    ))

    class _FakeAgent:
        def invoke(self, *_a, **_k):
            return {"messages": []}

    def fake_create_agent(**kw):
        return _FakeAgent()

    monkeypatch.setattr(
        "langchain.agents.create_agent",
        fake_create_agent,
        raising=False,
    )
    # create_agent imported inside function — patch at langchain.agents
    import langchain.agents as la

    monkeypatch.setattr(la, "create_agent", fake_create_agent)

    block = ers.run_external_research(
        topic="唱见鹿乃",
        angle="入门",
        task_goal="代表作清单",
        precomputed_claims=[
            {
                "claim_id": "c1",
                "claim": "代表作归属",
                "priority": "high",
                "purpose": "x",
            }
        ],
        skip_trigger_gate=True,
        assessment_decision=DECISION_REQUIRED,
        decision_source="research_need_assessment",
        timeout_sec=1.0,
        web_search_limit=0,
        web_fetch_limit=0,
        model_call_limit=1,
    )
    assert block.research_meta.get("claims_source") == "precomputed"
    assert block.research_meta.get("trigger_gate_skipped") is True
    assert block.triggered_by == DECISION_REQUIRED
    # 预算极紧时仍应有结果结构（可能 budget_exhausted / partial）
    assert block.status in (
        TASK_STATUS_COMPLETED,
        "partial",
        "budget_exhausted",
        "failed",
    )


def test_creation_requirement_keyword_is_not_assessment_logic():
    """文档约定：孤立「要求」只影响旧规则，不作为 Assessment 契约。"""
    from app.services.external_research_service import detect_trigger

    hits = detect_trigger(
        "唱见鹿乃",
        "入门",
        "补充代表作\n\n【最终创作要求】只写已确认曲目",
    )
    assert "eligibility" in hits
    # Assessment 解析层本身不会因为该词强制 REQUIRED
    r = parse_assessment_payload(
        '{"decision":"SKIP","reason":"仅写作约束含要求字样，无外核缺口","research_targets":[]}'
    )
    assert r.decision == DECISION_SKIP
