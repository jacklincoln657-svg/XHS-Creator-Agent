"""撤回台账的定向测试（纯 Python，不调用模型）。"""

from app.services.research.insight_withdrawal_ledger import (
    ACTIVE,
    PARTIAL,
    REVISED,
    WITHDRAWN,
    apply_withdrawals,
    build_record_index,
)


def _insights():
    # 同一 record_id 23 被两个洞察引用（真实数据里出现过这种情况）
    return [
        {"insight_id": "a", "source_record_ids": [23, 10]},
        {"insight_id": "b", "source_record_ids": [23, 11]},
        {"insight_id": "c", "source_record_ids": [12]},
    ]


def _cross():
    return [
        {"title": "全撤", "source_insights": [{"insight_id": "a"}, {"insight_id": "b"}]},
        {"title": "部分撤", "source_insights": [{"insight_id": "a"}, {"insight_id": "c"}]},
        {"title": "不受影响", "source_insights": [{"insight_id": "c"}]},
    ]


def test_record_index_keeps_all_owners():
    index = build_record_index(_insights())
    assert index[23] == ["a", "b"]


def test_withdraw_propagates_to_every_referencing_insight():
    out = apply_withdrawals(_insights(), _cross(), [{"record_id": 23, "verdict": "撤回"}], fetched={23: True})
    status = {i["insight_id"]: i["status"] for i in out["insights"]}
    assert status == {"a": WITHDRAWN, "b": WITHDRAWN, "c": ACTIVE}


def test_partial_when_some_sources_remain():
    out = apply_withdrawals(_insights(), _cross(), [{"record_id": 23, "verdict": "撤回"}], fetched={23: True})
    by = {c["title"]: c for c in out["cross_insights"]}
    assert by["全撤"]["status"] == WITHDRAWN
    assert by["部分撤"]["status"] == PARTIAL
    assert [s["insight_id"] for s in by["部分撤"]["source_insights"]] == ["c"]
    assert by["不受影响"]["status"] == ACTIVE


def test_cannot_judge_is_not_withdrawal():
    out = apply_withdrawals(
        _insights(), _cross(), [{"record_id": 23, "verdict": "仍无法判断", "update": "材料不足"}], fetched={23: True}
    )
    assert all(i["status"] == ACTIVE for i in out["insights"])
    assert out["uncertain"] == [{"record_id": 23, "reason": "材料不足"}]
    assert out["summary"]["withdrawn"] == 0


def test_unfetched_never_changes_state():
    out = apply_withdrawals(_insights(), _cross(), [{"record_id": 23, "verdict": "撤回"}], fetched={23: False})
    assert all(i["status"] == ACTIVE for i in out["insights"])
    assert out["ledger"][0]["action"] == "skipped"


def test_revise_marks_revised_and_records_update():
    out = apply_withdrawals(
        _insights(), _cross(), [{"record_id": 12, "verdict": "修正", "update": "改写描述"}], fetched={12: True}
    )
    c = next(i for i in out["insights"] if i["insight_id"] == "c")
    assert c["status"] == REVISED
    assert c["revisions"] == [{"record_id": 12, "update": "改写描述"}]


def test_unknown_record_is_ignored_not_guessed():
    out = apply_withdrawals(_insights(), _cross(), [{"record_id": 999, "verdict": "撤回"}], fetched={999: True})
    assert all(i["status"] == ACTIVE for i in out["insights"])
    assert out["ledger"][0]["action"] == "ignored"
