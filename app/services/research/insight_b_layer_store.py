"""B 层归纳结果的落盘与读取。

文件位置：`data/raw/research_runs/{run_id}/b_layer.json`（与 `insight_comments.json`
同目录，属于本次 run 的侧车）。

## 为什么落盘

B 层归纳耗时以分钟计，而 `final_records` 原先只存在于局部变量里，函数返回即销毁。
落盘后：

- 记录可复查、可离线调 C 层，不必每次重跑归纳；
- C 层接入时只需「读这个文件」，不需要重新设计数据通路。

## 存的是什么

**完整记录**，不是只有洞察文本：每条含 `observation`、`evidence`（`(note_id, index)`
位置索引，可回溯到具体评论）、`label`、`relation`、`distinction`、`merged_from`、`layer`，
以及派生字段 `support_count`。

## 不做的事

- ⛔ 不生成报告，不调用 `synthesize_exploration`（那是 C 层）。
- ⛔ 不改归纳逻辑、提示词或停止条件。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.services.research.insight_induction import InducedRecord

#: 侧车文件名。
B_LAYER_FILE = "b_layer.json"

#: 落盘格式版本；结构变更时递增，读取方可据此判断。
#: v2：记录带 `kind`（original/synthesis），不再存多轮 `layers` 明细。
#: v3：追加 `stage1` / `stage2` / `stage3` / `withdrawals` / `status`（三阶段整理结果）。
#: v4：追加 `final_insights`（合并去重后的统一清单，下游正式消费接口）。
SCHEMA_VERSION = 4


def b_layer_path(run_id: str) -> Path:
    """本次 run 的 B 层结果路径。"""
    from app.services.research.run_store import run_dir

    return run_dir(run_id) / B_LAYER_FILE


def build_payload(
    run_id: str,
    records: List[InducedRecord],
    summary: Optional[Dict[str, Any]] = None,
    artifacts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """组装可独立读取的载荷（记录 + 摘要，自包含）。

    v2 起不再写多轮 `layers` 明细：综合阶段只有一批次的运行指标，
    已并入 `summary`。

    v3 起 `artifacts` 携带三阶段整理的结果（`stage1` / `stage2` / `stage3` /
    `withdrawals` / `status`）。原始 `records` **始终完整保留**：
    阶段产出里的 `evidence` 坐标要靠它回溯到具体评论。

    v4 起 `artifacts` 追加 `final_insights`：合并去重后的统一清单，
    下游（C 层 / 综合报告）只需读这一份。
    """
    payload = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "record_count": len(records),
        "summary": dict(summary or {}),
        "records": [r.to_dict() for r in records],
    }
    if artifacts:
        payload.update(artifacts)
    return payload


def save_b_layer(
    run_id: str,
    records: List[InducedRecord],
    summary: Optional[Dict[str, Any]] = None,
    artifacts: Optional[Dict[str, Any]] = None,
) -> Path:
    """原子写入并**回读校验**，返回文件路径。

    ⚠️ 写完后必须确认文件真实存在且可反序列化，否则抛异常 ——
    不允许「trace 说成功、文件却不存在」。
    """
    from app.services.research.run_store import atomic_write_json

    path = b_layer_path(run_id)
    atomic_write_json(path, build_payload(run_id, records, summary, artifacts))

    if not path.is_file():
        raise OSError(f"b_layer file missing after write: {path}")
    load_b_layer(run_id)  # 回读校验：能反序列化才算成功
    return path


def load_b_layer(run_id: str) -> Dict[str, Any]:
    """按 run_id 读取载荷。文件不存在时抛 :class:`FileNotFoundError`。"""
    path = b_layer_path(run_id)
    if not path.is_file():
        raise FileNotFoundError(f"b_layer result not found: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"b_layer payload is not an object: {path}")
    return payload


def load_b_layer_records(run_id: str) -> List[InducedRecord]:
    """按 run_id 读回记录对象（供后续 C 层使用）。"""
    payload = load_b_layer(run_id)
    return [
        InducedRecord.from_dict(row)
        for row in (payload.get("records") or [])
        if isinstance(row, dict)
    ]
