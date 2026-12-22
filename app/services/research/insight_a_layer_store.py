"""A 层分析结果的落盘与读取。

文件位置：`data/raw/research_runs/{run_id}/a_layer.json`（与 `b_layer.json` 并列，
属于本次 run 的侧车）。

## 为什么独立落盘

- 旧 A 的结果存在 `session.exploration_report`（`ExplorationReport`）。
  新 A 是**另一套**全语料两阶段分析，写进同一容器就会新旧混用
  ⇒ 必须独立，互不覆盖。
- A1 逐篇画像 + A2 综合都要可复查、可离线供 C 层读取，不必每次重跑 LLM。

## 存的是什么

`coverage`（程序统计）、`a1`（逐篇画像、问题记录、失败篇）、`a2`（跨篇综合，
含程序计算的 `topic_stats`）、`a2_error`（失败时的台账）、`ok`。

## 不做的事

- ⛔ 不写 `session.exploration_report`，不改旧 A 的任何字段。
- ⛔ 不改分析逻辑、提示词或判据。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

#: 侧车文件名。
A_LAYER_FILE = "a_layer.json"

#: 落盘格式版本；结构变更时递增，读取方可据此判断。
#: v1：`coverage` / `a1` / `a2` / `a2_error` / `ok`。
SCHEMA_VERSION = 1


def a_layer_path(run_id: str) -> Path:
    """本次 run 的 A 层结果路径。"""
    from app.services.research.run_store import run_dir

    return run_dir(run_id) / A_LAYER_FILE


def build_payload(run_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
    """组装可独立读取的载荷。

    `result` 是 :func:`insight_a_stages.run_a_stages` 的返回结构；
    这里只加元信息，**不改动**其中的分析内容。
    """
    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ok": bool(result.get("ok")),
    }
    for key in ("coverage", "a1", "a2", "a2_error"):
        if key in result:
            payload[key] = result[key]
    return payload


def save_a_layer(run_id: str, result: Dict[str, Any]) -> Path:
    """原子写入并**回读校验**，返回文件路径。

    ⚠️ 写完后必须确认文件真实存在且可反序列化，否则抛异常 ——
    不允许「trace 说成功、文件却不存在」。
    """
    from app.services.research.run_store import atomic_write_json

    path = a_layer_path(run_id)
    atomic_write_json(path, build_payload(run_id, result))

    if not path.is_file():
        raise OSError(f"a_layer file missing after write: {path}")
    load_a_layer(run_id)  # 回读校验：能反序列化才算成功
    return path


def load_a_layer(run_id: str) -> Dict[str, Any]:
    """按 run_id 读取载荷。文件不存在时抛 :class:`FileNotFoundError`。"""
    path = a_layer_path(run_id)
    if not path.is_file():
        raise FileNotFoundError(f"a_layer result not found: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"a_layer payload is not an object: {path}")
    return payload


__all__ = [
    "A_LAYER_FILE",
    "SCHEMA_VERSION",
    "a_layer_path",
    "build_payload",
    "load_a_layer",
    "save_a_layer",
]
