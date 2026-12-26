# -*- coding: utf-8 -*-
"""M3-A：WritingAmmoPack 结构化研究上下文保留（离线 UNIT）。"""
from __future__ import annotations

from typing import Any
from unittest.mock import patch

from app.models.external_facts import (
    DECISION_SKIP,
    DECISION_USEFUL,
    ContentResearchDirection,
    ExternalFactBlock,
    ExternalFactItem,
    ExternalSource,
    ResearchNeedAssessmentResult,
    ResearchTarget,
)
from app.services.writing_ammo import (
    ResearchAssessmentSummary,
    WritingAmmoPack,
    build_writing_ammo,
)


def _minimal_block(*, status: str = "completed") -> ExternalFactBlock:
    return ExternalFactBlock(
        status=status,
        items=[
            ExternalFactItem(
                claim_id="c1",
                claim="公开发行年份为 2020",
                status="supported",
                sources=[
                    ExternalSource(
                        url="https://example.com/a",
                        title="来源A",
                        relevant_excerpt="发行于 2020 年",
                    )
                ],
            )
        ],
        content_findings=[],
    )


def _useful_assessment() -> ResearchNeedAssessmentResult:
    return ResearchNeedAssessmentResult(
        ok=True,
        decision=DECISION_USEFUL,
        reason="需要核验发行年份",
        research_targets=[
            ResearchTarget(claim="公开发行年份为 2020", priority="high", purpose="入门")
        ],
        content_directions=[
            ContentResearchDirection(
                direction="入门听歌路径",
                purpose="服务推荐",
                expected_value="可执行顺序",
            )
        ],
        evidence_gaps=["材料未给出发行年"],
    )


def test_to_dict_excludes_structured_research_fields():
    pack = WritingAmmoPack(
        external_reference_block="【外部事实】x",
        external_fact_block=_minimal_block(),
        research_assessment_summary=ResearchAssessmentSummary(
            decision=DECISION_USEFUL, reason="r"
        ),
    )
    d = pack.to_dict()
    assert "external_fact_block" not in d
    assert "research_assessment_summary" not in d
    assert "external_reference_block" in d
    assert d["external_reference_block"] == "【外部事实】x"
    expected = {
        "selected_note_ids",
        "on_demand_analyze_count",
        "analyze_budget_exhausted_ids",
        "degraded",
        "prompt_block",
        "prompt_block_chars",
        "content_material_block",
        "content_material_block_chars",
        "audience_insight_block",
        "audience_insight_block_chars",
        "style_reference_block",
        "style_reference_block_chars",
        "external_reference_block",
        "external_reference_block_chars",
        "notes",
    }
    assert set(d.keys()) == expected


def test_external_research_off_keeps_structured_fields_none():
    pack = build_writing_ammo(
        [],
        topic="t",
        angle="a",
        enable_external_research=False,
    )
    assert pack.external_fact_block is None
    assert pack.research_assessment_summary is None
    d = pack.to_dict()
    assert "external_fact_block" not in d
    assert "research_assessment_summary" not in d


def test_external_success_retains_fact_block_and_assessment():
    block = _minimal_block()
    assessment = _useful_assessment()
    rendered = "【外部事实参考】\n发行年份：2020（supported）"

    with patch(
        "app.services.research_need_assessment.assess_research_need",
        return_value=assessment,
    ), patch(
        "app.services.external_research_service.detect_trigger",
        return_value=[],
    ), patch(
        "app.services.research_need_assessment.normalize_targets_to_claims",
        return_value=[{"claim": "公开发行年份为 2020", "claim_id": "c1"}],
    ), patch(
        "app.services.external_research_service.run_external_research",
        return_value=block,
    ), patch(
        "app.services.material_blocks.compose_external_reference_material",
        return_value=rendered,
    ):
        pack = build_writing_ammo(
            [],
            topic="鹿乃",
            angle="入门",
            task_goal="推荐笔记",
            enable_external_research=True,
        )

    assert isinstance(pack, WritingAmmoPack)
    assert pack.external_reference_block == rendered
    assert pack.external_fact_block is block
    assert pack.external_fact_block.status == "completed"
    assert pack.external_fact_block.items[0].status == "supported"
    assert pack.external_fact_block.items[0].sources[0].url == "https://example.com/a"
    assert pack.external_fact_block.items[0].sources[0].relevant_excerpt
    assert pack.research_assessment_summary is not None
    assert pack.research_assessment_summary.decision == DECISION_USEFUL
    assert pack.research_assessment_summary.reason == "需要核验发行年份"
    assert "材料未给出发行年" in pack.research_assessment_summary.evidence_gaps
    assert len(pack.research_assessment_summary.research_targets) == 1
    assert len(pack.research_assessment_summary.content_directions) == 1
    assert "external_fact_block" not in pack.to_dict()
    assert "research_assessment_summary" not in pack.to_dict()


def test_skip_without_existing_keeps_assessment_fact_none():
    assessment = ResearchNeedAssessmentResult(
        ok=True,
        decision=DECISION_SKIP,
        reason="材料已够",
        research_targets=[],
        content_directions=[],
        evidence_gaps=[],
    )
    with patch(
        "app.services.research_need_assessment.assess_research_need",
        return_value=assessment,
    ), patch(
        "app.services.external_research_service.detect_trigger",
        return_value=[],
    ), patch(
        "app.services.external_research_service.run_external_research"
    ) as run_ext:
        pack = build_writing_ammo(
            [],
            topic="t",
            enable_external_research=True,
        )
        run_ext.assert_not_called()

    assert pack.research_assessment_summary is not None
    assert pack.research_assessment_summary.decision == DECISION_SKIP
    assert pack.external_fact_block is None
    assert pack.external_reference_block == ""


def test_skip_reuses_existing_fact_block():
    existing = _minimal_block(status="partial")
    assessment = ResearchNeedAssessmentResult(
        ok=True, decision=DECISION_SKIP, reason="复用", research_targets=[]
    )
    rendered = "REUSED_BLOCK"

    with patch(
        "app.services.research_need_assessment.assess_research_need",
        return_value=assessment,
    ), patch(
        "app.services.external_research_service.detect_trigger",
        return_value=[],
    ), patch(
        "app.services.material_blocks.compose_external_reference_material",
        return_value=rendered,
    ), patch(
        "app.services.external_research_service.run_external_research"
    ) as run_ext:
        pack = build_writing_ammo(
            [],
            topic="t",
            enable_external_research=True,
            external_research_kwargs={"existing_fact_block": existing},
        )
        run_ext.assert_not_called()

    assert pack.external_reference_block == rendered
    assert pack.external_fact_block is existing
    assert pack.external_fact_block.status == "partial"
    assert pack.research_assessment_summary.decision == DECISION_SKIP


def test_assessment_failed_retains_summary_no_fact_block():
    assessment = ResearchNeedAssessmentResult(
        ok=False,
        decision="",
        reason="",
        error="parse_error",
        research_targets=[],
    )
    with patch(
        "app.services.research_need_assessment.assess_research_need",
        return_value=assessment,
    ), patch(
        "app.services.external_research_service.detect_trigger",
        return_value=[],
    ), patch(
        "app.services.external_research_service.run_external_research"
    ) as run_ext:
        pack = build_writing_ammo(
            [],
            topic="t",
            enable_external_research=True,
        )
        run_ext.assert_not_called()

    assert pack.external_fact_block is None
    assert pack.research_assessment_summary is not None
    assert pack.research_assessment_summary.ok is False
    assert pack.research_assessment_summary.error == "parse_error"
    assert any("assessment_failed" in x for x in pack.degraded)


def test_run_external_fail_falls_back_and_retains_existing():
    existing = _minimal_block()
    assessment = _useful_assessment()

    with patch(
        "app.services.research_need_assessment.assess_research_need",
        return_value=assessment,
    ), patch(
        "app.services.external_research_service.detect_trigger",
        return_value=[],
    ), patch(
        "app.services.research_need_assessment.normalize_targets_to_claims",
        return_value=[{"claim": "x", "claim_id": "c1"}],
    ), patch(
        "app.services.external_research_service.run_external_research",
        side_effect=RuntimeError("boom"),
    ), patch(
        "app.services.material_blocks.compose_external_reference_material",
        return_value="FALLBACK",
    ):
        pack = build_writing_ammo(
            [],
            topic="t",
            enable_external_research=True,
            external_research_kwargs={"existing_fact_block": existing},
        )

    assert pack.external_reference_block == "FALLBACK"
    assert pack.external_fact_block is existing
    assert any("external_research_fail" in x for x in pack.degraded)
    assert pack.research_assessment_summary.decision == DECISION_USEFUL
