"""人工反馈持久化（最小复盘闭环）。

- 落盘：data/raw/human_feedback/{account_id}/{feedback_id}.json
- 按账号隔离；按 research_subject/content_angle 保守相关匹配
- 读取失败返回空列表，调用方安全回退
- 不声称自进化；仅供「历史人工反馈」上下文块
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

FEEDBACK_DIR = Path("data/raw/human_feedback")
DEFAULT_LIMIT = 5
# 反馈类型（与产品 Op 对齐，可扩展）
FEEDBACK_TYPES = (
    "select_opportunity",
    "skip_opportunity",
    "reorganize",  # Op A
    "revise_draft",
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_GENERIC = frozenset(
    {
        "内容",
        "创作",
        "研究",
        "主题",
        "目标",
        "角度",
        "分享",
        "小红书",
        "笔记",
        "用户",
        "反馈",
        "the",
        "and",
        "for",
        "with",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_account_dir(account_id: Optional[str]) -> str:
    raw = (account_id or "").strip() or "_anonymous"
    safe = "".join(c for c in raw if c.isalnum() or c in "-_")
    return safe or "_anonymous"


def account_dir(account_id: Optional[str]) -> Path:
    return FEEDBACK_DIR / _safe_account_dir(account_id)


def new_feedback_id() -> str:
    return uuid.uuid4().hex


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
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


def topic_blob(
    research_subject: str = "",
    content_angle: str = "",
    task_goal: str = "",
) -> str:
    parts = [
        (research_subject or "").strip(),
        (content_angle or "").strip(),
        (task_goal or "").strip(),
    ]
    return " ".join(p for p in parts if p)


def _tokens(text: str) -> Set[str]:
    """轻量主题 token：空格词 + 连续中文串的 2-gram；过滤过短/过泛。"""
    out: Set[str] = set()
    raw = (text or "").casefold()
    for w in re.split(r"[\s|/|,，、；;]+", raw):
        w = w.strip()
        if len(w) >= 2 and w not in _GENERIC:
            out.add(w)
    for m in _CJK_RE.finditer(raw):
        s = m.group(0)
        if len(s) >= 2 and s not in _GENERIC:
            out.add(s)
        for i in range(len(s) - 1):
            bg = s[i : i + 2]
            if bg not in _GENERIC:
                out.add(bg)
    return out


def topics_related(current_blob: str, stored_blob: str) -> bool:
    """保守相关：双方均有主题信息且有实质 token 交集；否则不注入。"""
    cur = (current_blob or "").strip()
    sto = (stored_blob or "").strip()
    if not cur or not sto:
        return False
    a, b = _tokens(cur), _tokens(sto)
    if not a or not b:
        return False
    return bool(a & b)


def save_human_feedback(record: Dict[str, Any]) -> Dict[str, Any]:
    """写入一条反馈；补齐 id / created_at。返回落盘记录。"""
    account_id = (record.get("account_id") or "").strip() or None
    fid = (record.get("feedback_id") or "").strip() or new_feedback_id()
    ftype = (record.get("feedback_type") or "").strip()
    if ftype not in FEEDBACK_TYPES:
        ftype = "reorganize"
    reason = (record.get("reason") or record.get("text") or "").strip()
    subject = (record.get("research_subject") or "").strip()
    angle = (record.get("content_angle") or "").strip()
    goal = (record.get("task_goal") or "").strip()
    payload = {
        "feedback_id": fid,
        "created_at": record.get("created_at") or _utc_now_iso(),
        "account_id": account_id,
        "research_subject": subject,
        "content_angle": angle,
        "task_goal": goal,
        "topic_blob": topic_blob(subject, angle, goal),
        "feedback_type": ftype,
        "reason": reason,
        "preview_id": (record.get("preview_id") or "").strip() or None,
        "selected_opportunity_index": record.get("selected_opportunity_index"),
        "opportunity_title": (record.get("opportunity_title") or "").strip() or None,
        "session_id": (record.get("session_id") or "").strip() or None,
    }
    path = account_dir(account_id) / f"{fid}.json"
    _atomic_write_json(path, payload)
    return payload


def list_account_feedbacks(account_id: Optional[str]) -> List[Dict[str, Any]]:
    """账号下全部反馈（新→旧）；失败返回 []。"""
    d = account_dir(account_id)
    if not d.is_dir():
        return []
    rows: List[Dict[str, Any]] = []
    try:
        for p in d.glob("*.json"):
            if p.name.startswith("."):
                continue
            try:
                rows.append(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                continue
    except Exception:
        return []
    rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return rows


def load_relevant_feedbacks(
    *,
    account_id: Optional[str],
    research_subject: str = "",
    content_angle: str = "",
    task_goal: str = "",
    limit: int = DEFAULT_LIMIT,
) -> List[Dict[str, Any]]:
    """
    读取与当前任务相关的最近反馈。
    保守策略：无 account_id → 不注入；主题无法判断相关 → 不注入。
    """
    if not (account_id or "").strip():
        return []
    cur = topic_blob(research_subject, content_angle, task_goal)
    if not cur.strip():
        return []
    out: List[Dict[str, Any]] = []
    try:
        for rec in list_account_feedbacks(account_id):
            if not isinstance(rec, dict):
                continue
            stored = (rec.get("topic_blob") or "").strip() or topic_blob(
                str(rec.get("research_subject") or ""),
                str(rec.get("content_angle") or ""),
                str(rec.get("task_goal") or ""),
            )
            if not topics_related(cur, stored):
                continue
            if not (rec.get("reason") or "").strip() and not (
                rec.get("opportunity_title") or ""
            ).strip():
                continue
            out.append(rec)
            if len(out) >= max(1, int(limit)):
                break
    except Exception:
        return []
    return out


def format_history_feedback_block(records: List[Dict[str, Any]]) -> str:
    """供机会预览 / Writer 注入；空则返回空串。"""
    if not records:
        return ""
    lines = [
        "【历史人工反馈】（跨任务保存的用户判断；不是新采集事实，也不是自动学习结论）",
        "请在相关时参考；若与当前材料或目标冲突，以当前材料与本轮意图为准。",
    ]
    for i, r in enumerate(records, 1):
        ftype = r.get("feedback_type") or "?"
        subj = (r.get("research_subject") or "")[:40]
        title = (r.get("opportunity_title") or "")[:40]
        reason = (r.get("reason") or "")[:200]
        bit = f"{i}. 类型={ftype}"
        if subj:
            bit += f"；主题={subj}"
        if title:
            bit += f"；机会={title}"
        if reason:
            bit += f"；理由={reason}"
        lines.append(bit)
    return "\n".join(lines)
