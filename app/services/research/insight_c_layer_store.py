"""C 层创作机会结果的落盘与读取。

文件位置：`data/raw/research_runs/{run_id}/c_layer.json`（与 `a_layer.json` /
`b_layer.json` 并列，属于本次 run 的侧车）。

## 为什么落盘

C 依赖 A 与 B 的成果，耗时以分钟计。落盘后：结果可复查、可离线重跑，
不必每次重算 A/B。

## 存的是什么

`summary`、`opportunities`（每条含 `what` / `why` / `angle` / `derived_from` /
`evidence_refs`，以及**程序计算**的 `evidence_count` / `note_count` /
`concentration`）、`warnings`、`finish_reason`、`max_output_tokens`、`retry_errors`。

## 不做的事

- ⛔ 不写 `session.exploration_report`。
- ⛔ 不保留历史版本，不做迁移。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

#: 侧车文件名。
C_LAYER_FILE = "c_layer.json"

#: 落盘格式版本；结构变更时递增，读取方可据此判断。
SCHEMA_VERSION = 1


def c_layer_path(run_id: str) -> Path:
    """本次 run 的 C 层结果路径。"""
    from app.services.research.run_store import run_dir

    return run_dir(run_id) / C_LAYER_FILE


def build_payload(run_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
    """组装可独立读取的载荷（只加元信息，不改动分析内容）。"""
    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ok": bool(result.get("ok", True)),
    }
    for key in (
        "summary",
        "opportunities",
        "warnings",
        "finish_reason",
        "max_output_tokens",
        "retry_errors",
        "error",
    ):
        if key in result:
            payload[key] = result[key]
    return payload


def save_c_layer(run_id: str, result: Dict[str, Any]) -> Path:
    """原子写入并**回读校验**，返回文件路径。

    ⚠️ 写完后必须确认文件真实存在且可反序列化，否则抛异常 ——
    不允许「trace 说成功、文件却不存在」。
    """
    from app.services.research.run_store import atomic_write_json

    path = c_layer_path(run_id)
    atomic_write_json(path, build_payload(run_id, result))

    if not path.is_file():
        raise OSError(f"c_layer file missing after write: {path}")
    load_c_layer(run_id)  # 回读校验：能反序列化才算成功
    return path


def load_c_layer(run_id: str) -> Dict[str, Any]:
    """按 run_id 读取载荷。文件不存在时抛 :class:`FileNotFoundError`。"""
    path = c_layer_path(run_id)
    if not path.is_file():
        raise FileNotFoundError(f"c_layer result not found: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"c_layer payload is not an object: {path}")
    return payload


__all__ = [
    "C_LAYER_FILE",
    "SCHEMA_VERSION",
    "build_payload",
    "c_layer_path",
    "load_c_layer",
    "save_c_layer",
]
