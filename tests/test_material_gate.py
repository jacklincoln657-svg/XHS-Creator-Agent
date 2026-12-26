"""material_gate：互动分档、相关性过滤 + 互动排序 + 截断、LLM 失败/解析边界。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.models.schemas import ResearchBrief
from app.services.research.material_gate import (
    GateCandidate,
    MaterialGateEval,
    MaterialGateLLMOut,
    MetricBands,
    band_engagement_pool,
    band_single_metric,
    evaluate_note_llm,
    is_eligible,
    overall_engagement,
    select_candidates,
)


def test_same_value_same_band():
    levels = band_single_metric([10, 10, 100, 100, 50])
    assert levels[0] == levels[1]
    assert levels[2] == levels[3]


def test_real_zero_participates_not_missing():
    levels = band_single_metric([0, 0, 50, 100])
    assert levels[0] == "low"
    assert levels[1] == "low"
    assert "unknown" not in levels


def test_missing_is_unknown():
    levels = band_single_metric([None, 1, 2, 3])
    assert levels[0] == "unknown"
    assert all(x != "unknown" for x in levels[1:])


def test_overall_needs_two_present():
    assert overall_engagement(["high", "unknown", "unknown"]) == "unknown"
    assert overall_engagement(["high", "high", "low"]) == "high"
    assert overall_engagement(["low", "low", "high"]) == "low"
    assert overall_engagement(["high", "low", "medium"]) == "medium"


def test_pool_bands_alignment():
    rows = [
        {"likes": 1, "collects": 1, "comments": 1},
        {"likes": 100, "collects": 100, "comments": 100},
        {"likes": 50, "collects": None, "comments": 50},
    ]
    bands = band_engagement_pool(rows)
    assert bands[0].overall_level == "low"
    assert bands[1].overall_level == "high"
    assert bands[2].collects_level == "unknown"
    assert bands[2].overall_level in ("medium", "high", "low")  # two present


def test_band_boundary_n1_n2():
    assert band_single_metric([7]) == ["medium"]
    assert band_single_metric([7, 9]) == ["low", "high"]


def _cand(
    nid: str,
    order: int,
    direction: str,
    eng: str,
) -> GateCandidate:
    return GateCandidate(
        note_id=nid,
        stage_a_order=order,
        title=nid,
        eval=MaterialGateEval(
            note_id=nid,
            status="ok",
            direction_level=direction,  # type: ignore[arg-type]
        ),
        engagement=MetricBands(
            likes_level=eng,  # type: ignore[arg-type]
            collects_level=eng,  # type: ignore[arg-type]
            comments_level=eng,  # type: ignore[arg-type]
            overall_level=eng,  # type: ignore[arg-type]
            likes_value=1,
            collects_value=1,
            comments_value=1,
        ),
    )


def test_relevance_filter_keeps_high_and_medium_only():
    cands = [
        _cand("hi", 1, "high", "medium"),
        _cand("md", 2, "medium", "medium"),
        _cand("lo", 3, "low", "high"),
    ]
    result = select_candidates(cands, max_n=20)
    ids = [c.note_id for c in result.selected]
    assert set(ids) == {"hi", "md"}
    assert "lo" not in ids
    assert any(r["note_id"] == "lo" and r["reason"] == "irrelevant" for r in result.rejected)


def test_engagement_outranks_direction():
    """medium+高互动 优先于 high+低互动（先相关，再优先表现好的素材）。"""
    cands = [
        _cand("high_low_eng", 1, "high", "low"),
        _cand("medium_high_eng", 2, "medium", "high"),
    ]
    result = select_candidates(cands, max_n=20)
    assert [c.note_id for c in result.selected] == ["medium_high_eng", "high_low_eng"]


def test_direction_breaks_engagement_tie():
    cands = [
        _cand("medium_first", 1, "medium", "high"),
        _cand("high_second", 2, "high", "high"),
    ]
    result = select_candidates(cands, max_n=20)
    assert [c.note_id for c in result.selected] == ["high_second", "medium_first"]


def test_candidate_order_breaks_full_tie():
    cands = [
        _cand("later", 9, "medium", "medium"),
        _cand("earlier", 2, "medium", "medium"),
    ]
    result = select_candidates(cands, max_n=20)
    assert [c.note_id for c in result.selected] == ["earlier", "later"]


def test_cap_and_no_forced_fill():
    many = [_cand(f"n{i}", i, "medium", "low") for i in range(30)]
    result = select_candidates(many, max_n=20)
    assert len(result.selected) == 20
    assert sum(1 for r in result.rejected if r["reason"] == "over_cap") == 10

    few = [_cand("only", 1, "medium", "low")]
    result = select_candidates(few, max_n=20)
    assert len(result.selected) == 1


def test_failed_eval_not_selected():
    c = GateCandidate(
        note_id="z",
        stage_a_order=1,
        eval=MaterialGateEval(note_id="z", status="failed", error="boom"),
        engagement=MetricBands(
            likes_level="high",
            collects_level="high",
            comments_level="high",
            overall_level="high",
            likes_value=1,
            collects_value=1,
            comments_value=1,
        ),
    )
    result = select_candidates([c], max_n=20)
    assert result.selected == []
    assert result.rejected[0]["reason"] == "eval_failed"


def test_is_eligible():
    assert is_eligible(MaterialGateEval(note_id="a", status="ok", direction_level="high"))
    assert is_eligible(MaterialGateEval(note_id="b", status="ok", direction_level="medium"))
    assert not is_eligible(MaterialGateEval(note_id="c", status="ok", direction_level="low"))
    assert not is_eligible(MaterialGateEval(note_id="d", status="incomplete"))


def test_llm_out_ok_requires_level():
    with pytest.raises(ValidationError):
        MaterialGateLLMOut(status="ok", direction_level=None)


def test_llm_out_failed_strips_level():
    out = MaterialGateLLMOut(status="failed", direction_level="low", reason="x")
    assert out.direction_level is None


def _brief() -> ResearchBrief:
    return ResearchBrief(
        status="ready",
        task_goal="t",
        creation_goal="c",
        subject="s",
        search_keywords=["k1", "k2"],
        assistant_reply="ok",
    )


def test_evaluate_blank_body_incomplete():
    brief = _brief()
    ev = evaluate_note_llm(
        brief=brief,
        note_id="n1",
        title="t",
        raw_content="   \n  ",
    )
    assert ev.status == "incomplete"
    assert ev.direction_level is None


def test_evaluate_short_body_not_preempted():
    """短正文但含明确具体内容 → 不再被长度门槛拦截，交由模型判断。"""
    brief = _brief()
    seen = {}

    def _ok(vars_):
        seen["body"] = vars_["body"]
        return MaterialGateLLMOut(status="ok", direction_level="medium", reason="r", evidence="e")

    ev = evaluate_note_llm(
        brief=brief,
        note_id="n_short",
        title="标题",
        raw_content="贝吉塔承认悟空更强",
        invoke_fn=_ok,
    )
    assert seen["body"] == "贝吉塔承认悟空更强"
    assert ev.status == "ok"
    assert ev.direction_level == "medium"


def test_evaluate_invoke_failure_no_default_level():
    brief = _brief()

    def _boom(_vars):
        raise RuntimeError("timeout")

    ev = evaluate_note_llm(
        brief=brief,
        note_id="n2",
        title="标题",
        raw_content="这是足够长的正文内容用于验证异常处理路径。",
        invoke_fn=_boom,
    )
    assert ev.status == "failed"
    assert ev.direction_level is None


def test_evaluate_invoke_ok():
    brief = _brief()

    def _ok(_vars):
        return MaterialGateLLMOut(
            status="ok",
            direction_level="high",
            reason="r",
            evidence="e",
        )

    ev = evaluate_note_llm(
        brief=brief,
        note_id="n3",
        title="标题",
        raw_content="这是足够长的正文内容用于验证正常路径。",
        invoke_fn=_ok,
    )
    assert ev.status == "ok"
    assert ev.direction_level == "high"
    assert ev.reason == "r"
    assert ev.evidence == "e"
