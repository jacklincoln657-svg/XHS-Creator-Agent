"""阶段检查点的定向测试（不调用真实 LLM、不碰真实数据目录）。

覆盖本轮最容易出错的三点：
1. 指纹不匹配 ⇒ **不复用**（不能仅凭文件存在就跳过）。
2. 重跑某层 ⇒ 该层及**全部下游**产物失效（否则旧报告冒充新结果）。
3. `pipeline` 状态只写自己的子对象，**不改变**采集任务的 `status`。
"""
from __future__ import annotations

import json

import pytest

from app.services.research import insight_checkpoint as ckpt
from app.services.research import run_store


@pytest.fixture()
def runs_dir(tmp_path, monkeypatch):
    """把 run 目录指向临时目录，不碰真实数据。"""
    monkeypatch.setattr(run_store, "RUNS_DIR", tmp_path)
    return tmp_path


def _make_run(runs_dir, run_id: str = "r1") -> str:
    d = runs_dir / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "insight_comments.json").write_text(
        json.dumps({"notes": [{"note_id": "n1", "comments": ["a", "b"]}]},
                   ensure_ascii=False),
        encoding="utf-8",
    )
    (d / "request.json").write_text(
        json.dumps({"research_brief": {"topic": "独居青年"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    run_store.create_run_record(run_id=run_id, request_payload={"x": 1})
    return run_id


def _write_artifact(runs_dir, run_id: str, stage: str) -> None:
    name = ckpt.ARTIFACTS[stage]
    (runs_dir / run_id / name).write_text("{}", encoding="utf-8")


# ── 1. 指纹与有效性 ────────────────────────────────────────────────────

def test_missing_when_no_artifact(runs_dir):
    rid = _make_run(runs_dir)
    fp = ckpt.stage_fingerprint(rid, "b_layer")
    assert ckpt.stage_status(rid, "b_layer", fp) == "missing"


def test_valid_after_mark_with_same_fingerprint(runs_dir):
    rid = _make_run(runs_dir)
    _write_artifact(runs_dir, rid, "b_layer")
    fp = ckpt.stage_fingerprint(rid, "b_layer")
    ckpt.mark_stage(rid, "b_layer", fp)
    assert ckpt.stage_status(rid, "b_layer", fp) == "valid"


def test_stale_when_fingerprint_differs(runs_dir):
    """⚠️ 关键：产物文件在，但输入变了 ⇒ 必须判为无效，不能复用。"""
    rid = _make_run(runs_dir)
    _write_artifact(runs_dir, rid, "b_layer")
    old = ckpt.stage_fingerprint(rid, "b_layer")
    ckpt.mark_stage(rid, "b_layer", old)

    # 语料变化（重新采集 / 换材料）
    (runs_dir / rid / "insight_comments.json").write_text(
        json.dumps({"notes": [{"note_id": "n9", "comments": ["完全不同"]}]},
                   ensure_ascii=False),
        encoding="utf-8",
    )
    new = ckpt.stage_fingerprint(rid, "b_layer")
    assert new != old
    assert ckpt.stage_status(rid, "b_layer", new) == "stale"


def test_legacy_artifact_without_fingerprint_is_stale(runs_dir):
    """指纹机制之前生成的产物没有记录 ⇒ 不可信，按无效处理。"""
    rid = _make_run(runs_dir)
    _write_artifact(runs_dir, rid, "a_layer")
    fp = ckpt.stage_fingerprint(rid, "a_layer")
    assert ckpt.stage_status(rid, "a_layer", fp) == "stale"


def test_brief_change_invalidates(runs_dir):
    rid = _make_run(runs_dir)
    _write_artifact(runs_dir, rid, "c_layer")
    fp = ckpt.stage_fingerprint(rid, "c_layer")
    ckpt.mark_stage(rid, "c_layer", fp)

    (runs_dir / rid / "request.json").write_text(
        json.dumps({"research_brief": {"topic": "换了题材"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert ckpt.stage_status(rid, "c_layer", ckpt.stage_fingerprint(rid, "c_layer")) == "stale"


def test_a_and_b_fingerprints_are_independent(runs_dir):
    """A、B 是并行兄弟层：各自的指纹必须不同（否则会互相误判）。"""
    rid = _make_run(runs_dir)
    assert ckpt.stage_fingerprint(rid, "a_layer") != ckpt.stage_fingerprint(rid, "b_layer")


# ── 2. 下游失效 ──────────────────────────────────────────────────────

def test_invalidate_from_b_keeps_a(runs_dir):
    """A 完成、B 失败 ⇒ 重跑 B：A 的产物必须**保留**。"""
    rid = _make_run(runs_dir)
    for stage in ("a_layer", "b_layer", "c_layer", "report_layer"):
        _write_artifact(runs_dir, rid, stage)
        ckpt.mark_stage(rid, stage, ckpt.stage_fingerprint(rid, stage))

    removed = ckpt.invalidate_from(rid, "b_layer")

    assert set(removed) == {"b_layer", "c_layer", "report_layer"}
    assert (runs_dir / rid / "a_layer.json").is_file()
    for stage in ("b_layer", "c_layer", "report_layer"):
        assert not (runs_dir / rid / ckpt.ARTIFACTS[stage]).is_file()


def test_invalidate_from_report_layer_removes_only_report(runs_dir):
    """报告生成失败后重试 ⇒ 只删旧报告，A/B/C 保留。"""
    rid = _make_run(runs_dir)
    for stage in ("a_layer", "b_layer", "c_layer", "report_layer"):
        _write_artifact(runs_dir, rid, stage)
        ckpt.mark_stage(rid, stage, ckpt.stage_fingerprint(rid, stage))

    ckpt.invalidate_from(rid, "report_layer")

    assert not (runs_dir / rid / "report_layer.json").is_file()
    for stage in ("a_layer", "b_layer", "c_layer"):
        assert (runs_dir / rid / ckpt.ARTIFACTS[stage]).is_file()


def test_invalidate_from_c_keeps_a_and_b(runs_dir):
    rid = _make_run(runs_dir)
    for stage in ("a_layer", "b_layer", "c_layer", "report_layer"):
        _write_artifact(runs_dir, rid, stage)

    ckpt.invalidate_from(rid, "c_layer")

    assert (runs_dir / rid / "a_layer.json").is_file()
    assert (runs_dir / rid / "b_layer.json").is_file()
    assert not (runs_dir / rid / "c_layer.json").is_file()
    assert not (runs_dir / rid / "report_layer.json").is_file()


def test_materials_does_not_delete_comments(runs_dir):
    """`materials` 没有自己的产物：不得删除采集语料。"""
    rid = _make_run(runs_dir)
    ckpt.invalidate_from(rid, "materials")
    assert (runs_dir / rid / "insight_comments.json").is_file()


# ── 3. pipeline 状态与采集 status 隔离 ────────────────────────────────

def test_pipeline_write_does_not_change_crawl_status(runs_dir):
    """⚠️ 关键：写管道进度不得改动采集任务的 `status` / `stage` 语义。"""
    rid = _make_run(runs_dir)
    before = run_store.load_run(rid)
    assert before["status"] == "queued"

    ckpt.patch_pipeline(rid, stage="b_layer", stages={"a_layer": "done", "b_layer": "running"})

    after = run_store.load_run(rid)
    # 采集字段原样
    assert after["status"] == before["status"]
    assert after["stage"] == before["stage"]
    # 管道进度在自己的子对象里
    assert after["pipeline"]["stage"] == "b_layer"
    assert after["pipeline"]["stages"] == {"a_layer": "done", "b_layer": "running"}


def test_pipeline_merges_stages_across_calls(runs_dir):
    rid = _make_run(runs_dir)
    ckpt.patch_pipeline(rid, stages={"a_layer": "done"})
    ckpt.patch_pipeline(rid, stages={"b_layer": "failed"})
    stages = ckpt.read_pipeline(rid)["stages"]
    assert stages == {"a_layer": "done", "b_layer": "failed"}


def test_mark_stale_runs_interrupted_ignores_pipeline(runs_dir):
    """启动清理只看采集 `status`：管道状态不会让它误判。"""
    rid = _make_run(runs_dir)
    run_store.update_run(rid, status="succeeded")
    ckpt.patch_pipeline(rid, stage="b_layer", stages={"b_layer": "running"})

    touched = run_store.mark_stale_runs_interrupted()

    assert touched == []
    assert run_store.load_run(rid)["status"] == "succeeded"


def test_patch_pipeline_survives_missing_run(runs_dir):
    """run 记录不存在时不得抛异常打断研究。"""
    ckpt.patch_pipeline("no_such_run", stage="a_layer")
    assert ckpt.read_pipeline("no_such_run") == {}


# ── 4. 失败即清理（真实故障驱动）──────────────────────────────────────

def test_mark_failed_removes_stale_artifact(runs_dir):
    """⚠️ 关键：某层失败时必须删掉它的旧产物。

    真实故障：B 失败后 `b_layer.json` 还是上一轮的，C 拿它跑出了 13 条机会，
    最终报告把一次失败包装成了成功。
    """
    rid = _make_run(runs_dir)
    _write_artifact(runs_dir, rid, "b_layer")
    ckpt.mark_stage(rid, "b_layer", ckpt.stage_fingerprint(rid, "b_layer"))
    assert (runs_dir / rid / "b_layer.json").is_file()

    ckpt.mark_failed(rid, "b_layer", "boom")

    assert not (runs_dir / rid / "b_layer.json").is_file()
    entry = ckpt.load_checkpoints(rid)["b_layer"]
    assert entry["state"] == "failed"
    assert entry["error"] == "boom"


def test_failed_stage_is_not_reusable(runs_dir):
    """失败记录不得被判为 valid（哪怕指纹相同）。"""
    rid = _make_run(runs_dir)
    fp = ckpt.stage_fingerprint(rid, "c_layer")
    ckpt.mark_failed(rid, "c_layer", "boom")
    assert ckpt.stage_status(rid, "c_layer", fp) == "missing"
