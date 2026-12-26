"""`build_final_insights()` 的单元测试：纯合成数据，不调用模型。

它已经是 B 层的正式输出（`b_layer.json` 的 `final_insights`），
所以合并、去重、状态继承都必须有测试兜住。
"""
from app.services.research.insight_b_stages import build_final_insights


def _note(note_id, insights):
    return {"note_id": note_id, "insights": insights}


def _ins(title, content="正文", tensions="张力"):
    return {
        "title": title,
        "content": content,
        "tensions": tensions,
        "source_record_ids": [],
        "needs_context": [],
    }


def _cross(title, ids):
    return {"title": title, "source_insight_ids": list(ids)}


def _local(title, ids):
    return {
        "title": title,
        "content": f"{title} 正文",
        "shared_ground": f"{title} 共同点",
        "differences": f"{title} 差异",
        "source_insights": [{"insight_id": i} for i in ids],
    }


def _standalone(sid, note_id, reason):
    return {"insight_id": sid, "note_id": note_id, "reason": reason}


def _stage1():
    return {
        "notes": [
            _note(
                "aaaa1111",
                [_ins("篇内一", "篇内一正文", "篇内一张力"), _ins("篇内二")],
            ),
            _note("bbbb2222", [_ins("篇内三"), _ins("篇内四")]),
        ]
    }


def _stage2(cross_group, local):
    return {
        "groups": [["aaaa1111"], ["bbbb2222"]],
        "local": [{"group": ["x"], "result": r} for r in local],
        "cross_group": cross_group,
    }


def _stage3(insight_status, cross_status=None):
    """`cross_status` 可以是 dict，也可以是 [(标题, 状态)] 列表（保留顺序与重复）。"""
    if isinstance(cross_status, dict):
        cross_status = list(cross_status.items())
    return {
        "ledger": {
            "insights": [
                {"insight_id": k, "status": v} for k, v in insight_status.items()
            ],
            "cross_insights": [
                {"title": t, "status": s} for t, s in (cross_status or [])
            ],
        }
    }


def _by_title(out, level):
    return {e["title"]: e for e in out if e["level"] == level}


# ── 合并：吸收 / 部分 / 未吸收 ────────────────────────────────────────────


def test_fully_absorbed_local_entry_is_dropped():
    s2 = _stage2(
        cross_group=[_cross("跨组A", ["aaaa1111-i1", "bbbb2222-i1"])],
        local=[
            {
                "cross_insights": [_local("全吸收", ["aaaa1111-i1", "bbbb2222-i1"])],
                "standalone_insights": [],
            }
        ],
    )
    out = build_final_insights(_stage1(), s2, _stage3({}))
    assert "全吸收" not in _by_title(out, "cross_local")
    assert "跨组A" in _by_title(out, "cross_group")


def test_partially_absorbed_local_entry_is_kept_with_count():
    s2 = _stage2(
        cross_group=[_cross("跨组A", ["aaaa1111-i1"])],
        local=[
            {
                "cross_insights": [_local("部分吸收", ["aaaa1111-i1", "bbbb2222-i1"])],
                "standalone_insights": [],
            }
        ],
    )
    out = build_final_insights(_stage1(), s2, _stage3({}))
    entry = _by_title(out, "cross_local")["部分吸收"]
    assert entry["status"] == "partial"
    assert entry["merged_source_count"] == 1
    assert len(entry["source_insight_ids"]) == 2


def test_unabsorbed_local_entry_is_kept_active():
    s2 = _stage2(
        cross_group=[],
        local=[
            {
                "cross_insights": [_local("未吸收", ["aaaa1111-i2"])],
                "standalone_insights": [],
            }
        ],
    )
    out = build_final_insights(_stage1(), s2, _stage3({}))
    entry = _by_title(out, "cross_local")["未吸收"]
    assert entry["status"] == "active"
    assert "merged_source_count" not in entry or entry["merged_source_count"] == 0


# ── 独立洞察：正文从 Stage 1 补回 ─────────────────────────────────────────


def test_standalone_gets_body_from_stage1():
    s2 = _stage2(
        cross_group=[],
        local=[
            {
                "cross_insights": [],
                "standalone_insights": [_standalone("aaaa1111-i1", "aaaa1111", "没关联")],
            }
        ],
    )
    out = build_final_insights(_stage1(), s2, _stage3({}))
    entry = [e for e in out if e["level"] == "standalone"][0]
    assert entry["title"] == "篇内一"
    assert entry["content"] == "篇内一正文"
    assert entry["tensions"] == "篇内一张力"
    assert entry["reason"] == "没关联"
    assert entry["source_insight_ids"] == ["aaaa1111-i1"]


def test_standalone_missing_in_stage1_does_not_crash():
    s2 = _stage2(
        cross_group=[],
        local=[
            {
                "cross_insights": [],
                "standalone_insights": [_standalone("zzzz9999-i1", "zzzz9999", "没关联")],
            }
        ],
    )
    out = build_final_insights(_stage1(), s2, _stage3({}))
    entry = [e for e in out if e["level"] == "standalone"][0]
    assert entry["title"] == ""
    assert entry["content"] == ""
    assert entry["reason"] == "没关联"


# ── 状态继承 ─────────────────────────────────────────────────────────────


def test_standalone_inherits_revised_and_withdrawn():
    s2 = _stage2(
        cross_group=[],
        local=[
            {
                "cross_insights": [],
                "standalone_insights": [
                    _standalone("aaaa1111-i1", "aaaa1111", "r1"),
                    _standalone("bbbb2222-i1", "bbbb2222", "r2"),
                ],
            }
        ],
    )
    s3 = _stage3({"aaaa1111-i1": "revised", "bbbb2222-i1": "withdrawn"})
    out = build_final_insights(_stage1(), s2, s3)
    st = {e["insight_id"]: e["status"] for e in out if e["level"] == "standalone"}
    assert st == {"aaaa1111-i1": "revised", "bbbb2222-i1": "withdrawn"}


def test_withdrawn_entries_are_not_deleted():
    s2 = _stage2(
        cross_group=[],
        local=[
            {
                "cross_insights": [],
                "standalone_insights": [_standalone("aaaa1111-i1", "aaaa1111", "r")],
            }
        ],
    )
    out = build_final_insights(_stage1(), s2, _stage3({"aaaa1111-i1": "withdrawn"}))
    assert len(out) == 1
    assert out[0]["status"] == "withdrawn"


def test_partial_withdrawal_keeps_local_entry_as_partial():
    """多来源中只有一条被撤回 ⇒ partial，不能整条撤回。"""
    s2 = _stage2(
        cross_group=[_cross("跨组A", ["aaaa1111-i1"])],
        local=[
            {
                "cross_insights": [_local("多来源", ["aaaa1111-i2", "bbbb2222-i1"])],
                "standalone_insights": [],
            }
        ],
    )
    s3 = _stage3({"aaaa1111-i2": "active", "bbbb2222-i1": "withdrawn"})
    out = build_final_insights(_stage1(), s2, s3)
    entry = _by_title(out, "cross_local")["多来源"]
    assert entry["status"] == "partial"


def test_all_sources_withdrawn_marks_local_entry_withdrawn():
    s2 = _stage2(
        cross_group=[],
        local=[
            {
                "cross_insights": [_local("全撤回", ["aaaa1111-i1", "bbbb2222-i1"])],
                "standalone_insights": [],
            }
        ],
    )
    s3 = _stage3({"aaaa1111-i1": "withdrawn", "bbbb2222-i1": "withdrawn"})
    out = build_final_insights(_stage1(), s2, s3)
    assert _by_title(out, "cross_local")["全撤回"]["status"] == "withdrawn"


def test_revised_source_marks_local_entry_revised():
    s2 = _stage2(
        cross_group=[],
        local=[
            {
                "cross_insights": [_local("已修正", ["aaaa1111-i1"])],
                "standalone_insights": [],
            }
        ],
    )
    out = build_final_insights(_stage1(), s2, _stage3({"aaaa1111-i1": "revised"}))
    assert _by_title(out, "cross_local")["已修正"]["status"] == "revised"


def test_cross_group_status_follows_ledger_order():
    s2 = _stage2(
        cross_group=[_cross("跨组A", ["aaaa1111-i1"]), _cross("跨组B", ["bbbb2222-i1"])],
        local=[],
    )
    s3 = _stage3({}, cross_status={"跨组A": "active", "跨组B": "partial"})
    out = build_final_insights(_stage1(), s2, s3)
    st = {e["title"]: e["status"] for e in out if e["level"] == "cross_group"}
    assert st == {"跨组A": "active", "跨组B": "partial"}


def test_cross_group_status_not_confused_by_duplicate_titles():
    """标题重复时也必须按顺序对齐，不能靠标题匹配。"""
    s2 = _stage2(
        cross_group=[_cross("同名", ["aaaa1111-i1"]), _cross("同名", ["bbbb2222-i1"])],
        local=[],
    )
    s3 = _stage3(
        {},
        cross_status=[("同名", "active"), ("同名", "partial")],
    )
    out = [e for e in build_final_insights(_stage1(), s2, s3) if e["level"] == "cross_group"]
    assert [e["status"] for e in out] == ["active", "partial"]


# ── 完整性：不重复、不遗漏 ────────────────────────────────────────────────


def test_no_duplicates_and_no_omissions():
    ids_absorbed = ["aaaa1111-i1", "bbbb2222-i1"]
    s2 = _stage2(
        cross_group=[_cross("跨组A", ids_absorbed)],
        local=[
            {
                "cross_insights": [
                    _local("全吸收", ids_absorbed),
                    _local("部分", ["aaaa1111-i2", "bbbb2222-i2"]),
                    _local("未吸收", ["bbbb2222-i2"]),
                ],
                "standalone_insights": [
                    _standalone("aaaa1111-i2", "aaaa1111", "r1"),
                    _standalone("bbbb2222-i2", "bbbb2222", "r2"),
                ],
            }
        ],
    )
    out = build_final_insights(_stage1(), s2, _stage3({}))

    titles = [e["title"] for e in out if e["level"] == "cross_local"]
    assert titles.count("全吸收") == 0
    assert titles.count("部分") == 1
    assert titles.count("未吸收") == 1

    # 独立条目一条不少
    stand = [e["insight_id"] for e in out if e["level"] == "standalone"]
    assert sorted(stand) == ["aaaa1111-i2", "bbbb2222-i2"]

    # 每条来源都出现在某处
    referenced = set()
    for e in out:
        referenced.update(e.get("source_insight_ids") or [])
    assert set(ids_absorbed) <= referenced


def test_empty_inputs_return_empty_list():
    out = build_final_insights({"notes": []}, {"local": [], "cross_group": []}, {})
    assert out == []
