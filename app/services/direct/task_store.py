"""
Direct（开始创作）任务落盘：data/raw/direct_tasks/{task_id}.json

独立于 ResearchSession / handoff；不读写 xhs_crawl_result。
仅存任务门禁态与 preview_id / run_id 绑定。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

TASKS_DIR = Path("data/raw/direct_tasks")

_ID_RE = re.compile(r"^dt_[a-f0-9]{24}$")

DIRECT_STAGES = frozenset(
    {
        "idle",
        "analyzing",
        "needs_clarification",
        "plan_ready",
        "crawling",
        "results_ready",
        "insights_ready",
        "angle_selection",
        "angle_confirmed",
        "writing",
        "done",
        "failed",
    }
)

# 主动澄清上限（Agent 连续要求澄清）；用户主动补充仍可再分析
MAX_AGENT_CLARIFY_ROUNDS = 5

# 采集预算档位（crawl_depth）的合法取值。
# ⚠️ 与 `app/services/local_site_crawler_service.py` 的档位口径一致。
CRAWL_DEPTHS = ("quick", "standard")


def _normalize_crawl_depth(value: Any) -> str:
    """档位归一：只接受 quick / standard，非法值（含存量任务缺字段）回落 standard。"""
    v = str(value or "").strip().lower()
    return v if v in CRAWL_DEPTHS else "standard"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_task_id() -> str:
    return "dt_" + uuid.uuid4().hex[:24]


def is_valid_task_id(task_id: str) -> bool:
    return bool(task_id and _ID_RE.fullmatch(task_id))


def task_path(task_id: str) -> Path:
    return TASKS_DIR / f"{task_id}.json"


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


def create_task_record(
    *,
    subject: str,
    user_goal: str = "",
    content_angle: str = "",
    writing_constraints: str = "",
    account_id: Optional[str] = None,
    allow_fictional_experience: bool = True,
    use_creator_memory: bool = False,
    current_direction_ids: Optional[List[str]] = None,
    creator_reference_profile_id: Optional[str] = None,
    creator_reference_version: Optional[int] = None,
    crawl_depth: str = "standard",
) -> Dict[str, Any]:
    task_id = new_task_id()
    now = _utc_now()
    record: Dict[str, Any] = {
        "task_id": task_id,
        "stage": "idle",
        "subject": (subject or "").strip(),
        "user_goal": (user_goal or "").strip(),
        "content_angle": (content_angle or "").strip(),
        "writing_constraints": (writing_constraints or "").strip(),
        "creator_experience": "",
        # 产品默认允许虚构第一人称；与 has_creator_experience 禁止互相推导
        "allow_fictional_experience": bool(allow_fictional_experience),
        "account_id": (account_id or "").strip() or None,
        # --- CreatorMemory（Stage 4 / P2）：用户主动开启才注入 ---
        # 默认 False：不开启则 Writer 完全不读取、不注入任何 CreatorMemory。
        # 存量任务没有该字段 → 读取时按 False 处理（无需数据迁移）。
        "use_creator_memory": bool(use_creator_memory),
        # 内容方向 id（来自真实分析结果的 ContentDirection.direction_id）。
        # 空列表 → 方向级经验不注入（账号级经验不受影响）。
        "current_direction_ids": list(current_direction_ids or []),
        # --- CreatorReference（外部参考创作者档案 → Writer 创作指导）---
        # 空 → Writer 完全不读取、不注入任何参考创作指导。
        # 存量任务没有该字段 → 读取时按 None 处理（无需数据迁移）。
        "creator_reference_profile_id": (
            str(creator_reference_profile_id or "").strip() or None
        ),
        "creator_reference_version": creator_reference_version,
        # --- 采集预算档位（crawl_depth）---
        # ⚠️ Direct 路径此前**硬编码** standard（池 90 / 墙钟 400）⇒
        #    用户在「开始创作」里**无法选 quick 降成本**。
        # ⚠️ 存量任务没有该字段 → 读取时按 "standard" 处理（无需数据迁移）。
        "crawl_depth": _normalize_crawl_depth(crawl_depth),
        "preview_id": None,
        "scope_fingerprint": None,
        "run_id": None,
        "research_brief": None,
        "composed_query": "",
        "effective_keywords": [],
        "clarifying_question": "",
        "assistant_reply": "",
        "conversation_turns": [],
        "agent_clarify_count": 0,
        # Batch2A：研究结果轻量快照（不存完整 items）
        "result_snapshot": None,
        # Batch2B：研究发现 / 候选选题 / 最终确认（不存完整 items）
        "research_snapshot": None,
        "angle_candidates": [],
        "angle_snapshot": None,
        "angle_confirmed_at": None,
        # 阶段 B：Writer 结果（绑定本 task；失败不伪装成功）
        "writer_result": None,
        "writer_status": None,
        "writer_error": None,
        "writer_input_trace": None,
        "writer_completed_at": None,
        "experience_confirmation": None,
        # M3-B：材料覆盖诊断用户可见状态（一等字段；非 writer_status）
        "delivery_diag_status": None,
        # 阶段 A：每次写稿一个 writer_run 摘要（可多次写稿/重写，追加式）
        "writer_runs": [],
        "error": None,
        "created_at": now,
        "updated_at": now,
    }
    save_task(record)
    return record


def load_task(task_id: str) -> Optional[Dict[str, Any]]:
    if not is_valid_task_id(task_id):
        return None
    path = task_path(task_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_task(record: Dict[str, Any]) -> Path:
    tid = record["task_id"]
    if not is_valid_task_id(tid):
        raise ValueError(f"invalid direct task_id: {tid}")
    record["updated_at"] = _utc_now()
    path = task_path(tid)
    atomic_write_json(path, record)
    return path


def update_task(task_id: str, **fields: Any) -> Dict[str, Any]:
    rec = load_task(task_id)
    if not rec:
        raise KeyError(f"direct task not found: {task_id}")
    stage = fields.get("stage")
    if stage is not None and stage not in DIRECT_STAGES:
        raise ValueError(f"invalid direct stage: {stage}")
    for k, v in fields.items():
        rec[k] = v
    save_task(rec)
    return rec


def append_conversation_turn(
    record: Dict[str, Any],
    *,
    role: str,
    text: str,
) -> None:
    turns: List[Dict[str, str]] = list(record.get("conversation_turns") or [])
    t = (text or "").strip()
    if not t:
        return
    turns.append({"role": role, "text": t[:2000]})
    # 控制体积
    record["conversation_turns"] = turns[-20:]


def build_conversation_context(record: Dict[str, Any]) -> str:
    turns = record.get("conversation_turns") or []
    lines = []
    for turn in turns[-12:]:
        if not isinstance(turn, dict):
            continue
        role = (turn.get("role") or "user").strip()
        text = (turn.get("text") or "").strip()
        if text:
            lines.append(f"{role}: {text}")
    return "\n".join(lines)
