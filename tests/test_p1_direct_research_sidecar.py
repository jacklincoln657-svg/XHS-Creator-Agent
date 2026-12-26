# -*- coding: utf-8 -*-
"""P1-1B / 1B.1 离线验证：Direct 研究链 Sidecar（零网络 / 零真实 LLM）。"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from app.models.external_facts import (
    DECISION_REQUIRED,
    DECISION_SKIP,
    ExternalFactBlock,
    FACT_STATUS_UNVERIFIED,
)
from app.services.debug_direct_research_sidecar import (
    SIDECAR_KWARG,
    DirectResearchSidecar,
    _redact,
)
from app.services.evidence_scope import build_evidence_scope, format_evidence_scope
from app.services.material_blocks import compose_external_reference_material
from app.services.writing_ammo import WritingAmmoPack, _attach_external_reference


def _fake_assessment(
    *,
    decision: str,
    ok: bool = True,
    research_targets: List[Any] | None = None,
    content_directions: List[Any] | None = None,
    reason: str = "offline",
    error: str = "",
) -> Any:
    class _A:
        def __init__(self) -> None:
            self.ok = ok
            self.decision = decision
            self.reason = reason
            self.error = error
            self.research_targets = list(research_targets or [])
            self.content_directions = list(content_directions or [])
            self.evidence_gaps = ["gap_offline"]
            self.source_preferences = ["prefer_official"]

        def model_dump(self, mode: str = "json") -> Dict[str, Any]:
            return {
                "ok": self.ok,
                "decision": self.decision,
                "reason": self.reason,
                "error": self.error,
                "research_targets": self.research_targets,
                "content_directions": self.content_directions,
                "evidence_gaps": self.evidence_gaps,
                "source_preferences": self.source_preferences,
                "mode": mode,
            }

    return _A()


def _minimal_block(**kwargs: Any) -> ExternalFactBlock:
    return ExternalFactBlock(
        status=kwargs.get("status", "partial"),
        items=kwargs.get("items")
        or [
            {
                "claim_id": "c1",
                "claim": "offline claim",
                "status": FACT_STATUS_UNVERIFIED,
                "conclusion": "offline conclusion",
                "sources": [],
            }
        ],
        content_findings=kwargs.get("content_findings")
        or [
            {
                "direction_id": "d1",
                "direction": "offline dir",
                "finding": "offline finding text",
                "support_status": "unverified",
                "sources": [],
            }
        ],
        research_meta=kwargs.get(
            "research_meta",
            {
                "result_source": "finish_research_tool",
                "findings_source": "finish_research_tool",
                "termination_reason": "finish_research",
                "wrapup_result": "",
            },
        ),
        budget_used=kwargs.get(
            "budget_used",
            {
                "fetch_requests": 2,
                "fetch_successes": 2,
                "fetch_failures": {},
                "fetch_calls": 2,
            },
        ),
    )


def _patch_required_path(monkeypatch, block: ExternalFactBlock):
    import app.services.external_research_service as ers
    import app.services.research_need_assessment as rna

    assess = _fake_assessment(
        decision=DECISION_REQUIRED,
        research_targets=[
            {"claim_id": "c1", "claim": "x", "priority": "high", "purpose": "p"}
        ],
        content_directions=[
            {
                "direction_id": "d1",
                "direction": "dir",
                "purpose": "p",
                "expected_value": "v",
                "priority": "high",
            }
        ],
    )
    monkeypatch.setattr(rna, "assess_research_need", lambda **k: assess)
    monkeypatch.setattr(
        rna, "normalize_targets_to_claims", lambda targets: list(targets)
    )
    monkeypatch.setattr(ers, "detect_trigger", lambda *a, **k: [])
    monkeypatch.setattr(ers, "run_external_research", lambda **k: block)
    return assess


def test_sidecar_captures_fact_block_and_assessment(monkeypatch, tmp_path):
    import app.services.external_research_service as ers
    import app.services.research_need_assessment as rna
    from app.services import debug_artifacts as da

    monkeypatch.setattr(da, "ARTIFACT_ROOT", tmp_path)

    assess = _fake_assessment(
        decision=DECISION_REQUIRED,
        research_targets=[
            {"claim_id": "c1", "claim": "x", "priority": "high", "purpose": "p"}
        ],
        content_directions=[
            {
                "direction_id": "d1",
                "direction": "dir",
                "purpose": "p",
                "expected_value": "v",
                "priority": "high",
            }
        ],
    )
    block = _minimal_block()
    calls = {"run": 0}

    monkeypatch.setattr(rna, "assess_research_need", lambda **k: assess)
    monkeypatch.setattr(
        rna, "normalize_targets_to_claims", lambda targets: list(targets)
    )
    monkeypatch.setattr(ers, "detect_trigger", lambda *a, **k: [])

    def _fake_run(**kwargs):
        calls["run"] += 1
        assert SIDECAR_KWARG not in kwargs
        assert "_p1_research_sidecar" not in kwargs
        return block

    monkeypatch.setattr(ers, "run_external_research", _fake_run)

    sc = DirectResearchSidecar(writer_run_id="direct_writer_offline_sidecar_1")
    pack = WritingAmmoPack()
    _attach_external_reference(
        pack,
        topic="t",
        angle="a",
        goal="g",
        task_goal="tg",
        notes=[],
        extra={SIDECAR_KWARG: sc},
    )

    assert calls["run"] == 1
    assert sc.payload["assessment"]["decision"] == DECISION_REQUIRED
    assert sc.payload["assessment"]["model_dump"]["evidence_gaps"] == ["gap_offline"]
    ext = sc.payload["external_research"]
    assert ext["branch"] == "ran_external_research"
    assert ext["called_run_external_research"] is True
    assert ext["external_fact_block"]["budget_used"]["fetch_requests"] == 2
    assert ext["research_meta"]["result_source"] == "finish_research_tool"
    expected_render = compose_external_reference_material(
        block, for_writer=True
    )
    assert pack.external_reference_block == expected_render
    assert sc.payload["writing_ammo"]["external_reference_block"] == expected_render
    assert "finish_observability" not in pack.external_reference_block

    path = sc.flush()
    assert path is not None and path.is_file()
    # 幂等：二次 flush 不另写文件
    path2 = sc.flush()
    assert path2 == path
    stamped = list(tmp_path.rglob("01c_p1_research_sidecar_*.json"))
    assert stamped == []
    d = pack.to_dict()
    assert "external_fact_block" not in d
    assert "research_meta" not in d


def test_sidecar_skip_reuses_existing(monkeypatch, tmp_path):
    import app.services.external_research_service as ers
    import app.services.research_need_assessment as rna
    from app.services import debug_artifacts as da

    monkeypatch.setattr(da, "ARTIFACT_ROOT", tmp_path)
    existing = _minimal_block(status="partial")
    assess = _fake_assessment(decision=DECISION_SKIP)
    monkeypatch.setattr(rna, "assess_research_need", lambda **k: assess)
    monkeypatch.setattr(ers, "detect_trigger", lambda *a, **k: [])

    def _should_not_run(**kwargs):
        raise AssertionError("run_external_research must not be called on SKIP")

    monkeypatch.setattr(ers, "run_external_research", _should_not_run)

    sc = DirectResearchSidecar(writer_run_id="direct_writer_offline_skip")
    pack = WritingAmmoPack()
    _attach_external_reference(
        pack,
        topic="t",
        angle="a",
        goal="g",
        task_goal="tg",
        notes=[],
        extra={SIDECAR_KWARG: sc, "existing_fact_block": existing},
    )
    assert sc.payload["external_research"]["branch"] == "skip_reused_existing"
    assert sc.payload["external_research"]["reused_existing_fact_block"] is True
    assert sc.payload["external_research"]["called_run_external_research"] is False
    assert pack.external_reference_block
    assert "reused_existing_fact_block" in ",".join(pack.degraded)


def test_sidecar_research_exception_fallback(monkeypatch, tmp_path):
    import app.services.external_research_service as ers
    import app.services.research_need_assessment as rna
    from app.services import debug_artifacts as da

    monkeypatch.setattr(da, "ARTIFACT_ROOT", tmp_path)
    existing = _minimal_block()
    assess = _fake_assessment(
        decision=DECISION_REQUIRED,
        research_targets=[
            {"claim_id": "c1", "claim": "x", "priority": "high", "purpose": "p"}
        ],
    )
    monkeypatch.setattr(rna, "assess_research_need", lambda **k: assess)
    monkeypatch.setattr(rna, "normalize_targets_to_claims", lambda t: list(t))
    monkeypatch.setattr(ers, "detect_trigger", lambda *a, **k: [])

    def _boom(**kwargs):
        raise RuntimeError("offline_boom")

    monkeypatch.setattr(ers, "run_external_research", _boom)

    sc = DirectResearchSidecar(writer_run_id="direct_writer_offline_fail")
    pack = WritingAmmoPack()
    _attach_external_reference(
        pack,
        topic="t",
        angle="a",
        goal="g",
        task_goal="tg",
        notes=[],
        extra={SIDECAR_KWARG: sc, "existing_fact_block": existing},
    )
    assert sc.payload["external_research"]["branch"] == "run_external_research_exception"
    assert sc.payload["external_research"]["reused_existing_fact_block"] is True
    assert "fallback_to_existing_fact_block" in ",".join(pack.degraded)
    assert pack.external_reference_block == compose_external_reference_material(
        existing, for_writer=True
    )


def test_sidecar_obs_failure_does_not_break_business(monkeypatch, tmp_path):
    """观测抛错：业务仍成功；不再写入 pack.degraded。"""
    from app.services import debug_artifacts as da

    monkeypatch.setattr(da, "ARTIFACT_ROOT", tmp_path)
    block = _minimal_block()
    _patch_required_path(monkeypatch, block)

    sc = DirectResearchSidecar(writer_run_id="direct_writer_offline_obsfail")

    def _boom_record(*a, **k):
        raise RuntimeError("obs_boom")

    sc.record_assessment = _boom_record  # type: ignore[method-assign]
    sc.record_external_research = _boom_record  # type: ignore[method-assign]
    sc.record_ammo_render = _boom_record  # type: ignore[method-assign]

    pack = WritingAmmoPack()
    _attach_external_reference(
        pack,
        topic="t",
        angle="a",
        goal="g",
        task_goal="tg",
        notes=[],
        extra={SIDECAR_KWARG: sc},
    )
    assert pack.external_reference_block == compose_external_reference_material(
        block, for_writer=True
    )
    assert not any(str(x).startswith("p1_sidecar_obs_fail:") for x in pack.degraded)
    assert sc.observation_errors
    assert any("obs_boom" in e for e in sc.observation_errors)


def test_to_dict_unchanged_without_sidecar_fields():
    pack = WritingAmmoPack(external_reference_block="hello")
    d = pack.to_dict()
    assert set(d.keys()) >= {
        "external_reference_block",
        "degraded",
        "selected_note_ids",
    }
    assert "external_fact_block" not in d
    assert "research_meta" not in d


# ── P1-1B.1 新增验收 ──────────────────────────────────────────────────


def test_obs_fail_strategy_input_unchanged(monkeypatch, tmp_path):
    """验收1：观测异常时 Strategy 相关输入（degraded / evidence_scope）与正常一致。"""
    from app.services import debug_artifacts as da

    monkeypatch.setattr(da, "ARTIFACT_ROOT", tmp_path)
    block = _minimal_block()
    _patch_required_path(monkeypatch, block)

    sc_ok = DirectResearchSidecar(writer_run_id="direct_writer_obs_ok")
    pack_ok = WritingAmmoPack()
    _attach_external_reference(
        pack_ok,
        topic="t",
        angle="a",
        goal="g",
        task_goal="tg",
        notes=[],
        extra={SIDECAR_KWARG: sc_ok},
    )

    sc_bad = DirectResearchSidecar(writer_run_id="direct_writer_obs_bad")

    def _boom(*a, **k):
        raise RuntimeError("obs_boom")

    sc_bad.record_assessment = _boom  # type: ignore[method-assign]
    sc_bad.record_external_research = _boom  # type: ignore[method-assign]
    sc_bad.record_ammo_render = _boom  # type: ignore[method-assign]

    pack_bad = WritingAmmoPack()
    _attach_external_reference(
        pack_bad,
        topic="t",
        angle="a",
        goal="g",
        task_goal="tg",
        notes=[],
        extra={SIDECAR_KWARG: sc_bad},
    )

    assert pack_ok.degraded == pack_bad.degraded
    assert pack_ok.external_reference_block == pack_bad.external_reference_block
    scope_ok = format_evidence_scope(build_evidence_scope(pack_ok))
    scope_bad = format_evidence_scope(build_evidence_scope(pack_bad))
    assert scope_ok == scope_bad
    assert "p1_sidecar_obs_fail" not in scope_bad
    assert sc_bad.observation_errors


def test_pipeline_mid_exception_still_flushes_sidecar(monkeypatch, tmp_path):
    """验收2：中途 Strategy 异常后 Sidecar 仍有部分落盘。"""
    from app.models.schemas import (
        AgentRunRequest,
        NoteItem,
        OpportunityCandidate,
    )
    from app.services import debug_artifacts as da
    from app.services.direct import writer_service as dws
    from app.services.writing_ammo import WritingAmmoPack

    monkeypatch.setattr(da, "ARTIFACT_ROOT", tmp_path)

    def fake_analyze(notes):
        return type(
            "AnalyzeStub",
            (),
            {
                "total_count": len(notes or []),
                "top_notes": [],
                "summary": "ok",
                "top_keywords": [],
                "top_tags": [],
                "title_patterns": [],
                "insight_points": [],
                "title_feature_stats": {
                    "average_title_length": 0.0,
                    "titles_with_numbers": 0,
                    "titles_with_recommendation_words": 0,
                    "titles_with_question_marks": 0,
                },
                "model_dump": lambda self=None, **kw: {"summary": "ok"},
            },
        )()

    monkeypatch.setattr(dws, "analyze_notes", fake_analyze)

    monkeypatch.setattr(
        dws,
        "build_writing_ammo",
        lambda *a, **k: WritingAmmoPack(
            content_material_block="【内容材料】stub",
            audience_insight_block="【受众洞察】stub",
            external_reference_block="",
        ),
    )

    def boom_decide(**kwargs):
        raise RuntimeError("strategy_mid_fail")

    monkeypatch.setattr(dws, "decide_expression_strategy", boom_decide)

    req = AgentRunRequest(
        audience="大学生女性",
        tone="",
        topic_count=1,
        content_count_per_topic=1,
        material_source="items",
        research_subject="职场新人",
        task_goal="真实分享",
        content_angle="想知道怎么熬过开会地狱",
        items=[
            NoteItem(
                title="试用期崩溃了",
                content="每天开会到很晚，很焦虑。" * 5,
                likes=10,
                url="https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaa",
            )
        ],
        selected_opportunity_snapshot=OpportunityCandidate(
            index=0,
            title="试用期如何撑过焦虑周",
            audience_need="想知道怎么熬过开会地狱",
            novelty="给可执行的小步骤",
            limitations="样本有限",
            claim_type="hypothesis",
            evidence_strength="weak",
            evidence=[],
        ),
    )

    with pytest.raises(RuntimeError, match="strategy_mid_fail"):
        dws.run_direct_content_pipeline(req, enable_external_research=False)

    files = list(tmp_path.rglob("01c_p1_research_sidecar.json"))
    assert len(files) == 1
    data = json.loads(files[0].read_text(encoding="utf-8"))
    # enable_external_research=False 时管线在 Strategy 前已 record 外研分支
    assert data["external_research"]["branch"] == "external_research_disabled"
    assert data["writing_ammo"] is not None
    assert data["strategy"] is None


def test_flush_exception_does_not_mask_business_error(monkeypatch, tmp_path):
    """验收3：flush 异常不覆盖原业务异常。"""
    from app.models.schemas import (
        AgentRunRequest,
        NoteItem,
        OpportunityCandidate,
    )
    from app.services import debug_artifacts as da
    from app.services.direct import writer_service as dws
    from app.services.writing_ammo import WritingAmmoPack

    monkeypatch.setattr(da, "ARTIFACT_ROOT", tmp_path)

    monkeypatch.setattr(
        dws,
        "analyze_notes",
        lambda notes: type(
            "A",
            (),
            {
                "total_count": 0,
                "top_notes": [],
                "summary": "ok",
                "top_keywords": [],
                "top_tags": [],
                "title_patterns": [],
                "insight_points": [],
                "title_feature_stats": {
                    "average_title_length": 0.0,
                    "titles_with_numbers": 0,
                    "titles_with_recommendation_words": 0,
                    "titles_with_question_marks": 0,
                },
                "model_dump": lambda self=None, **kw: {},
            },
        )(),
    )
    monkeypatch.setattr(
        dws,
        "build_writing_ammo",
        lambda *a, **k: WritingAmmoPack(
            content_material_block="x",
            audience_insight_block="y",
        ),
    )
    monkeypatch.setattr(
        dws,
        "decide_expression_strategy",
        lambda **k: (_ for _ in ()).throw(RuntimeError("biz_boom")),
    )

    orig_flush = DirectResearchSidecar.flush

    def boom_flush(self):
        raise IOError("flush_boom")

    monkeypatch.setattr(DirectResearchSidecar, "flush", boom_flush)

    req = AgentRunRequest(
        audience="大学生女性",
        tone="",
        topic_count=1,
        content_count_per_topic=1,
        material_source="items",
        research_subject="职场新人",
        task_goal="真实分享",
        content_angle="角度",
        items=[
            NoteItem(
                title="t",
                content="正文" * 20,
                likes=1,
                url="https://www.xiaohongshu.com/explore/bbbbbbbbbbbbbbbb",
            )
        ],
        selected_opportunity_snapshot=OpportunityCandidate(
            index=0,
            title="标题",
            audience_need="需求",
            novelty="新",
            limitations="限",
            claim_type="hypothesis",
            evidence_strength="weak",
            evidence=[],
        ),
    )

    with pytest.raises(RuntimeError, match="biz_boom"):
        dws.run_direct_content_pipeline(req, enable_external_research=False)

    # 恢复无关；monkeypatch 会自动还原
    _ = orig_flush


def test_redact_sensitive_url_query_and_credentials():
    """验收4：敏感 URL query / Bearer / API Key 脱敏。"""
    payload = {
        "url": "https://api.example.com/search?q=hanser&api_key=SECRETKEY123&page=1",
        "header": "Authorization Bearer FAKESECRET_w2x3y4z5a6b7c8d9e0f1",
        "note": "api_key=sk-abcdefghijklmnopqrstuvwxyz",
        "tavily": "tvly-FAKESECRET_s2t3u4v5w6x7y8z9a0b1",
        "nested": {"access_token": "should_be_key_redacted"},
    }
    out = _redact(payload)
    dumped = json.dumps(out, ensure_ascii=False)
    assert "SECRETKEY123" not in dumped
    assert "tok_ABCDEFGH12345678" not in dumped
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in dumped
    assert "tvly-ABCDEFGHIJKLMNOP" not in dumped
    assert out["nested"]["access_token"] == "***REDACTED***"
    assert "q=hanser" in out["url"]
    assert "page=1" in out["url"]
    assert "***REDACTED***" in out["url"]
    assert "Bearer ***REDACTED***" in out["header"]


def test_redact_preserves_ordinary_research_text():
    """验收5：普通研究文本与非敏感 URL 保持不变。"""
    text = (
        "作品《某某》官方站点 https://www.example.com/works/foo?utm_source=xhs&ref=doc "
        "结论：上线日为 2024-01-01，票房约 1.2 亿。"
    )
    out = _redact({"finding": text, "title": "某某"})
    assert out["finding"] == text
    assert out["title"] == "某某"
