"""内容机会预览落盘（轻量 JSON，非数据库）。

供「预览 → 用户选择 → 生成」串联：生成时按 preview_id + index
取回已分析机会，避免重复 LLM 机会分析。
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

PREVIEW_DIR = Path("data/raw/opportunity_previews")
DEFAULT_TTL_SEC = 6 * 3600


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_preview_id() -> str:
    return uuid.uuid4().hex


def preview_path(preview_id: str) -> Path:
    safe = "".join(c for c in (preview_id or "") if c.isalnum() or c in "-_")
    return PREVIEW_DIR / f"{safe}.json"


def atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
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
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_opportunity_preview(record: Dict[str, Any]) -> Path:
    pid = record["preview_id"]
    path = preview_path(pid)
    atomic_write_json(path, record)
    return path


def load_opportunity_preview(preview_id: str) -> Optional[Dict[str, Any]]:
    path = preview_path(preview_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def create_opportunity_preview_record(
    *,
    opportunities: List[Dict[str, Any]],
    account_id: Optional[str],
    research_subject: str,
    task_goal: str,
    content_angle: str,
    note_ids: List[str],
    degraded: List[str],
    limitations: List[str],
    observed_facts: List[str],
    pack_dict: Dict[str, Any],
    ttl_sec: int = DEFAULT_TTL_SEC,
) -> Dict[str, Any]:
    now = _utc_now()
    preview_id = new_preview_id()
    record = {
        "preview_id": preview_id,
        "created_at": now.isoformat(timespec="seconds"),
        "expires_at": (now + timedelta(seconds=ttl_sec)).isoformat(timespec="seconds"),
        "account_id": account_id,
        "research_subject": research_subject,
        "task_goal": task_goal,
        "content_angle": content_angle,
        "note_ids": list(note_ids),
        "opportunities": opportunities,
        "degraded": list(degraded or []),
        "limitations": list(limitations or []),
        "observed_facts": list(observed_facts or []),
        "pack": pack_dict,
    }
    save_opportunity_preview(record)
    return record


def get_selected_opportunity(
    preview_id: str, index: int
) -> Optional[Dict[str, Any]]:
    """返回选中机会 dict；预览缺失/过期/越界则 None。"""
    rec = load_opportunity_preview(preview_id)
    if not rec:
        return None
    exp = rec.get("expires_at")
    if exp:
        try:
            expires = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if _utc_now() > expires:
                return None
        except Exception:
            pass
    opps = rec.get("opportunities") or []
    if not isinstance(index, int) or index < 0 or index >= len(opps):
        return None
    item = opps[index]
    return item if isinstance(item, dict) else None
