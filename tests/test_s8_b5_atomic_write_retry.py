# -*- coding: utf-8 -*-
"""S8 批次 5 · E1：`atomic_write_json` 的 Windows 瞬时占用重试。

## 背景（2026-12-02 实测复现）

Windows 上 `os.replace` 目标文件被瞬时占用时抛
`PermissionError: [WinError 5] 拒绝访问`。

实测（本机 · 4 线程 × 60 次并发写同一文件 = 240 次）：

| 场景 | 失败数 |
|---|---|
| 纯并发 replace（无锁） | **49 / 240** |
| 4 线程 + per-file 锁 | **1 / 240** ⚠️ 锁**不是**充分条件 |
| 4 线程 + 锁 + 本重试 | **0 / 240** ✅ |

⚠️ 占用来自**进程外**（360 同步器 / 杀软 / 索引服务）
⇒ 任何进程内互斥量都拦不住 ⇒ 只能靠**退避后重试**。

## 本文件锁住什么

1. `PermissionError` ⇒ **重试**后成功（不抛）
2. 重试用尽 ⇒ **仍抛出**（不得静默吞掉失败）
3. **非** `PermissionError` ⇒ **立即抛出**（不得吞掉真实错误）
4. 真实并发写 ⇒ **0 错误** + 最终文件内容合法
5. 重试次数可配置（不得写死）
"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ── 1. 重试语义 ──────────────────────────────────────────────────────


def test_permission_error_is_retried(monkeypatch, tmp_path):
    """前 2 次 `PermissionError` ⇒ 第 3 次成功 ⇒ 不抛异常。"""
    import app.services.research.run_store as run_store

    real_replace = run_store.os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise PermissionError("[WinError 5] 拒绝访问")
        return real_replace(src, dst)

    monkeypatch.setattr(run_store.os, "replace", flaky_replace)

    target = tmp_path / "x.json"
    run_store.atomic_write_json(target, {"v": 1})

    assert calls["n"] == 3, "应重试到第 3 次才成功"
    assert json.loads(target.read_text(encoding="utf-8")) == {"v": 1}


def test_exhausted_retries_still_raises(monkeypatch, tmp_path):
    """重试用尽 ⇒ 必须抛出（不得静默吞掉失败）。"""
    import app.services.research.run_store as run_store

    def always_denied(src, dst):
        raise PermissionError("[WinError 5] 拒绝访问")

    monkeypatch.setattr(run_store.os, "replace", always_denied)

    target = tmp_path / "x.json"
    with pytest.raises(PermissionError):
        run_store.atomic_write_json(target, {"v": 1}, replace_retries=3)


def test_non_permission_error_raises_immediately(monkeypatch, tmp_path):
    """⚠️ 非 `PermissionError`（如磁盘满）⇒ **立即抛出**，不得重试掩盖。"""
    import app.services.research.run_store as run_store

    calls = {"n": 0}

    def broken(src, dst):
        calls["n"] += 1
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(run_store.os, "replace", broken)

    target = tmp_path / "x.json"
    with pytest.raises(OSError):
        run_store.atomic_write_json(target, {"v": 1}, replace_retries=5)
    assert calls["n"] == 1, "非 PermissionError 不得重试"


def test_no_temp_file_left_behind(monkeypatch, tmp_path):
    """失败时不得留下 `.tmp` 残留（否则目录会越积越多）。"""
    import app.services.research.run_store as run_store

    def always_denied(src, dst):
        raise PermissionError("[WinError 5] 拒绝访问")

    monkeypatch.setattr(run_store.os, "replace", always_denied)

    target = tmp_path / "x.json"
    with pytest.raises(PermissionError):
        run_store.atomic_write_json(target, {"v": 1}, replace_retries=2)

    leftovers = list(tmp_path.glob("*.tmp")) + list(tmp_path.glob(".*.tmp"))
    assert not leftovers, f"残留临时文件：{leftovers}"


def test_retry_count_is_configurable(monkeypatch, tmp_path):
    """重试次数**不得写死**（不同环境占用窗口不同）。"""
    import app.services.research.run_store as run_store

    calls = {"n": 0}

    def always_denied(src, dst):
        calls["n"] += 1
        raise PermissionError("[WinError 5] 拒绝访问")

    monkeypatch.setattr(run_store.os, "replace", always_denied)

    target = tmp_path / "x.json"
    with pytest.raises(PermissionError):
        run_store.atomic_write_json(target, {"v": 1}, replace_retries=5)
    assert calls["n"] == 5, f"应重试 5 次，实际 {calls['n']}"


# ── 2. 真实并发（回归原缺陷）────────────────────────────────────────


def test_concurrent_writes_have_zero_errors(tmp_path):
    """🔴 核心回归：真实并发写 ⇒ **0 错误** + 最终文件合法。

    ⚠️ 这是 2026-12-01 走查缺陷（`PermissionError: [WinError 5]` ⇒ 500）的直接回归测试。
    """
    import app.services.research.run_store as run_store

    target = tmp_path / "session.json"
    run_store.atomic_write_json(target, {"v": 0})

    errors: List[str] = []
    lock = threading.Lock()

    def writer(i: int) -> None:
        for k in range(40):
            try:
                run_store.atomic_write_json(target, {"v": i * 100 + k})
            except Exception as e:  # noqa: BLE001
                with lock:
                    errors.append(f"{type(e).__name__}: {e}")

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"并发写出现 {len(errors)} 次错误，首个：{errors[0] if errors else ''}"
    # 最终文件必须是合法 JSON（不是半截内容）
    final = json.loads(target.read_text(encoding="utf-8"))
    assert isinstance(final, dict) and "v" in final


def test_concurrent_writes_with_session_store(tmp_path, monkeypatch):
    """⚠️ **走真实 `session_store` 路径**（含 per-session 锁）⇒ 0 错误 + 消息齐全。

    ⚠️ 这才是生产路径：`session_store.append_message` → `atomic_write_json`。
    """
    import app.services.research.session_store as session_store

    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")

    # ⚠️ `create_session` 自己生成 sid（不接受外部指定）
    rec0 = session_store.create_session(user_goal_raw="测试")
    sid = rec0["research_session_id"]

    errors: List[str] = []
    lock = threading.Lock()

    def writer(i: int) -> None:
        for k in range(20):
            try:
                session_store.append_message(
                    sid, {"role": "system", "content": f"m{i}-{k}"}
                )
            except Exception as e:  # noqa: BLE001
                with lock:
                    errors.append(f"{type(e).__name__}: {e}")

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"并发 append 出现 {len(errors)} 次错误，首个：{errors[0] if errors else ''}"

    rec = session_store.load_session(sid)
    assert rec is not None
    # ⚠️ 消息**条数**必须正确（一条不多一条不少）—— 证明没丢写
    # ⚠️ `create_session` 自带 1 条 user 消息 ⇒ 期望 = 1 + 4*20
    expected = 1 + 4 * 20
    actual = len(rec.get("messages") or [])
    assert actual == expected, f"消息条数不符：期望 {expected}，实际 {actual}"

    # ⚠️ 内容也必须齐全（不能只是条数对、内容重复）
    contents = [m.get("content") for m in rec.get("messages") or []]
    for i in range(4):
        for k in range(20):
            assert f"m{i}-{k}" in contents, f"缺少消息 m{i}-{k}"
