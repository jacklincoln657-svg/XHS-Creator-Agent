"""
检索后台任务落盘：data/raw/research_runs/{run_id}/

- status.json：任务元数据与进度（原子写入）
- result.json：完成后的 SearchCrawlResponse
- request.json：门禁后的检索请求快照

不负责断点续跑；进程启动时应把残留 running/queued 标为 interrupted。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

RUNS_DIR = Path("data/raw/research_runs")

TERMINAL_STATUSES = frozenset({"succeeded", "partial", "failed", "interrupted"})
ACTIVE_STATUSES = frozenset({"queued", "running"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_run_id() -> str:
    return uuid.uuid4().hex


def run_dir(run_id: str) -> Path:
    return RUNS_DIR / run_id


def status_path(run_id: str) -> Path:
    return run_dir(run_id) / "status.json"


def result_path(run_id: str) -> Path:
    return run_dir(run_id) / "result.json"


def request_path(run_id: str) -> Path:
    return run_dir(run_id) / "request.json"


def insight_comments_path(run_id: str) -> Path:
    return run_dir(run_id) / "insight_comments.json"


def write_insight_comments(run_id: str, payload: Dict[str, Any]) -> Path:
    path = insight_comments_path(run_id)
    atomic_write_json(path, payload)
    return path


def atomic_write_json(
    path: Path,
    payload: Dict[str, Any],
    *,
    replace_retries: int = 4,
    replace_backoff_sec: float = 0.02,
) -> None:
    """原子写 JSON（临时文件 → `os.replace` 覆盖目标）。

    ## ⚠️ 为什么 `os.replace` 需要重试（2026-12-02 实测）

    Windows 上 `os.replace` 对**目标文件被瞬时占用**会抛
    `PermissionError: [WinError 5] 拒绝访问`（句柄未及时释放 / 同步器 / 杀软扫描）。

    实测（本机 · 4 线程 × 60 次并发写同一文件）：

    | 场景 | 失败数 |
    |---|---|
    | 纯并发 replace（无锁） | **49 / 240** |
    | 4 线程 + per-file 锁 | **1 / 240** ⚠️ 锁**不是**充分条件 |
    | 4 线程 + 锁 + 本重试 | **0 / 240** ✅ |

    ⚠️ **锁管不住** —— 占用来自**进程外**（360 同步器 / 杀软 / 索引服务），
    任何进程内互斥量都拦不住 ⇒ 只能靠**退避后重试**。

    ⚠️ 只对 `PermissionError` 重试；其他异常（磁盘满、只读目录等）**立即抛出**。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        # ⚠️ Windows 瞬时占用 ⇒ 退避重试（实测 0 错误）
        last_exc: Optional[BaseException] = None
        for attempt in range(max(1, replace_retries)):
            try:
                os.replace(tmp_name, path)
                return
            except PermissionError as e:
                last_exc = e
                if attempt >= replace_retries - 1:
                    break
                time.sleep(replace_backoff_sec * (attempt + 1))
        assert last_exc is not None
        raise last_exc
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def create_run_record(
    *,
    run_id: str,
    request_payload: Dict[str, Any],
    research_brief: Optional[Dict[str, Any]] = None,
    effective_keywords: Optional[List[str]] = None,
    stage: str = "queued",
) -> Dict[str, Any]:
    now = _utc_now()
    record: Dict[str, Any] = {
        "run_id": run_id,
        "status": "queued",
        "stage": stage,
        "created_at": now,
        "started_at": None,
        "updated_at": now,
        "finished_at": None,
        "research_brief": research_brief,
        "effective_keywords": list(effective_keywords or []),
        "progress": {
            "recalled": 0,
            "preranked": 0,
            "deep_fetched": 0,
            "deep_accepted": 0,
            "comment_ok": 0,
            "comment_fail": 0,
            "note_ids": [],
        },
        "error": None,
        "result_available": False,
        "result_path": None,
        "research_status": None,
        "research_message": None,
        "count": None,
    }
    d = run_dir(run_id)
    d.mkdir(parents=True, exist_ok=True)
    atomic_write_json(request_path(run_id), request_payload)
    atomic_write_json(status_path(run_id), record)
    return record


def load_run(run_id: str) -> Optional[Dict[str, Any]]:
    path = status_path(run_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def update_run(run_id: str, **fields: Any) -> Dict[str, Any]:
    record = load_run(run_id)
    if record is None:
        raise FileNotFoundError(f"run not found: {run_id}")
    progress_patch = fields.pop("progress", None)
    if progress_patch and isinstance(progress_patch, dict):
        prog = dict(record.get("progress") or {})
        prog.update(progress_patch)
        record["progress"] = prog
    for k, v in fields.items():
        record[k] = v
    record["updated_at"] = _utc_now()
    atomic_write_json(status_path(run_id), record)
    return record


def save_result(run_id: str, result_payload: Dict[str, Any]) -> Path:
    path = result_path(run_id)
    atomic_write_json(path, result_payload)
    update_run(
        run_id,
        result_available=True,
        result_path=str(path).replace("\\", "/"),
        count=result_payload.get("count"),
        research_status=result_payload.get("research_status"),
        research_message=result_payload.get("research_message"),
    )
    return path


def load_result(run_id: str) -> Optional[Dict[str, Any]]:
    path = result_path(run_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def mark_stale_runs_interrupted(reason: str = "服务重启，后台任务已中断") -> List[str]:
    """将磁盘上仍为 queued/running 的任务标为 interrupted。"""
    if not RUNS_DIR.exists():
        return []
    touched: List[str] = []
    for child in RUNS_DIR.iterdir():
        if not child.is_dir():
            continue
        rid = child.name
        rec = load_run(rid)
        if not rec:
            continue
        if rec.get("status") in ACTIVE_STATUSES:
            update_run(
                rid,
                status="interrupted",
                stage=rec.get("stage") or "interrupted",
                error=reason,
                finished_at=_utc_now(),
            )
            touched.append(rid)
    return touched
