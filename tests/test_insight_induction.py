"""分层归纳的程序校验：映射闭合、证据不凭空增加、少数观点存活。不调模型。"""
from __future__ import annotations

import pytest

from app.services.research.insight_induction import (
    InducedRecord,
    InductionMappingError,
    absorbed_minority_protection,
    check_evidence_grounded,
    check_mapping_closure,
    conflicts_preserved,
    evidence_key,
    layer_metrics,
    minority_markers,
    minority_still_distinct,
    minority_survival,
)


def _rec(merged_from, evidence, **kw):
    return InducedRecord(
        observation=kw.pop("observation", "obs"),
        evidence=list(evidence),
        merged_from=list(merged_from),
        **kw,
    )


def test_evidence_key_normalizes():
    assert evidence_key("n", "3") == ("n", 3)
    assert evidence_key("n", -1) is None
    assert evidence_key("n", "x") is None


def test_closure_ok_when_each_input_once():
    outs = [_rec([0, 1], [("n", 0)]), _rec([2], [("n", 2)])]
    check_mapping_closure(outs, 3)


def test_closure_detects_lost_input():
    outs = [_rec([0], [("n", 0)])]
    with pytest.raises(InductionMappingError, match="lost"):
        check_mapping_closure(outs, 3)


def test_closure_detects_double_claim():
    outs = [_rec([0, 1], [("n", 0)]), _rec([1], [("n", 1)])]
    with pytest.raises(InductionMappingError, match="twice"):
        check_mapping_closure(outs, 2)


def test_closure_detects_out_of_range():
    outs = [_rec([5], [("n", 0)])]
    with pytest.raises(InductionMappingError, match="out of range"):
        check_mapping_closure(outs, 2)


def test_evidence_grounded_ok():
    inputs = [[("n", 0), ("n", 1)], [("n", 2)]]
    outs = [_rec([0, 1], [("n", 0), ("n", 2)])]
    check_evidence_grounded(outs, inputs)


def test_evidence_hallucination_detected():
    """⚠️ 记录没丢，但证据凭空多出来，也必须报错。"""
    inputs = [[("n", 0)], [("n", 2)]]
    outs = [_rec([0, 1], [("n", 0), ("n", 99)])]
    with pytest.raises(InductionMappingError, match="not present"):
        check_evidence_grounded(outs, inputs)


def test_empty_evidence_rejected():
    with pytest.raises(InductionMappingError, match="no evidence"):
        check_evidence_grounded([_rec([0], [])], [[("n", 0)]])


def test_minority_markers_deterministic_singletons():
    leaf = [[("b", 1)], [("a", 2)], [("a", 2)]]
    m1 = minority_markers(leaf)
    m2 = minority_markers(leaf)
    assert m1 == m2
    assert m1 == [("b", 1)]


def test_minority_survival_detects_loss():
    markers = [("n", 1), ("n", 2)]
    outs = [_rec([0], [("n", 1)])]
    s = minority_survival(outs, markers)
    assert s["alive"] == 1
    assert s["lost"] == 1
    assert s["lost_markers"] == [{"note_id": "n", "index": 2}]


def test_minority_absorbed_into_large_record():
    markers = [("n", 1)]
    outs = [_rec([0], [("n", 1), ("n", 2), ("n", 3)], relation="merged")]
    d = minority_still_distinct(outs, markers)
    assert d["distinct"] == 0
    assert d["absorbed"] == 1
    assert d["absorbed_detail"][0]["absorbed_into_support"] == 3


def test_minority_still_distinct_when_isolated():
    markers = [("n", 1)]
    outs = [_rec([0], [("n", 1)])]
    d = minority_still_distinct(outs, markers)
    assert d["distinct"] == 1
    assert d["absorbed"] == 0


def test_conflict_preserved_not_merged():
    outs = [
        _rec([0], [("n", 0)], relation="conflict"),
        _rec([1], [("n", 1)], relation="merged"),
    ]
    m = layer_metrics(outs, 2, [])
    assert m["conflicts"] == 1
    assert m["outputs"] == 2


def test_layer_metrics_counts_single_evidence():
    outs = [_rec([0], [("n", 0)]), _rec([1], [("n", 1), ("n", 2)])]
    m = layer_metrics(outs, 2, [])
    assert m["single_evidence"] == 1
    assert m["evidence_total"] == 3


def test_absorbed_minority_with_lost_text_is_flagged():
    src = [_rec([], [("n", 1)], observation="空窗期五年不敢打招呼")]
    outs = [_rec([0], [("n", 1), ("n", 2), ("n", 3)], observation="完全不同的总结")]
    problems = absorbed_minority_protection(outs, src, [("n", 1)])
    assert problems and problems[0]["issue"] == "absorbed observation text not preserved"


def test_absorbed_minority_with_preserved_text_ok():
    src = [_rec([], [("n", 1)], observation="空窗期五年不敢打招呼")]
    outs = [_rec([0], [("n", 1), ("n", 2), ("n", 3)], observation="空窗期五年不敢打招呼，也有人无所谓")]
    assert absorbed_minority_protection(outs, src, [("n", 1)]) == []


def test_conflict_dropped_is_flagged():
    src = [_rec([], [("n", 0)], relation="conflict")]
    outs = [_rec([0], [("n", 0)], relation="merged")]
    assert conflicts_preserved(outs, src)


def test_conflict_carried_is_ok():
    src = [_rec([], [("n", 0)], relation="conflict")]
    outs = [_rec([0], [("n", 0)], relation="conflict")]
    assert conflicts_preserved(outs, src) == []
