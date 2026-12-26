"""报告生成链路的**集成**验证（真实存储与真实链路，只 stub 模型调用）。

与 `test_insight_report_layer_wiring.py` 的区别：
- 这里用**真实** `session_store`（临时目录）、真实 `_run_report_layer`、
  真实 `save_report_layer`、真实 `run_insight_research` 守卫；
- 只把**模型调用**（`_stage_llm_factory`）换成预设响应。

验证的是「生成 → 保存 → 归属 → 再触发被拦截」这条闭环，
不是 A/B/C 的分析质量。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from app.services.research import insight_research_service as svc
from app.services.research import run_store, session_store
from app.services.research.insight_report_store import report_layer_path

NOTE_A = "6afc9b8b00000000230119c5"
NOTE_B = "6a75c7f50000000028033b1e"
NOTE_C = "697703d40000000022033a0e"


class _Resp:
    def __init__(self, content: str) -> None:
        self.content = content
        self.response_metadata = {"finish_reason": "stop"}


class _FakeLLM:
    def __init__(self, content: str) -> None:
        self.content = content
        self.calls = 0

    def invoke(self, _prompt: str, **_kw: Any) -> _Resp:
        self.calls += 1
        return _Resp(self.content)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    runs = tmp_path / "runs"
    sessions = tmp_path / "sessions"
    for d in (runs, sessions):
        d.mkdir()
    monkeypatch.setattr(run_store, "RUNS_DIR", runs)
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sessions)
    return {"runs": runs, "sessions": sessions}


def _write_abc(run_id: str) -> None:
    root = run_store.run_dir(run_id)
    root.mkdir(parents=True, exist_ok=True)

    def _w(name: str, payload: Dict[str, Any]) -> None:
        (root / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    _w("request.json", {"research_brief": {"subject": "独居", "task_goal": "了解困扰"}})
    _w(
        "a_layer.json",
        {
            "ok": True,
            "a2": {
                "summary": "整体判断",
                "overview": "概览",
                "limitations": "只看得到议题描述",
                "topics": [
                    {
                        "name": "隔音与居住",
                        "description": "楼下装修吵",
                        "interpretation": "有人忍，有人搬",
                        "relevance": "direct",
                        "evidence_refs": [f"{NOTE_A}#1"],
                        "counter_evidence_refs": [],
                    }
                ],
                "controversy_axes": [],
                "discussion_patterns": [],
                "notable_phenomena": [],
            },
        },
    )
    _w(
        "b_layer.json",
        {
            "summary": {"ok": True},
            "final_insights": [
                {
                    "level": "cross_group",
                    "title": "想求助但被门槛挡住",
                    "content": "想求助但被费用与评价挡住",
                    "shared_ground": "都需要专业帮助",
                    "differences": "有人怕花钱，有人怕被评价",
                    "source_insight_ids": [f"{NOTE_A[:8]}-i1"],
                    "status": "active",
                }
            ],
        },
    )
    _w(
        "c_layer.json",
        {
            "ok": True,
            "opportunities": [
                {
                    "title": "讲方法失效的具体环节",
                    "what": "能列出自救办法但启动不了",
                    "why": "讨论把自救当步骤问答",
                    "angle": "讲卡点在启动",
                    "evidence_refs": [f"{NOTE_C}#3"],
                }
            ],
        },
    )


def _report_json() -> str:
    return json.dumps(
        {
            "summary": "一句话结论：卡点不在方法而在启动。",
            "sections": [
                {
                    "title": "卡在哪里",
                    "themes": [
                        {
                            "title": "讨论与亲历者不在同一层",
                            "body": "第一段。\n\n第二段。",
                            "source_refs": {"a": ["A1"], "b": ["B1"], "c": ["C1"]},
                            "evidence_refs": [],
                        }
                    ],
                }
            ],
            "open_questions": [],
            "limitations": [],
        },
        ensure_ascii=False,
    )


def _make_session(monkeypatch: pytest.MonkeyPatch, run_id: str) -> str:
    created = session_store.create_session(
        user_goal_raw="想了解独居青年的真实困扰", research_path="insight"
    )
    sid = created["research_session_id"]
    session_store.patch_session(
        sid,
        {
            "research_brief": {"status": "ready", "subject": "独居"},
            "run_ids": [run_id],
            "active_run_id": run_id,
            "material_refs": {"run_ids": [run_id], "run_id": run_id, "note_ids": ["n1"]},
        },
    )
    return sid


def _wire_orchestration(monkeypatch: pytest.MonkeyPatch) -> None:
    """只替换外部动作：采集等待、材料同步、A/B/C 分析层。"""
    from app.services.research import research_topics_service as rts

    async def _await_run(rid: str, timeout_sec: float = 0) -> Any:
        return "succeeded", {}

    async def _sync(sid: str, rid: str) -> None:
        return None

    class _Work:
        note_id = "n1"
        comments: List[Any] = []

    monkeypatch.setattr(rts, "_await_run", _await_run)
    monkeypatch.setattr(rts, "_sync_run_materials", _sync)
    monkeypatch.setattr(rts, "resolve_material_note_ids", lambda s: ["n1"])
    monkeypatch.setattr(svc, "_load_insight_materials", lambda rid: ([_Work()], [], []))
    monkeypatch.setattr(svc, "_run_a_layer", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(svc, "_run_b_layer", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(svc, "_run_c_layer", lambda *a, **kw: {"ok": True})


def test_generation_writes_report_and_run_id(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """⭐⭐ 真实链路：生成 → 落盘 → 写归属 → 再触发被拦截。"""
    run_id = "r1"
    _write_abc(run_id)
    sid = _make_session(monkeypatch, run_id)
    _wire_orchestration(monkeypatch)

    llm = _FakeLLM(_report_json())
    monkeypatch.setattr(svc, "_stage_llm_factory", lambda: (lambda temp: llm))

    out = asyncio.run(svc.run_insight_research(sid))

    assert out["status"] == "ok", out
    assert (out.get("agent_trace") or {}).get("report_layer", {}).get("ok") is True
    # 报告真的落盘
    path = report_layer_path(run_id)
    assert path.is_file()
    assert json.loads(path.read_text(encoding="utf-8"))["summary"].startswith("一句话结论")
    # 归属写入且与真实 run 一致
    rec = session_store.load_session(sid)
    assert rec["report_run_id"] == run_id
    # 模型只被调用一次（没有重复生成）
    assert llm.calls == 1

    # ── 再次触发 ⇒ 被拦截：不再采集、不再调模型 ──────────────────────
    out2 = asyncio.run(svc.run_insight_research(sid))

    assert out2["status"] == "already_reported"
    assert out2["report_run_id"] == run_id
    assert llm.calls == 1, "已有报告后仍调用了模型"


def test_no_report_means_not_reported(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有报告文件 ⇒ 不得误判为「已完成研究」。"""
    from app.services.research import insight_report_read

    sid = _make_session(monkeypatch, "r1")
    rec = session_store.load_session(sid)
    # 旧字段有内容也不算数
    rec["exploration_report"] = {"findings": [{"finding_id": "f1"}]}
    assert insight_report_read.existing_report_run_id(rec) == ""


def test_read_endpoint_uses_fixed_ownership(
    env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """读取端只认 `report_run_id`，且校验 run 归属。"""
    from app.services.research import insight_report_read

    sid = _make_session(monkeypatch, "r1")
    root = run_store.run_dir("r1")
    root.mkdir(parents=True, exist_ok=True)
    (root / "report_layer.json").write_text(
        json.dumps({"run_id": "r1", "summary": "s", "sections": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    session_store.patch_session(sid, {"report_run_id": "r1"})
    rec = session_store.load_session(sid)

    view = insight_report_read.build_report_view_for_session(rec)
    assert view["available"] is True
    assert view["run_id"] == "r1"
    assert view["session_id"] == sid

    foreign = insight_report_read.build_report_view_for_session(rec, "other_run")
    assert foreign["available"] is False
    assert "不属于本会话" in foreign["reason"]
