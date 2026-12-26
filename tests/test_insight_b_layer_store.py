"""B 层结果落盘的定向测试（不调用真实 LLM）。"""
from __future__ import annotations

import json

import pytest

from app.services.research import insight_b_layer_store as store
from app.services.research.insight_induction import InducedRecord


def _record(i: int, layer: int = 1) -> InducedRecord:
    return InducedRecord(
        observation=f"观察{i}",
        evidence=[("n1", i), ("n2", i + 1)],
        label="L",
        relation="distinct",
        distinction=f"区别{i}",
        merged_from=[i],
        layer=layer,
    )


@pytest.fixture()
def runs_dir(tmp_path, monkeypatch):
    """把 run 目录指向临时目录，不碰真实数据。"""
    from app.services.research import run_store

    monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path)
    return tmp_path


def test_path_is_located_by_run_id(runs_dir):
    path = store.b_layer_path("r1")
    assert path == runs_dir / "r1" / "b_layer.json"


def test_save_and_load_roundtrip_keeps_all_fields(runs_dir):
    records = [_record(0), _record(1, layer=2)]
    summary = {"synthesis_records": 3, "synthesis_seconds": 12.5}

    path = store.save_b_layer("r1", records, summary)

    assert path.is_file()
    payload = store.load_b_layer("r1")
    assert payload["schema_version"] == store.SCHEMA_VERSION
    assert payload["run_id"] == "r1"
    assert payload["record_count"] == 2
    assert payload["summary"]["synthesis_records"] == 3
    # v2 不再写多轮 layers 明细
    assert "layers" not in payload

    row = payload["records"][0]
    # 完整记录：不只是洞察文本
    assert row["observation"] == "观察0"
    assert row["evidence"] == [{"note_id": "n1", "index": 0}, {"note_id": "n2", "index": 1}]
    assert row["label"] == "L"
    assert row["relation"] == "distinct"
    assert row["distinction"] == "区别0"
    assert row["merged_from"] == [0]
    assert row["layer"] == 1
    assert row["support_count"] == 2


def test_load_records_rebuilds_objects(runs_dir):
    store.save_b_layer("r1", [_record(0)], {})

    records = store.load_b_layer_records("r1")

    assert len(records) == 1
    assert isinstance(records[0], InducedRecord)
    assert records[0].evidence == [("n1", 0), ("n2", 1)]
    assert records[0].support_count == 2
    assert records[0].distinction == "区别0"


def test_payload_is_standalone_json(runs_dir):
    """文件可独立读取：不依赖进程内状态。"""
    store.save_b_layer("r1", [_record(0)], {})
    raw = (runs_dir / "r1" / "b_layer.json").read_text(encoding="utf-8")

    parsed = json.loads(raw)
    assert parsed["records"][0]["observation"] == "观察0"


def test_load_missing_file_raises(runs_dir):
    with pytest.raises(FileNotFoundError):
        store.load_b_layer("nope")


def test_empty_records_still_written(runs_dir):
    path = store.save_b_layer("r1", [], {"stop_reason": "empty"})

    assert path.is_file()
    assert store.load_b_layer("r1")["record_count"] == 0
    assert store.load_b_layer_records("r1") == []


def test_save_failure_is_raised_not_swallowed(runs_dir, monkeypatch):
    """写不进去必须抛异常，不能静默成功。"""

    def boom(*_a, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(
        "app.services.research.run_store.atomic_write_json", boom
    )
    with pytest.raises(OSError):
        store.save_b_layer("r1", [_record(0)], {})


def test_run_b_layer_reports_failure_when_save_fails(runs_dir, monkeypatch):
    """落盘失败 ⇒ 摘要 `ok=False` 且带 error，不得显示成功。"""
    from app.services.research import insight_research_service as svc

    class _Corpus:
        notes = [object()]
        total_comments = 3

    monkeypatch.setattr(
        "app.services.research.insight_corpus.load_insight_corpus",
        lambda _rid: _Corpus(),
    )
    monkeypatch.setattr(
        "app.services.research.insight_pipeline.extract_leaf_records",
        lambda *_a, **_kw: ([_record(0)], []),
    )
    monkeypatch.setattr(
        "app.services.research.insight_b_stages.run_b_stages",
        _stub_stages,
    )
    monkeypatch.setattr(
        "app.services.research.insight_b_layer_store.save_b_layer",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("no space")),
    )

    summary = svc._run_b_layer("r1")

    assert summary["ok"] is False
    assert "save failed" in summary["error"]
    assert "result_path" not in summary


def _stub_stages(*_a, **_kw) -> dict:
    """三阶段的最小替身：不调用模型，形状与 run_b_stages 一致。"""
    return {
        "stage1": {"notes": []},
        "stage2": {"groups": [], "local": [], "audit": {"coverage": "1/1"}},
        "stage3": {"resolved": [], "ledger": {"summary": {}, "ledger": [], "insights": [],
                                             "cross_insights": []}},
        "final_insights": [],
        "withdrawals": {},
        "withdrawal_ledger": [],
        "status": {"insights": {}, "cross": []},
        "insight_count": 1,
        "cross_group_count": 0,
        "coverage": "1/1",
    }


def test_run_b_layer_reports_path_when_save_succeeds(runs_dir, monkeypatch):
    from app.services.research import insight_research_service as svc

    class _Corpus:
        notes = [object()]
        total_comments = 3

    monkeypatch.setattr(
        "app.services.research.insight_corpus.load_insight_corpus",
        lambda _rid: _Corpus(),
    )
    monkeypatch.setattr(
        "app.services.research.insight_pipeline.extract_leaf_records",
        lambda *_a, **_kw: ([_record(0)], []),
    )
    monkeypatch.setattr(
        "app.services.research.insight_b_stages.run_b_stages",
        _stub_stages,
    )

    summary = svc._run_b_layer("r1")

    assert summary["ok"] is True
    assert summary["saved_records"] == 1
    assert store.b_layer_path("r1").is_file()
    payload = store.load_b_layer("r1")
    assert payload["schema_version"] == 4
    assert "stage2" in payload
    assert payload["summary"]["cross_group"] == 0


def test_run_b_layer_stops_when_extraction_incomplete(runs_dir, monkeypatch):
    """⭐ 真实故障回归：提取批次全部失败时，不得以 `ok=True` 覆盖旧产物。

    实测（2026-12-21）：中转站 API key 失效，全部批返回 401。提取阶段按设计
    只记账不抛异常，于是 B 层带着空结果继续跑，最终 `ok=True` 写盘，
    把上一份成功的 `b_layer.json` 覆盖成空结果。
    """
    from app.services.research import insight_research_service as svc
    from app.services.research.insight_batch_analysis import BatchRun, NoteCoverage

    class _Corpus:
        notes = [object()]
        total_comments = 3

    def _failed_runs():
        cov = NoteCoverage(note_id="n1", total=3, analyzed=0, failed_batches=1, failed_comments=3)
        return [BatchRun(coverage=cov)]

    monkeypatch.setattr(
        "app.services.research.insight_corpus.load_insight_corpus",
        lambda _rid: _Corpus(),
    )
    monkeypatch.setattr(
        "app.services.research.insight_pipeline.extract_leaf_records",
        lambda *_a, **_kw: ([], _failed_runs()),
    )
    called = []
    monkeypatch.setattr(
        "app.services.research.insight_b_stages.run_b_stages",
        lambda *_a, **_kw: called.append(1) or _stub_stages(),
    )
    monkeypatch.setattr(
        "app.services.research.insight_b_layer_store.save_b_layer",
        lambda *_a, **_kw: called.append("save"),
    )

    summary = svc._run_b_layer("r1")

    assert summary["ok"] is False
    assert "不完整" in summary["error"]
    # 既不再跑三阶段，也不写盘。
    assert called == []
    assert not store.b_layer_path("r1").is_file()
