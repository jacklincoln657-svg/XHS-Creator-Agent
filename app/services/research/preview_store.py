"""
研究方向预览落盘：data/raw/research_previews/{preview_id}.json

绑定：原始范围指纹 + 已门禁 Brief + gated request。
一次性消费；过期或指纹不匹配则不可创建任务。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from app.models.schemas import SearchCrawlRequest

PREVIEWS_DIR = Path("data/raw/research_previews")
DEFAULT_TTL_SEC = 3600


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat(timespec="seconds")


def new_preview_id() -> str:
    return uuid.uuid4().hex


def preview_path(preview_id: str) -> Path:
    return PREVIEWS_DIR / f"{preview_id}.json"


def scope_fingerprint(request: SearchCrawlRequest) -> str:
    """与研究方向相关的输入指纹；表单/对话上下文变更后必须与预览不一致。"""
    ctx = (getattr(request, "conversation_context", None) or "").strip()
    # 只吃摘要 hash，避免整段对话进指纹 payload 过大
    ctx_fp = hashlib.sha256(ctx.encode("utf-8")).hexdigest()[:16] if ctx else ""
    payload = {
        "user_query": (request.user_query or "").strip(),
        "clarification": (request.clarification or "").strip(),
        "conversation_context_fp": ctx_fp,
        "keywords": [str(k).strip() for k in (request.keywords or []) if str(k).strip()],
        "topic_words": [str(k).strip() for k in (request.topic_words or []) if str(k).strip()],
        "min_comments": int(request.min_comments or 0),
        "min_likes": int(request.min_likes or 0),
        "min_favorites": int(request.min_favorites or 0),
        "target_count": int(request.target_count or 20),
        "budget_tier": (request.budget_tier or "standard").lower(),
        # ⚠️ 采集预算档位必须进指纹 —— 否则用户切换档位后旧 preview 仍可被消费
        #    ⇒ 出现「界面显示快速、实际跑标准」。不传时统一按 standard。
        "crawl_depth": (getattr(request, "crawl_depth", None) or "standard").lower(),
        "recall_backend": (request.recall_backend or "hybrid").lower(),
        "account_id": request.account_id,
        "creator_reference_profile_id": (
            getattr(request, "creator_reference_profile_id", None) or ""
        ).strip(),
        "creator_reference_version": getattr(request, "creator_reference_version", None),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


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


def save_preview(record: Dict[str, Any]) -> Path:
    pid = record["preview_id"]
    path = preview_path(pid)
    atomic_write_json(path, record)
    return path


def load_preview(preview_id: str) -> Optional[Dict[str, Any]]:
    path = preview_path(preview_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def create_preview_record(
    *,
    gated_request: SearchCrawlRequest,
    brief: Dict[str, Any],
    composed_query: str,
    scope_fp: str,
    ttl_sec: int = DEFAULT_TTL_SEC,
) -> Dict[str, Any]:
    now = _utc_now()
    preview_id = new_preview_id()
    record = {
        "preview_id": preview_id,
        "status": "pending",  # pending | consumed | expired
        "created_at": now.isoformat(timespec="seconds"),
        "expires_at": (now + timedelta(seconds=ttl_sec)).isoformat(timespec="seconds"),
        "consumed_at": None,
        "run_id": None,
        "scope_fingerprint": scope_fp,
        "composed_query": composed_query,
        "research_brief": brief,
        # ⚠️ 模块 C：记录本预览的**研究路径**。
        #    用途：消费 preview 时校验路径一致（防「洞察消费创作预览」）。
        #    ⚠️ **刻意不放进 `scope_fingerprint`** —— 加进去会改变创作路径的
        #    既有指纹 ⇒ 全部旧 preview 失配 ⇒ 400（违反零回归要求）。
        #    这里用**独立字段**做绑定 ⇒ 创作路径指纹逐字节不变。
        "research_path": (
            getattr(gated_request, "research_path", None) or "creation"
        ),
        "gated_request": gated_request.model_dump(mode="json"),
        "effective_keywords": list(gated_request.keywords or []),
    }
    save_preview(record)
    return record


class PreviewError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def consume_preview(
    preview_id: str,
    *,
    scope_fp: str,
    research_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    校验并标记为已消费（一次性）。返回完整 preview 记录。

    ⚠️ 模块 C：若传入 `research_path`，则校验本预览的路径与其一致。
    用途：防「洞察路径消费创作路径的预览」（TTL 1 小时，指纹不含路径）。
    ⚠️ 传 `None` ⇒ **不校验**（旧调用方行为完全不变）。
    """
    record = load_preview(preview_id)
    if not record:
        raise PreviewError("preview_not_found", "预览不存在或已失效")

    # ⚠️ 模块 C：路径绑定校验（放在最前，避免误消费）
    if research_path is not None:
        preview_path_value = str(record.get("research_path") or "creation").strip()
        if preview_path_value != str(research_path).strip():
            raise PreviewError(
                "preview_path_mismatch",
                "预览的研究模式与本次不一致，请重新分析后再确认",
            )

    if record.get("status") == "consumed":
        raise PreviewError("preview_consumed", "该预览已用于创建任务，请重新分析")

    exp = record.get("expires_at")
    if exp:
        try:
            exp_dt = datetime.fromisoformat(exp)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if _utc_now() > exp_dt:
                record["status"] = "expired"
                save_preview(record)
                raise PreviewError("preview_expired", "预览已过期，请重新分析")
        except PreviewError:
            raise
        except Exception:
            pass

    if record.get("status") != "pending":
        raise PreviewError("preview_invalid", f"预览状态不可用：{record.get('status')}")

    if (record.get("scope_fingerprint") or "") != (scope_fp or ""):
        raise PreviewError(
            "preview_scope_mismatch",
            "研究范围已变更，请先重新分析后再确认",
        )

    brief = record.get("research_brief") or {}
    if isinstance(brief, dict) and brief.get("status") != "ready":
        raise PreviewError("preview_not_ready", "预览 Brief 未处于 ready，禁止创建任务")

    record["status"] = "consumed"
    record["consumed_at"] = _utc_now_iso()
    save_preview(record)
    return record


def attach_run_id(preview_id: str, run_id: str) -> None:
    record = load_preview(preview_id)
    if not record:
        return
    record["run_id"] = run_id
    save_preview(record)
