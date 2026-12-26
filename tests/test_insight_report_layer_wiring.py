"""报告生成链路与 `report_run_id` 归属写入的定向测试。

只测**接线**，不测 A/B/C 的分析质量、不调真实模型：

- `_run_report_layer`：成功后 `report_layer.json` 真的落盘，摘要 `ok=True`；
  落盘失败 ⇒ `ok=False` 且带 error（不得伪装成功）。
- `run_insight_research`：**报告落盘成功之后**才写 `report_run_id`；
  报告失败 ⇒ **不写**归属（不能留下看似有效的归属）。
- 已有报告 ⇒ 直接返回现有入口，不再采集、不再调 LLM。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from app.services.research import insight_research_service as svc
from app.services.research import run_store


@pytest.fixture()
def runs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setattr(run_store, "RUNS_DIR", root)
    return root


class _Report:
    def model_dump(self, mode: str = "json") -> Dict[str, Any]:
        return {"findings": [{"finding_id": "f1", "title": "隔音"}]}


def _wire_research(
    monkeypatch: pytest.MonkeyPatch,
    patches: List[Dict[str, Any]],
    *,
    report_layer_ok: bool,
) -> None:
    """把 `run_insight_research` 的外部依赖换成可控实现（只替换外部动作）。"""
    from app.services.research import session_store
    from app.services.research import research_topics_service as rts

    session: Dict[str, Any] = {
        "research_session_id": "s1",
        "research_path": "insight",
        "research_brief": {"status": "ready"},
        "run_ids": ["r1"],
        "active_run_id": "r1",
        "material_refs": {"run_ids": ["r1"], "run_id": "r1", "note_ids": ["n1"]},
        "messages": [],
    }
    monkeypatch.setattr(session_store, "load_session", lambda sid: dict(session))

    def _patch(sid: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        patches.append(dict(patch))
        session.update(patch)
        return dict(session)

    monkeypatch.setattr(session_store, "patch_session", _patch)

    monkeypatch.setattr(rts, "_brief_of", lambda s: s.get("research_brief") or {})
    monkeypatch.setattr(rts, "brief_status_of", lambda b: "ready")
    monkeypatch.setattr(rts, "resolve_material_note_ids", lambda s: ["n1"])
    class _Work:
        note_id = "n1"
        comments: List[Any] = []

    monkeypatch.setattr(
        svc, "_load_insight_materials", lambda rid: ([_Work()], [], [])
    )
    monkeypatch.setattr(svc, "_run_a_layer", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(svc, "_run_b_layer", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(svc, "_run_c_layer", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(
        svc,
        "_run_report_layer",
        lambda *a, **kw: (
            {"ok": True, "run_id": "r1", "sections": 3}
            if report_layer_ok
            else {"ok": False, "run_id": "r1", "error": "boom"}
        ),
    )

    async def _await_run(rid: str, timeout_sec: float = 0) -> Any:
        return "succeeded", {}

    async def _sync(sid: str, rid: str) -> None:
        return None

    monkeypatch.setattr(rts, "_await_run", _await_run)
    monkeypatch.setattr(rts, "_sync_run_materials", _sync)


def test_report_run_id_written_only_after_report_saved(
    monkeypatch: pytest.MonkeyPatch, runs_dir: Path
) -> None:
    patches: List[Dict[str, Any]] = []
    _wire_research(monkeypatch, patches, report_layer_ok=True)

    out = asyncio.run(svc.run_insight_research("s1"))

    assert out["status"] == "ok"
    assert patches, "没有任何落盘"
    final = patches[-1]
    assert final["report_run_id"] == "r1"
    # 旧报告已退出：归属是唯一写入的报告状态
    assert "exploration_report" not in final


def test_report_run_id_not_written_when_report_fails(
    monkeypatch: pytest.MonkeyPatch, runs_dir: Path
) -> None:
    """报告没落盘 ⇒ 绝不写一个看似有效的归属。"""
    patches: List[Dict[str, Any]] = []
    _wire_research(monkeypatch, patches, report_layer_ok=False)

    out = asyncio.run(svc.run_insight_research("s1"))

    assert out["status"] == "ok"
    for patch in patches:
        assert "report_run_id" not in patch


def test_existing_report_locks_research(
    monkeypatch: pytest.MonkeyPatch, runs_dir: Path
) -> None:
    """已有新报告 ⇒ 不采集、不调 LLM，只返回现有入口。"""
    from app.services.research import session_store

    (runs_dir / "r1").mkdir()
    (runs_dir / "r1" / "report_layer.json").write_text(
        json.dumps({"run_id": "r1", "sections": []}), encoding="utf-8"
    )
    patches: List[Dict[str, Any]] = []
    _wire_research(monkeypatch, patches, report_layer_ok=True)

    session = {
        "research_session_id": "s1",
        "research_path": "insight",
        "run_ids": ["r1"],
        "material_refs": {"run_ids": ["r1"]},
        "report_run_id": "r1",
    }
    monkeypatch.setattr(session_store, "load_session", lambda sid: dict(session))

    def _no_llm(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("已有报告时不得再调用 LLM / 分析层")

    monkeypatch.setattr(svc, "_run_a_layer", _no_llm)
    monkeypatch.setattr(svc, "_run_b_layer", _no_llm)
    monkeypatch.setattr(svc, "_run_c_layer", _no_llm)
    monkeypatch.setattr(svc, "_run_report_layer", _no_llm)

    out = asyncio.run(svc.run_insight_research("s1"))

    assert out["status"] == "already_reported"
    assert out["report_run_id"] == "r1"
    assert "请新建会话" in out["message"]
    assert patches == []  # 归属已固定 ⇒ 不重复写


def test_run_report_layer_persists_file(
    monkeypatch: pytest.MonkeyPatch, runs_dir: Path
) -> None:
    """整理层成功 ⇒ `report_layer.json` 真实存在，摘要带路径。"""
    from app.services.research import insight_report_store

    monkeypatch.setattr(svc, "_request_of", lambda rid: {"research_brief": {}})
    monkeypatch.setattr(
        "app.services.research.insight_a_layer_store.load_a_layer", lambda rid: {"a2": {}}
    )
    monkeypatch.setattr(
        "app.services.research.insight_b_layer_store.load_b_layer",
        lambda rid: {"final_insights": []},
    )
    monkeypatch.setattr(
        "app.services.research.insight_c_layer_store.load_c_layer",
        lambda rid: {"opportunities": []},
    )
    monkeypatch.setattr(
        "app.services.research.insight_pipeline._load_prompt", lambda name: "T"
    )
    monkeypatch.setattr(
        "app.services.research.insight_report_stages.run_report",
        lambda *a, **kw: {"summary": "s", "sections": [{"title": "一", "themes": []}],
                         "warnings": [], "finish_reason": "stop"},
    )

    summary = svc._run_report_layer("r1")

    assert summary["ok"] is True
    assert summary["sections"] == 1
    assert insight_report_store.report_layer_path("r1").is_file()
    assert summary["result_path"] == str(insight_report_store.report_layer_path("r1"))


def test_run_report_layer_reports_save_failure(
    monkeypatch: pytest.MonkeyPatch, runs_dir: Path
) -> None:
    """落盘失败 ⇒ `ok=False` 且带 error（不能显示成功）。"""
    monkeypatch.setattr(svc, "_request_of", lambda rid: {"research_brief": {}})
    monkeypatch.setattr(
        "app.services.research.insight_a_layer_store.load_a_layer", lambda rid: {"a2": {}}
    )
    monkeypatch.setattr(
        "app.services.research.insight_b_layer_store.load_b_layer",
        lambda rid: {"final_insights": []},
    )
    monkeypatch.setattr(
        "app.services.research.insight_c_layer_store.load_c_layer",
        lambda rid: {"opportunities": []},
    )
    monkeypatch.setattr(
        "app.services.research.insight_pipeline._load_prompt", lambda name: "T"
    )
    monkeypatch.setattr(
        "app.services.research.insight_report_stages.run_report",
        lambda *a, **kw: {"summary": "s", "sections": [], "warnings": []},
    )
    monkeypatch.setattr(
        "app.services.research.insight_report_store.save_report_layer",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("no space")),
    )

    summary = svc._run_report_layer("r1")

    assert summary["ok"] is False
    assert "save failed" in summary["error"]


def test_run_report_layer_missing_input_is_not_fatal(
    monkeypatch: pytest.MonkeyPatch, runs_dir: Path
) -> None:
    """缺输入 ⇒ 返回 ok=False，不抛异常打断整体。"""

    def _missing(rid: str) -> Dict[str, Any]:
        raise FileNotFoundError("no a_layer")

    monkeypatch.setattr(
        "app.services.research.insight_a_layer_store.load_a_layer", _missing
    )

    summary = svc._run_report_layer("r1")

    assert summary["ok"] is False
    assert "missing input" in summary["error"]
