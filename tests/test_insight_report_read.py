"""`insight_report_read` 的定向测试（只测读取端的行为边界）。

不覆盖：真实 run 数据、LLM、采集。只测：
- 报告缺失 ⇒ 明确不可用（**不 fallback**）
- 正文只按空行分段
- 来源分组：外层 a/b/c、组内按前缀 A/X/P/N/B/C
- 证据为空 ⇒ 不出现证据入口；证据存在但语料缺失 ⇒ 如实标记不可下钻
- 证据坐标能在本次语料里定位时 ⇒ 返回原文与笔记标题
- `layer_states` 只含 a/b/c，且非 ok 状态如实显示
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

from app.services.research import insight_report_read as read
from app.services.research import run_store


def _write(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


@pytest.fixture()
def runs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "research_runs"
    root.mkdir()
    monkeypatch.setattr(run_store, "RUNS_DIR", root)
    return root


def _report(**over: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "schema_version": 1,
        "run_id": "run1",
        "saved_at": "2026-01-01T00:00:00+00:00",
        "ok": True,
        "summary": "一句话结论。",
        "sections": [
            {
                "title": "章节甲",
                "themes": [
                    {
                        "title": "主题甲",
                        "body": "第一段。\n\n第二段。",
                        "source_refs": {"a": ["A1", "X2"], "b": ["B3"], "c": []},
                        "evidence_refs": ["note1#2"],
                    },
                    {
                        "title": "主题乙",
                        "body": "只有一段。",
                        "source_refs": {"a": [], "b": ["B4"], "c": ["C1"]},
                        "evidence_refs": [],
                    },
                ],
            }
        ],
        "open_questions": ["待解一"],
        "limitations": ["局限一"],
        "warnings": ["提示一"],
        "layer_states": {"a": "ok", "b": "empty", "c": "failed"},
    }
    base.update(over)
    return base


# ── 不 fallback ──────────────────────────────────────────────────────


def test_missing_report_is_unavailable_not_fallback(runs_dir: Path) -> None:
    """选定 run 没有报告 ⇒ 明确不可用，即使更早的 run 有也不许拿。"""
    _write(runs_dir / "old_run" / "report_layer.json", _report())
    session = {"material_refs": {"run_ids": ["old_run", "new_run"]}}

    view = read.build_report_view_for_session(session)

    assert view["available"] is False
    assert view["run_id"] == "new_run"  # 选定的是最新 run
    assert "reason" in view


def test_no_run_id_is_unavailable() -> None:
    view = read.build_report_view_for_session({})
    assert view["available"] is False


def test_latest_run_id_prefers_active() -> None:
    session = {
        "material_refs": {"run_id": "r1", "run_ids": ["r2"]},
        "run_ids": ["r3"],
        "active_run_id": "r2",
    }
    assert read.latest_run_id(session) == "r2"


def test_latest_run_id_prefers_report_run_id() -> None:
    """报告已生成 ⇒ 归属固定，active_run_id 不再影响读取。"""
    session = {"run_ids": ["r1", "r2"], "active_run_id": "r2", "report_run_id": "r1"}
    assert read.latest_run_id(session) == "r1"


def test_resolve_run_id_rejects_foreign_run() -> None:
    session = {"material_refs": {"run_ids": ["r1"]}, "run_ids": ["r1"]}
    assert read.resolve_run_id(session, "r1") == "r1"
    with pytest.raises(ValueError):
        read.resolve_run_id(session, "other_run")


def test_resolve_run_id_accepts_report_run() -> None:
    session = {"run_ids": ["r1"], "report_run_id": "r9"}
    assert read.resolve_run_id(session, "r9") == "r9"


def test_existing_report_run_id_prefers_recorded(runs_dir: Path) -> None:
    _write(runs_dir / "r1" / "report_layer.json", _report())
    _write(runs_dir / "r2" / "report_layer.json", _report())
    assert read.existing_report_run_id({"run_ids": ["r1", "r2"], "report_run_id": "r1"}) == "r1"


def test_existing_report_run_id_ignores_legacy_field(runs_dir: Path) -> None:
    """旧字段 `exploration_report` 存在但新报告没有 ⇒ 仍视为「没有报告」。"""
    session = {"run_ids": ["r1"], "exploration_report": {"findings": []}}
    assert read.existing_report_run_id(session) == ""


def test_existing_report_run_id_backfills_missing(runs_dir: Path) -> None:
    """历史会话没有 `report_run_id` ⇒ 由真实文件补出归属。"""
    _write(runs_dir / "r1" / "report_layer.json", _report())
    assert read.existing_report_run_id({"run_ids": ["r1"]}) == "r1"


def test_latest_run_id_dedupes_and_takes_last() -> None:
    session = {"material_refs": {"run_ids": ["r1", "r2"]}, "run_ids": ["r2", "r3"]}
    assert read.latest_run_id(session) == "r3"


# ── 正文分段 ────────────────────────────────────────────────────────


def test_paragraphs_split_only_on_blank_line() -> None:
    """按空行分段；不按句号/字数切。"""
    assert read._paragraphs("一句。两句。三句。") == ["一句。两句。三句。"]
    assert read._paragraphs("甲。\n\n乙。") == ["甲。", "乙。"]
    assert read._paragraphs("甲。\n乙。") == ["甲。\n乙。"]  # 单换行不分段
    assert read._paragraphs("   ") == []


# ── 来源分组 ────────────────────────────────────────────────────────


def test_source_groups_use_prefix_not_group_key() -> None:
    """A 组里必须保留 X/P/N 各自的类别，不能统一写成「整体讨论」。"""
    index = {
        "A1": {"label": "议题一"},
        "X2": {"label": "争议轴二"},
        "B3": {"label": "洞察三"},
    }
    groups = read._source_groups({"a": ["A1", "X2"], "b": ["B3"], "c": []}, index)

    assert [g["key"] for g in groups] == ["a", "b"]  # 空组不返回
    a_items = groups[0]["items"]
    assert [(i["ref"], i["kind_label"]) for i in a_items] == [
        ("A1", "整体讨论"),
        ("X2", "争议轴"),
    ]
    assert groups[1]["items"][0]["label"] == "洞察三"


def test_unknown_ref_has_empty_label_not_guessed() -> None:
    """索引里没有的编号 ⇒ 标签留空，不猜。"""
    groups = read._source_groups({"a": ["A9"], "b": [], "c": []}, {})
    assert groups[0]["items"][0]["label"] == ""


# ── 完整视图 ────────────────────────────────────────────────────────


def test_build_report_view_fields(runs_dir: Path) -> None:
    _write(runs_dir / "run1" / "report_layer.json", _report())
    _write(
        runs_dir / "run1" / "request.json",
        {"research_brief": {"subject": "主题", "task_goal": "目标", "search_keywords": ["k1"]}},
    )
    _write(
        runs_dir / "run1" / "status.json",
        {"status": "partial", "count": 154, "progress": {"recalled": 159}},
    )
    _write(
        runs_dir / "run1" / "a_layer.json",
        {"coverage": {"notes": 11, "comments": 992, "dropped_notes": 1, "dropped_comments": 8}},
    )

    view = read.build_report_view("run1")

    assert view["available"] is True
    assert view["run_id"] == "run1"
    # 主数字是实际进入分析的语料，不是召回/采集
    assert view["overview"]["corpus"] == {"notes": 11, "comments": 992}
    assert view["overview"]["collection"]["recalled"] == 159
    assert view["overview"]["collection"]["accepted_notes"] == 154
    # run 级状态与 layer_states 是两件事
    assert view["overview"]["run_status"] == "partial"
    assert view["overview"]["run_status_label"] == "部分完成"

    themes = view["sections"][0]["themes"]
    assert themes[0]["paragraphs"] == ["第一段。", "第二段。"]
    assert themes[0]["evidence_count"] == 1
    # 语料缺失 ⇒ 无法定位原文，如实标记为不可下钻（不显示假入口）
    assert themes[0]["evidence_available"] is False
    assert themes[0]["evidence_items"][0]["available"] is False
    assert themes[1]["evidence_count"] == 0  # 为 0 ⇒ 前端不出入口


def test_evidence_resolves_to_original_comment(runs_dir: Path) -> None:
    """坐标能在本次语料里定位 ⇒ 返回笔记标题与评论原文。"""
    _write(runs_dir / "run1" / "report_layer.json", _report())
    _write(
        runs_dir / "run1" / "insight_comments.json",
        {
            "run_id": "run1",
            "notes": [
                {
                    "note_id": "note1",
                    "url": "https://example/note1",
                    "title": "笔记甲",
                    "entry": "keep",
                    "comments": ["评论零", "评论一", "评论二"],
                }
            ],
        },
    )
    themes = read.build_report_view("run1")["sections"][0]["themes"]

    assert themes[0]["evidence_available"] is True
    assert themes[0]["evidence_reason"] == ""
    item = themes[0]["evidence_items"][0]
    assert item["locator"] == "note1#2"
    assert item["note_title"] == "笔记甲"
    assert item["text"] == "评论二"


def test_evidence_out_of_range_is_marked_not_guessed(runs_dir: Path) -> None:
    """序号越界 ⇒ 标记不可用，不返回相近的评论。"""
    _write(runs_dir / "run1" / "report_layer.json", _report())
    _write(
        runs_dir / "run1" / "insight_comments.json",
        {
            "run_id": "run1",
            "notes": [
                {"note_id": "note1", "title": "笔记甲", "entry": "keep", "comments": ["评论零"]}
            ],
        },
    )
    themes = read.build_report_view("run1")["sections"][0]["themes"]

    assert themes[0]["evidence_available"] is False
    assert themes[0]["evidence_items"][0]["text"] == ""


def test_layer_states_only_abc_and_truthful(runs_dir: Path) -> None:
    _write(runs_dir / "run1" / "report_layer.json", _report())
    rows = read.build_report_view("run1")["boundary"]["layer_states"]

    assert [r["key"] for r in rows] == ["a", "b", "c"]  # 整理层不另造状态
    by_key = {r["key"]: r for r in rows}
    assert by_key["a"]["state_label"] == "已完成"
    assert by_key["b"]["state_label"] == "已运行，本次没有形成内容"
    assert by_key["c"]["state_label"] == "运行失败，本次没有可用成果"


def test_missing_layer_files_do_not_break_report(runs_dir: Path) -> None:
    """a/b/c 缺失 ⇒ 来源标签为空，但报告本身照常返回。"""
    _write(runs_dir / "run1" / "report_layer.json", _report())
    view = read.build_report_view("run1")

    assert view["available"] is True
    assert view["sections"][0]["themes"][0]["source_groups"][0]["items"][0]["label"] == ""


def test_corrupt_report_raises_value_error(runs_dir: Path) -> None:
    path = runs_dir / "run1" / "report_layer.json"
    path.parent.mkdir(parents=True)
    path.write_text("[1, 2, 3]", encoding="utf-8")

    with pytest.raises(ValueError):
        read.build_report_view("run1")
    assert read.build_report_view_for_session(
        {"material_refs": {"run_id": "run1"}}
    )["available"] is False
