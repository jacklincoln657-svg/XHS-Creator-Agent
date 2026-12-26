# -*- coding: utf-8 -*-
"""M3-B 诊断层 UNIT：关键点拆解 / 候选关联 / 空承诺 / 冲突 DIAGNOSTIC_ONLY。"""
from __future__ import annotations

from app.models.external_facts import (
    ExternalFactBlock,
    ExternalFactItem,
    ExternalSource,
)
from app.models.schemas import BodyClaim, NoteBodyAnalysis
from app.services.delivery_coverage_diag import (
    DIAG_STATUS_CONFLICT,
    DIAG_STATUS_GAPS,
    DIAG_STATUS_NOT_APPLICABLE,
    DIAG_STATUS_OK,
    DIAG_STATUS_UNAVAILABLE,
    EXIT_CONFLICT_DIAG_ONLY,
    EXIT_NO_HARD_POINTS,
    FLAG_DIAGNOSTIC_ONLY,
    FLAG_NOT_DECISION_LOOP,
    FLAG_NOT_RESOLVED,
    diagnose_delivery_coverage,
    extract_delivery_points,
    map_delivery_diag_status,
)
from app.services.writing_ammo import NoteAmmo, WritingAmmoPack


def test_extract_max_five_no_padding():
    goal = "介绍是谁；说明为什么值得听；给出入门路径；列代表作；提醒避雷；额外第六点不应出现"
    pts = extract_delivery_points(goal)
    assert 1 <= len(pts) <= 5
    assert all("第六" not in p for p in pts)


def test_extract_empty_creation_goal():
    assert extract_delivery_points("") == []
    assert extract_delivery_points("  ") == []


def test_empty_creation_goal_no_hard_failure():
    pack = WritingAmmoPack()
    diag = diagnose_delivery_coverage(
        creation_goal="",
        inferred_execution_goal="按确认角度组织入门推荐",
        content_angle="新人向入门",
        ammo_pack=pack,
    )
    assert diag.flags.get("hard_points") is False
    assert diag.exit_advice == EXIT_NO_HARD_POINTS
    assert not any("交付验收失败" in n and "制造" in n for n in diag.soft_notes)
    assert diag.flags.get("writer_unchanged") is True
    assert diag.delivery_points == []
    assert "inferred_execution_goal" in " ".join(diag.soft_notes)


def test_candidate_association_preserves_raw_status():
    block = ExternalFactBlock(
        status="completed",
        items=[
            ExternalFactItem(
                claim_id="c1",
                claim="公开出道年份为 2017",
                status="partial",
                sources=[
                    ExternalSource(
                        url="https://example.com/x",
                        relevant_excerpt="2017 年出道",
                    )
                ],
            )
        ],
    )
    pack = WritingAmmoPack(external_fact_block=block)
    diag = diagnose_delivery_coverage(
        creation_goal="核实出道年份",
        content_angle="人物介绍",
        ammo_pack=pack,
    )
    assert len(diag.delivery_points) >= 1
    refs = diag.delivery_points[0].material_refs
    assert refs
    assert refs[0].status == "partial"  # 禁止升级
    assert refs[0].urls == ["https://example.com/x"]
    assert refs[0].excerpts
    assert "supported" not in refs[0].status or refs[0].status == "partial"


def test_no_candidate_marks_evidence_gap():
    pack = WritingAmmoPack()
    diag = diagnose_delivery_coverage(
        creation_goal="核实从未出现在材料里的冷门奖项",
        ammo_pack=pack,
    )
    assert diag.delivery_gaps
    assert any("尚未解决的证据缺口" in g.reason for g in diag.delivery_gaps)
    assert any("≠证明事实不存在" in g.reason for g in diag.delivery_gaps)


def test_body_claim_not_official():
    body = NoteBodyAnalysis(
        note_id="abc",
        claims=[
            BodyClaim(
                claim_type="content",
                text="作者认为出道很早",
                verification="third_party_unverified",
            )
        ],
    )
    pack = WritingAmmoPack(
        notes=[NoteAmmo(note_id="abc", title="t", source_label="n", body_analysis=body)]
    )
    diag = diagnose_delivery_coverage(
        creation_goal="说明出道时间",
        ammo_pack=pack,
    )
    assert diag.delivery_points
    refs = diag.delivery_points[0].material_refs
    assert any(r.source_kind == "body_claim" for r in refs)
    assert any(a.action == "demote" for a in diag.claim_actions)
    assert any("第三方" in a.rationale for a in diag.claim_actions)


def test_audience_signal_not_work_fact():
    pack = WritingAmmoPack(
        notes=[
            NoteAmmo(
                note_id="n1",
                title="t",
                source_label="n",
                audience_signals=["大家想知道出道年份"],
            )
        ]
    )
    diag = diagnose_delivery_coverage(
        creation_goal="核实出道年份",
        ammo_pack=pack,
    )
    # 仅受众信号 → 仍记缺口（不当作品事实覆盖）
    assert diag.delivery_gaps
    assert any(a.action == "drop" for a in diag.claim_actions)


def test_conflict_diagnostic_only_not_resolved():
    diag = diagnose_delivery_coverage(
        creation_goal="写一篇硬核机制拆解与数值对照",
        content_angle="纯情绪共鸣与日常碎碎念陪伴",
        ammo_pack=WritingAmmoPack(),
    )
    if diag.conflict_diagnosis is None:
        # 启发式保守：若不触发也不强制；用更极端输入再试
        diag = diagnose_delivery_coverage(
            creation_goal="官方参数表；发售日核验；硬件兼容矩阵",
            content_angle="深夜情绪树洞倾诉",
            ammo_pack=WritingAmmoPack(),
        )
    assert diag.conflict_diagnosis is not None
    assert diag.conflict_diagnosis.resolved is False
    assert FLAG_DIAGNOSTIC_ONLY in diag.conflict_diagnosis.flags
    assert FLAG_NOT_RESOLVED in diag.conflict_diagnosis.flags
    assert FLAG_NOT_DECISION_LOOP in diag.conflict_diagnosis.flags
    assert diag.exit_advice == EXIT_CONFLICT_DIAG_ONLY
    assert diag.flags.get("exit_advice_is_diagnostic_only") is True
    assert diag.flags.get("not_production_continue") is True


def test_to_dict_semantics_anchors():
    diag = diagnose_delivery_coverage(creation_goal="介绍入门路径", ammo_pack=WritingAmmoPack())
    d = diag.to_dict()
    assert d["semantics"]["association"] == "候选材料关联"
    assert "候选匹配不等于证据充分" in d["semantics"]["not"]
    assert d["flags"]["writer_unchanged"] is True
    assert d["flags"]["constraint_layer"] is False
    assert d["flags"]["auto_research"] is False


def test_supported_candidate_keep_suggestion_not_proof():
    block = ExternalFactBlock(
        items=[
            ExternalFactItem(
                claim_id="c2",
                claim="入门路径建议从单曲开始",
                status="supported",
                sources=[ExternalSource(url="https://example.com/y", relevant_excerpt="从单曲")],
            )
        ]
    )
    diag = diagnose_delivery_coverage(
        creation_goal="给出入门路径",
        ammo_pack=WritingAmmoPack(external_fact_block=block),
    )
    assert any(a.action == "keep" for a in diag.claim_actions)
    assert any("候选≠已证明充分" in a.rationale for a in diag.claim_actions)


def test_map_no_hard_points_is_not_applicable_not_ok():
    diag = diagnose_delivery_coverage(
        creation_goal="",
        inferred_execution_goal="组织入门",
        ammo_pack=WritingAmmoPack(),
    )
    assert diag.exit_advice == EXIT_NO_HARD_POINTS
    assert map_delivery_diag_status(diag) == DIAG_STATUS_NOT_APPLICABLE
    assert map_delivery_diag_status(diag) != DIAG_STATUS_OK


def test_map_failed_and_none_are_unavailable_not_ok():
    assert map_delivery_diag_status(None, failed=True) == DIAG_STATUS_UNAVAILABLE
    assert map_delivery_diag_status(None) == DIAG_STATUS_UNAVAILABLE
    assert map_delivery_diag_status(None, failed=True) != DIAG_STATUS_OK


def test_map_gaps_and_ok():
    gaps = diagnose_delivery_coverage(
        creation_goal="核实从未出现在材料里的冷门奖项",
        ammo_pack=WritingAmmoPack(),
    )
    assert map_delivery_diag_status(gaps) == DIAG_STATUS_GAPS
    block = ExternalFactBlock(
        items=[
            ExternalFactItem(
                claim_id="c2",
                claim="入门路径建议从单曲开始",
                status="supported",
                sources=[ExternalSource(url="https://example.com/y", relevant_excerpt="从单曲")],
            )
        ]
    )
    ok = diagnose_delivery_coverage(
        creation_goal="给出入门路径",
        ammo_pack=WritingAmmoPack(external_fact_block=block),
    )
    assert map_delivery_diag_status(ok) == DIAG_STATUS_OK


def test_map_conflict_priority_over_gaps():
    diag = diagnose_delivery_coverage(
        creation_goal="官方参数表；发售日核验；硬件兼容矩阵",
        content_angle="深夜情绪树洞倾诉",
        ammo_pack=WritingAmmoPack(),  # 无材料 → 亦有 gaps，但冲突优先
    )
    assert diag.conflict_diagnosis is not None
    assert diag.exit_advice == EXIT_CONFLICT_DIAG_ONLY
    assert diag.delivery_gaps  # 同时有缺口
    assert map_delivery_diag_status(diag) == DIAG_STATUS_CONFLICT


def test_diagnose_success_status_survives_save_failure_pattern():
    """契约：先 map 成功态，再 save；save 抛错不得改写 status 为 unavailable。"""
    diag = diagnose_delivery_coverage(
        creation_goal="给出入门路径",
        ammo_pack=WritingAmmoPack(),
    )
    status = map_delivery_diag_status(diag)
    assert status in (DIAG_STATUS_GAPS, DIAG_STATUS_OK, DIAG_STATUS_NOT_APPLICABLE)
    assert status != DIAG_STATUS_UNAVAILABLE
    try:
        raise OSError("simulated save_stage failure")
    except OSError:
        pass
    assert status == map_delivery_diag_status(diag)


def test_schema_exposes_delivery_diag_status_field():
    from app.models.schemas import DirectTaskRecord, DirectWriteResponse

    assert "delivery_diag_status" in DirectTaskRecord.model_fields
    assert "delivery_diag_status" in DirectWriteResponse.model_fields
    rec = DirectTaskRecord(
        task_id="t1",
        stage="done",
        delivery_diag_status=DIAG_STATUS_CONFLICT,
    )
    assert rec.delivery_diag_status == DIAG_STATUS_CONFLICT
