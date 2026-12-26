"""B 层洞察记录：索引校验、support_count 由程序计算、不做合并。不调模型。"""
from __future__ import annotations

import pytest

from app.services.research.insight_discovery import (
    InsightRecord,
    build_insight_record,
    build_insight_records,
    index_multiplicity,
    supported_index_count,
    validate_record_indices,
)


def _rec(**kw):
    base = dict(
        note_id="n1",
        batch=0,
        observation="有人说结局理解不同",
        source_indices=[0, 1],
        total_comments=10,
    )
    base.update(kw)
    return build_insight_record(**base)


def test_support_count_computed_not_trusted_from_model():
    """⚠️ 模型自报的数量字段一律忽略，只按合法索引计算。"""
    rec = build_insight_record(
        note_id="n1",
        batch=0,
        observation="很多人认为烂尾",
        source_indices=[0, 1],
        total_comments=10,
    )
    assert rec.support_count == 2
    # 即便原始 dict 带 count=99，也不会进入记录
    rows = build_insight_records(
        [{"observation": "x", "source_indices": [3], "count": 99, "support_count": 99}],
        note_id="n1",
        batch=0,
        total_comments=10,
    )
    assert rows[0].support_count == 1


def test_out_of_range_indices_rejected():
    rec = _rec(source_indices=[0, 5, 10, 99, -1])
    assert rec.source_indices == [0, 5]
    assert rec.support_count == 2
    assert rec.rejected_indices == [10, 99, -1]


def test_duplicate_indices_deduped():
    rec = _rec(source_indices=[2, 2, 3, 3, 3])
    assert rec.source_indices == [2, 3]
    assert rec.support_count == 2


def test_non_integer_indices_dropped():
    rec = _rec(source_indices=["1", "x", None, 4])
    assert rec.source_indices == [1, 4]


def test_empty_observation_returns_none():
    assert _rec(observation="   ") is None


def test_supported_requires_two_distinct_comments():
    assert _rec(source_indices=[1]).supported is False
    assert _rec(source_indices=[1, 2]).supported is True


def test_same_comment_can_support_multiple_insights():
    """⚠️ 一条评论支持多个观点是正常的，不是错误。"""
    a = _rec(observation="观点A", source_indices=[3, 4])
    b = _rec(observation="观点B", source_indices=[4, 5])
    mult = index_multiplicity([a, b])
    assert mult[4] == 2
    assert mult[3] == 1


def test_no_index_based_merge_helper_exists():
    """⚠️ 不提供「索引重叠即合并」的能力：索引不是同一性判据。"""
    import app.services.research.insight_discovery as mod

    names = [n for n in dir(mod) if not n.startswith("_")]
    assert not any("merge" in n.lower() for n in names)


def test_supported_index_count_is_distinct():
    a = _rec(source_indices=[1, 2])
    b = _rec(source_indices=[2, 3])
    assert supported_index_count([a, b]) == 3


def test_validate_record_indices_ok():
    recs = [_rec(source_indices=[0, 9])]
    validate_record_indices(recs, 10)


def test_validate_record_indices_catches_out_of_range():
    bad = InsightRecord(
        note_id="n1", batch=0, observation="x", source_indices=[12], support_count=1
    )
    with pytest.raises(AssertionError):
        validate_record_indices([bad], 10)


def test_validate_record_indices_catches_count_mismatch():
    bad = InsightRecord(
        note_id="n1", batch=0, observation="x", source_indices=[1, 2], support_count=5
    )
    with pytest.raises(AssertionError):
        validate_record_indices([bad], 10)


def test_label_is_free_text_no_enum():
    assert _rec(label="结局理解分歧").label == "结局理解分歧"
    assert _rec(label="随便什么样的标签").label == "随便什么样的标签"


def test_batch_and_note_id_recorded():
    rec = _rec(batch=3, note_id="abc")
    d = rec.to_dict()
    assert d["batch"] == 3
    assert d["note_id"] == "abc"


def test_build_records_skips_non_dict_and_empty():
    rows = build_insight_records(
        ["not a dict", {"observation": ""}, {"observation": "有效", "source_indices": [0]}],
        note_id="n1",
        batch=1,
        total_comments=5,
    )
    assert len(rows) == 1
    assert rows[0].observation == "有效"
