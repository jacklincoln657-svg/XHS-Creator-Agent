"""S6：Session 存储层 —— 原子校验写入 + 选择失效规则。

## 覆盖

1. `update_session_if`：校验通过才写、校验失败**完全不写**、校验看到锁内最新状态
2. `result_version` 变化 ⇒ **物理清空**用户选择
   - `None -> V1`（首次生成版本）也必须清空
   - `V1 -> V2` 清空
   - 同版本**不清空**（复用同一结果 → 保留选择）
3. `research_topics_result_version` 确实被持久化
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

from app.services.research import session_store as ss


@pytest.fixture
def store(tmp_path, monkeypatch):
    """把 Session 目录指到临时目录。"""
    monkeypatch.setattr(ss, "SESSIONS_DIR", tmp_path)
    return tmp_path


def _write_record(store_dir: Path, sid: str, record: Dict[str, Any]) -> None:
    store_dir.mkdir(parents=True, exist_ok=True)
    (store_dir / f"{sid}.json").write_text(
        json.dumps(record, ensure_ascii=False), encoding="utf-8"
    )


def _read_record(store_dir: Path, sid: str) -> Dict[str, Any]:
    return json.loads((store_dir / f"{sid}.json").read_text(encoding="utf-8"))


SID = "a" * 32


# ── 1. update_session_if：原子性 ───────────────────────────────────────


class TestUpdateSessionIf:
    def test_writes_when_validator_passes(self, store):
        _write_record(store, SID, {"research_session_id": SID, "stage": "created"})
        out = ss.update_session_if(
            SID, {"stage": "running"}, lambda rec: None
        )
        assert out["stage"] == "running"
        assert _read_record(store, SID)["stage"] == "running"

    def test_writes_nothing_when_validator_raises(self, store):
        """⚠️ 校验失败 → **一个字节都不写**。"""
        _write_record(
            store,
            SID,
            {
                "research_session_id": SID,
                "stage": "created",
                "research_findings_selection": {"selections": ["keep"]},
            },
        )

        def _boom(rec):
            raise ValueError("result_version_conflict")

        with pytest.raises(ValueError):
            ss.update_session_if(SID, {"stage": "running"}, _boom)

        after = _read_record(store, SID)
        assert after["stage"] == "created"
        assert after["research_findings_selection"] == {"selections": ["keep"]}

    def test_validator_sees_locked_record(self, store):
        """校验器拿到的是**刚加载的**记录（不是旧快照）。"""
        _write_record(store, SID, {"research_session_id": SID, "stage": "created"})
        seen: Dict[str, Any] = {}

        def _check(rec):
            seen["stage"] = rec.get("stage")

        ss.update_session_if(SID, {"stage": "running"}, _check)
        assert seen["stage"] == "created"

    def test_validator_return_overrides_patch(self, store):
        """validator 返回的 dict 覆盖 patch（构造基于锁内最新值的写入）。"""
        _write_record(store, SID, {"research_session_id": SID, "stage": "created"})

        def _override(rec):
            return {"stage": "from_validator"}

        out = ss.update_session_if(SID, {"stage": "from_patch"}, _override)
        assert out["stage"] == "from_validator"

    def test_missing_session_raises(self, store):
        with pytest.raises(FileNotFoundError):
            ss.update_session_if("b" * 32, {}, lambda rec: None)

    def test_is_atomic_under_concurrent_calls(self, store):
        """并发调用不得产生撕裂状态：每条选择都完整（不丢字段）。"""
        import threading

        _write_record(store, SID, {"research_session_id": SID, "stage": "created"})
        errors: list = []

        def _worker(i: int) -> None:
            try:
                ss.update_session_if(
                    SID,
                    {
                        "research_findings_selection": {
                            "input_fingerprint": "fp",
                            "result_version": f"ver_{i}",
                            "selections": [{"finding_id": "rf_01"}],
                        }
                    },
                    lambda rec: None,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        final = _read_record(store, SID)
        sel = final["research_findings_selection"]
        # 完整结构：没有被并发写坏
        assert set(sel.keys()) == {"input_fingerprint", "result_version", "selections"}
        assert sel["selections"] == [{"finding_id": "rf_01"}]


# ── 2. result_version 变化 ⇒ 清空选择 ──────────────────────────────────


class TestVersionChangeClearsSelection:
    def _session_with(self, store, record: Dict[str, Any]) -> None:
        base = {"research_session_id": SID, "stage": "created"}
        base.update(record)
        _write_record(store, SID, base)

    def test_version_is_persisted(self, store):
        self._session_with(store, {})
        ss.patch_session(SID, {"research_topics_result_version": "V1"})
        assert _read_record(store, SID)["research_topics_result_version"] == "V1"

    def test_first_version_generation_clears_old_selection(self, store):
        """⚠️ `None -> V1`：历史 Session 的旧选择**必须**被清空。"""
        self._session_with(
            store,
            {"research_findings_selection": {"input_fingerprint": "fp", "selections": []}},
        )
        ss.patch_session(SID, {"research_topics_result_version": "V1"})
        assert _read_record(store, SID).get("research_findings_selection") is None

    def test_version_change_clears_old_selection(self, store):
        self._session_with(
            store,
            {
                "research_topics_result_version": "V1",
                "research_findings_selection": {"input_fingerprint": "fp", "selections": []},
            },
        )
        ss.patch_session(SID, {"research_topics_result_version": "V2"})
        assert _read_record(store, SID).get("research_findings_selection") is None

    def test_same_version_keeps_selection(self, store):
        """同版本（复用同一结果）→ **保留**选择。"""
        self._session_with(
            store,
            {
                "research_topics_result_version": "V1",
                "research_findings_selection": {"input_fingerprint": "fp", "selections": []},
            },
        )
        ss.patch_session(SID, {"research_topics_result_version": "V1"})
        assert _read_record(store, SID).get("research_findings_selection") is not None

    def test_no_selection_present_is_noop(self, store):
        self._session_with(store, {"research_topics_result_version": "V1"})
        ss.patch_session(SID, {"research_topics_result_version": "V2"})
        rec = _read_record(store, SID)
        assert rec["research_topics_result_version"] == "V2"
        assert rec.get("research_findings_selection") is None

    def test_fingerprint_change_still_clears(self, store):
        """旧规则保留：指纹变化也清空。"""
        self._session_with(
            store,
            {
                "research_topics_input_fingerprint": "fp_A",
                "research_findings_selection": {"input_fingerprint": "fp_A", "selections": []},
            },
        )
        ss.patch_session(SID, {"research_topics_input_fingerprint": "fp_B"})
        assert _read_record(store, SID).get("research_findings_selection") is None

    def test_same_fingerprint_keeps_selection(self, store):
        self._session_with(
            store,
            {
                "research_topics_input_fingerprint": "fp_A",
                "research_findings_selection": {"input_fingerprint": "fp_A", "selections": []},
            },
        )
        ss.patch_session(SID, {"research_topics_input_fingerprint": "fp_A"})
        assert _read_record(store, SID).get("research_findings_selection") is not None
