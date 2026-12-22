"""整理层研究报告的落盘与读取。

文件位置：`data/raw/research_runs/{run_id}/report_layer.json`（与 `a_layer.json` /
`b_layer.json` / `c_layer.json` 并列，属于本次 run 的侧车）。

## 为什么落盘

整理层是独立的后台成果：报告可复查、可离线重跑，不必每次重算 A/B/C。

## 存的是什么

`summary`、`sections`（每节含主题，主题含 `body` / `source_refs` / `evidence_refs`）、
`open_questions`、`limitations`、`warnings`、`layer_states`（各层运行状态，
**由程序判定**）、`finish_reason`、`max_output_tokens`、`retry_errors`。

## 不做的事

- ⛔ 不写 `session.exploration_report`（旧报告容器的迁移另行处理）。
- ⛔ 不保留历史版本，不做迁移。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

#: 侧车文件名。
REPORT_LAYER_FILE = "report_layer.json"

#: 落盘格式版本；结构变更时递增，读取方可据此判断。
#: v2：新增可选的 `opening` / `sections[].lead` / `closing`（旧报告缺省仍可读）。
SCHEMA_VERSION = 2


def report_layer_path(run_id: str) -> Path:
    """本次 run 的整理层结果路径。"""
    from app.services.research.run_store import run_dir

    return run_dir(run_id) / REPORT_LAYER_FILE


def build_payload(run_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
    """组装可独立读取的载荷（只加元信息，不改动报告内容）。"""
    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ok": bool(result.get("ok", True)),
    }
    for key in (
        "opening",
        "summary",
        "sections",
        "creator_advice",
        "open_questions",
        "limitations",
        "warnings",
        "quality_metrics",
        "layer_states",
        "finish_reason",
        "max_output_tokens",
        "retry_errors",
        "error",
    ):
        if key in result:
            payload[key] = result[key]
    return payload


def save_report_layer(run_id: str, result: Dict[str, Any]) -> Path:
    """原子写入并**回读校验**，返回文件路径。

    ⚠️ 写完后必须确认文件真实存在且可反序列化，否则抛异常 ——
    不允许「trace 说成功、文件却不存在」。
    """
    from app.services.research.run_store import atomic_write_json

    path = report_layer_path(run_id)
    atomic_write_json(path, build_payload(run_id, result))

    if not path.is_file():
        raise OSError(f"report_layer file missing after write: {path}")
    load_report_layer(run_id)  # 回读校验：能反序列化才算成功
    return path


def load_report_layer(run_id: str) -> Dict[str, Any]:
    """按 run_id 读取载荷。文件不存在时抛 :class:`FileNotFoundError`。"""
    path = report_layer_path(run_id)
    if not path.is_file():
        raise FileNotFoundError(f"report_layer result not found: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"report_layer payload is not an object: {path}")
    return payload


__all__ = [
    "REPORT_LAYER_FILE",
    "SCHEMA_VERSION",
    "build_payload",
    "load_report_layer",
    "report_layer_path",
    "save_report_layer",
]
