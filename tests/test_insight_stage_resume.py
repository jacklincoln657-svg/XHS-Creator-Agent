"""编排层的阶段复用与重跑语义（不调用真实 LLM）。

只替换**执行函数**（`_run_a_layer` 等）来记录它们是否被调用，
其余逻辑（检查点判断、下游失效、守卫）全部走真实代码。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.services.research import insight_checkpoint as ckpt
from app.services.research import insight_research_service as svc
from app.services.research import run_store


@pytest.fixture()
def run_env(tmp_path, monkeypatch):
    """真实 run 目录结构 + 会话/材料的最小替身。"""
    monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path)
    run_id = "run1"
    d = tmp_path / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "insight_comments.json").write_text(
        json.dumps({"notes": [{"note_id": "n1", "comments": ["c1", "c2"]}]}),
        encoding="utf-8",
    )
    (d / "request.json").write_text(
        json.dumps({"research_brief": {"topic": "t"}}), encoding="utf-8"
    )
    run_store.create_run_record(run_id=run_id, request_payload={})
    return run_id


def _patch_common(monkeypatch, run_id, calls):
    """替换容易失败的执行函数，记录调用；其它照旧。

    ⚠️ 替身必须像真实层一样**落盘产物**（`a_layer.json` 等）：
    检查点复用的判据是「产物存在 + 指纹匹配」，不落盘的替身会让
    复用判断永远失败，测出来的就不是真实语义。
    """
    from app.services.research.run_store import run_dir

    def _write(stage):
        (run_dir(run_id) / ckpt.ARTIFACTS[stage]).write_text("{}", encoding="utf-8")

    def fake_b(rid, checkpoint=None, concurrency=1):
        calls.append("b")
        _write("b_layer")
        return {"ok": True, "run_id": rid}

    def fake_a(rid, checkpoint=None, concurrency=1):
        calls.append("a")
        _write("a_layer")
        return {"ok": True, "run_id": rid}

    def fake_c(rid, checkpoint=None):
        calls.append("c")
        _write("c_layer")
        return {"ok": True, "run_id": rid}

    def fake_report(rid, checkpoint=None):
        calls.append("report")
        _write("report_layer")
        return {"ok": True, "run_id": rid}

    monkeypatch.setattr(svc, "_run_a_layer", fake_a)
    monkeypatch.setattr(svc, "_run_b_layer", fake_b)
    monkeypatch.setattr(svc, "_run_c_layer", fake_c)
    monkeypatch.setattr(svc, "_run_report_layer", fake_report)


def _patch_plumbing(monkeypatch, run_id):
    """把采集/材料/会话这些无关部分短路到固定值。"""
    from app.services.research import research_topics_service as rts

    async def fake_await_run(rid, timeout_sec=180.0):
        return "succeeded", {"run_id": rid, "status": "succeeded"}

    async def fake_sync(session_id, rid, **kw):
        return None

    monkeypatch.setattr(rts, "_await_run", fake_await_run)
    monkeypatch.setattr(rts, "_sync_run_materials", fake_sync)
    monkeypatch.setattr(rts, "_brief_of", lambda s: {"topic": "t", "status": "ready"})
    monkeypatch.setattr(rts, "brief_status_of", lambda b: "ready")
    monkeypatch.setattr(rts, "resolve_material_note_ids", lambda s: ["n1"])

    class _W:
        note_id = "n1"
        comments = ["c1", "c2"]

    monkeypatch.setattr(svc, "_load_insight_materials", lambda rid: ([_W()], [], []))

    from app.services.research import session_store

    monkeypatch.setattr(session_store, "load_session", lambda sid: {
        "research_session_id": sid,
        "research_path": "insight",
        "active_run_id": run_id,
    })
    monkeypatch.setattr(session_store, "patch_session",
                        lambda sid, patch: {"research_session_id": sid, **patch})


def _run(run_id, from_stage=None):
    return asyncio.run(svc.run_insight_research("s1", from_stage=from_stage))


def test_b_failure_then_retry_b_does_not_rerun_a(run_env, monkeypatch):
    """⚠️ 核心验收：A 完成、B 失败 ⇒ 重跑 B 时 **不再调用 A**。"""
    run_id = run_env
    _patch_plumbing(monkeypatch, run_id)
    calls = []
    _patch_common(monkeypatch, run_id, calls)

    # 第一轮：B 失败
    def failing_b(rid, checkpoint=None, concurrency=1):
        calls.append("b")
        return {"ok": False, "error": "boom"}
    monkeypatch.setattr(svc, "_run_b_layer", failing_b)
    out1 = _run(run_id)
    assert calls.count("a") == 1
    assert out1["agent_trace"]["b_layer"]["ok"] is False
    # A 的检查点已记录
    assert ckpt.load_checkpoints(run_id).get("a_layer")

    # 第二轮：从 B 重跑
    calls.clear()

    def ok_b(rid, checkpoint=None, concurrency=1):
        calls.append("b")
        return {"ok": True, "run_id": rid}

    monkeypatch.setattr(svc, "_run_b_layer", ok_b)
    out2 = _run(run_id, from_stage="b_layer")

    assert "a" not in calls, f"A 被重新执行了：{calls}"
    assert calls[:2] == ["b", "c"] or calls[0] == "b"
    assert out2["agent_trace"]["checkpoints"]["a_layer"] == "valid"
    assert out2["agent_trace"]["from_stage"] == "b_layer"


def test_report_failure_then_retry_does_not_return_old_report(run_env, monkeypatch):
    """⚠️ 核心验收：报告失败后重跑，不能拿旧报告冒充新结果。"""
    run_id = run_env
    _patch_plumbing(monkeypatch, run_id)
    calls = []
    _patch_common(monkeypatch, run_id, calls)

    # 先成功一轮，生成报告检查点
    _run(run_id)
    assert (run_store.run_dir(run_id) / "report_layer.json").is_file()

    # 报告层失败的一轮：必须真的重新执行，不能复用旧报告
    calls.clear()

    def failing_report(rid, checkpoint=None):
        calls.append("report")
        return {"ok": False, "error": "report boom"}

    monkeypatch.setattr(svc, "_run_report_layer", failing_report)
    out = _run(run_id, from_stage="report_layer")

    assert calls.count("report") == 1, "旧报告被复用了，没有真正重跑"
    assert out["agent_trace"]["report_layer"]["ok"] is False
    # 旧报告文件已被删除（不能留着冒充新结果）
    assert not (run_store.run_dir(run_id) / "report_layer.json").is_file()


def test_all_layers_reused_on_second_run(run_env, monkeypatch):
    """指纹一致 ⇒ 第二次不再调用任何分析层。"""
    run_id = run_env
    _patch_plumbing(monkeypatch, run_id)
    calls = []
    _patch_common(monkeypatch, run_id, calls)

    _run(run_id)
    # 模拟各层真实落盘 + 记录检查点
    for stage in ("a_layer", "b_layer", "c_layer", "report_layer"):
        (run_store.run_dir(run_id) / ckpt.ARTIFACTS[stage]).write_text("{}", encoding="utf-8")
        if not ckpt.load_checkpoints(run_id).get(stage):
            ckpt.mark_stage(run_id, stage, ckpt.stage_fingerprint(run_id, stage))

    calls.clear()
    out = _run(run_id, from_stage="report_layer")

    # 从报告层重跑 ⇒ 只执行报告层
    assert calls == ["report"], calls
    assert out["agent_trace"]["checkpoints"]["a_layer"] == "valid"


def test_busy_when_concurrent(run_env, monkeypatch):
    """同一会话并发调用 ⇒ busy，不并发执行。"""
    run_id = run_env
    _patch_plumbing(monkeypatch, run_id)
    _patch_common(monkeypatch, run_id, [])

    svc._ACTIVE_SESSIONS.add("s1")
    try:
        out = _run(run_id)
        assert out["status"] == "busy"
    finally:
        svc._ACTIVE_SESSIONS.discard("s1")


def test_unknown_from_stage_rejected(run_env, monkeypatch):
    run_id = run_env
    _patch_plumbing(monkeypatch, run_id)
    _patch_common(monkeypatch, run_id, [])
    with pytest.raises(ValueError):
        _run(run_id, from_stage="not_a_stage")
