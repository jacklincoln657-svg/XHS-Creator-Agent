"""
研究会话落盘：data/raw/research_sessions/{research_session_id}.json

轻量元数据 + 消息事件；材料全文仍在 research_runs / notes。
消息仅允许 append，禁止客户端整表覆盖。

同一 session 的 load→modify→save 使用进程内 RLock，避免多 Tab / 并发请求互踩 JSON。
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from app.services.research.run_store import atomic_write_json

# S8 批次 2：授权 / 任务身份字段名（集中在此，避免各处硬编码字符串）
from app.services.research.research_authorization import AUTH_FIELD, TASK_ID_FIELD

# S8 批次 4.5 · M2-a：第二轮定向研究完成标记的字段名
# ⚠️ 2026-12-01 合并：`direction_commit` 已并入 `creation_commit`。
from app.services.research.creation_commit import DEEP_DIVE_FIELD

# S8 批次 4.5 · M2-g：「本会话处在第一轮」标记的字段名
from app.services.research.creation_commit import FIRST_ROUND_FIELD

SESSIONS_DIR = Path("data/raw/research_sessions")
_ID_RE = re.compile(r"^[a-fA-F0-9]{16,64}$")

_GLOBAL_LOCK = threading.Lock()
_SESSION_LOCKS: Dict[str, threading.RLock] = {}


def _get_session_lock(session_id: str) -> threading.RLock:
    with _GLOBAL_LOCK:
        lock = _SESSION_LOCKS.get(session_id)
        if lock is None:
            lock = threading.RLock()
            _SESSION_LOCKS[session_id] = lock
        return lock


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_session_id() -> str:
    return uuid.uuid4().hex


def is_valid_session_id(session_id: str) -> bool:
    return bool(session_id and _ID_RE.fullmatch(session_id))


def session_path(session_id: str) -> Path:
    return SESSIONS_DIR / f"{session_id}.json"


def list_session_summaries(*, limit: int = 80) -> List[Dict[str, Any]]:
    """按创建时间升序编号 task1…，返回时按更新时间倒序（新的在上）。"""
    if not SESSIONS_DIR.exists():
        return []
    rows: List[Dict[str, Any]] = []
    for path in SESSIONS_DIR.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        sid = str(data.get("research_session_id") or path.stem).strip()
        if not is_valid_session_id(sid):
            continue
        rows.append(
            {
                "research_session_id": sid,
                "user_goal_raw": str(data.get("user_goal_raw") or "").strip(),
                "stage": data.get("stage") or "created",
                "active_run_id": data.get("active_run_id"),
                "created_at": data.get("created_at") or "",
                "updated_at": data.get("updated_at") or "",
                "message_count": len(data.get("messages") or []),
            }
        )
    rows.sort(key=lambda r: (r.get("created_at") or "", r["research_session_id"]))
    for i, row in enumerate(rows, start=1):
        row["task_label"] = f"task{i}"
    rows.sort(
        key=lambda r: (r.get("updated_at") or r.get("created_at") or "", r["research_session_id"]),
        reverse=True,
    )
    lim = max(1, min(int(limit or 80), 200))
    return rows[:lim]


def list_insight_session_summaries(*, limit: int = 50) -> List[Dict[str, Any]]:
    """列出**洞察路径**会话摘要（模块 C · P4 · A7）。

    ## ⚠️ 为什么**不**复用 `list_session_summaries`

    `list_session_summaries` 返回的摘要**不含 `research_path`** ⇒
    创作会话与洞察会话**混在一起** ⇒ 前端无法只显示洞察会话。

    ⇒ 这里**服务端过滤** `research_path == "insight"` 后返回。

    ## ⚠️ 不破坏现有接口

    - **不改** `list_session_summaries`（创作路径的历史列表行为完全不变）
    - **不改** `ResearchSessionSummary`（共享模型不新增字段 ⇒ 创作侧响应体不变）
    - 只**新增**这一个只读查询能力
    """
    if not SESSIONS_DIR.exists():
        return []
    rows: List[Dict[str, Any]] = []
    for path in SESSIONS_DIR.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        # ⚠️ **服务端保证只返回洞察会话**（前端不做过滤）。
        _path = str(data.get("research_path") or "creation").strip().lower() or "creation"
        if _path != "insight":
            continue
        sid = str(data.get("research_session_id") or path.stem).strip()
        if not is_valid_session_id(sid):
            continue
        # ⚠️ 历史遗留容器：只用于**识别历史旧报告**，不参与任何新机制判断。
        legacy = data.get("exploration_report")
        rows.append(
            {
                "research_session_id": sid,
                "user_goal_raw": str(data.get("user_goal_raw") or "").strip(),
                "stage": data.get("stage") or "created",
                "active_run_id": data.get("active_run_id"),
                "created_at": data.get("created_at") or "",
                "updated_at": data.get("updated_at") or "",
                "message_count": len(data.get("messages") or []),
                # ⚠️ 洞察专属：是否已有**新报告**（前端据此显示「已出报告」标记）。
                # ⚠️ 只认新报告归属 `report_run_id`，不看历史旧容器。
                "has_report": bool(data.get("report_run_id")),
                # ⚠️ 历史旧报告（只有 `exploration_report`、没有新报告归属）。
                #    仅用于如实标注「旧报告」，**不**参与聊天 / 读取 / 入口 /
                #    新报告生成判断。历史 JSON 保留，不迁移。
                "legacy_report": bool(
                    isinstance(legacy, dict) and legacy and not data.get("report_run_id")
                ),
            }
        )
    rows.sort(
        key=lambda r: (r.get("updated_at") or r.get("created_at") or "", r["research_session_id"]),
        reverse=True,
    )
    lim = max(1, min(int(limit or 50), 200))
    return rows[:lim]


# ── 模块 C：研究路径合法值（唯一判定点）────────────────────────────────────
# ⚠️ **creation = 创作研究 / insight = 用户与内容洞察**
# ⚠️ 路径在**会话创建时**固化，创建后**不可变**（`patch_session` 白名单不含它）。
RESEARCH_PATHS = ("creation", "insight")
DEFAULT_RESEARCH_PATH = "creation"


def normalize_research_path(value: Optional[str]) -> str:
    """把外部传入的研究路径归一化为合法值。

    - `None` / 空串 ⇒ 缺省 `"creation"`（旧调用方不传也正常）。
    - 非法值 ⇒ **抛 ValueError**（不得静默落盘一个坏值）。

    ⚠️ 唯一判定点 —— 别处不要另写一份路径合法性判断。
    """
    key = str(value or "").strip().lower()
    if not key:
        return DEFAULT_RESEARCH_PATH
    if key not in RESEARCH_PATHS:
        raise ValueError(
            f"invalid research_path: {value!r} (expected one of {RESEARCH_PATHS})"
        )
    return key


def create_session(
    *,
    user_goal_raw: str = "",
    account_id: Optional[str] = None,
    research_path: Optional[str] = None,
) -> Dict[str, Any]:
    sid = new_session_id()
    now = _utc_now()
    record: Dict[str, Any] = {
        "research_session_id": sid,
        "user_goal_raw": (user_goal_raw or "").strip(),
        # ⚠️ 路径**创建时固化**（默认值 "creation" ⇒ 旧调用方零改动）
        "research_path": normalize_research_path(research_path),
        "research_brief": None,
        "stage": "created",
        "run_ids": [],
        "active_run_id": None,
        "material_refs": {"run_id": None, "run_ids": [], "note_ids": [], "notes": []},
        "opportunity_preview_id": None,
        "selected_opportunity": None,
        "intent_pack": None,
        "open_questions": [],
        "limitations": [],
        "messages": [],
        "crawl_preview": None,
        "account_id": account_id,
        # S8 批次 2：授权与任务身份（初始为空 —— **没有**授权就是没有授权）
        "research_authorization": None,
        "research_task_id": None,
        # 与 Direct 任务级授权对齐；缺省允许虚构、真实经历为空
        "allow_fictional_experience": True,
        "creator_experience": "",
        "created_at": now,
        "updated_at": now,
    }
    if record["user_goal_raw"]:
        record["messages"].append(
            {
                "role": "user",
                "content": record["user_goal_raw"],
                "kind": "chat",
                "at": now,
                "run_id": None,
                "action": None,
                "ref_id": None,
            }
        )
    with _get_session_lock(sid):
        atomic_write_json(session_path(sid), record)
    return record


def load_session(session_id: str) -> Optional[Dict[str, Any]]:
    if not is_valid_session_id(session_id):
        return None
    path = session_path(session_id)
    if not path.exists():
        return None
    with _get_session_lock(session_id):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None


def delete_session(session_id: str) -> Dict[str, Any]:
    """删除会话 JSON；调用方应先取消关联采集。返回被删记录快照。"""
    if not is_valid_session_id(session_id):
        raise ValueError("invalid research_session_id")
    with _get_session_lock(session_id):
        record = _load_session_unlocked(session_id)
        if record is None:
            raise FileNotFoundError(f"research session not found: {session_id}")
        path = session_path(session_id)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return record


def save_session(record: Dict[str, Any]) -> Path:
    sid = record["research_session_id"]
    record["updated_at"] = _utc_now()
    path = session_path(sid)
    # 调用方若已持锁（append/patch），RLock 可重入；裸 save 也会单独加锁
    with _get_session_lock(sid):
        atomic_write_json(path, record)
    return path


# ── 消息去重（短窗口 · 同内容 · 同 action）─────────────────────────────
#
# ⚠️ **为什么要去重**（S8 批次 4.5 · 2026-12-01 走查发现）：
#   任何重复触发（双击、网络重试、页面自动恢复）都会让**同一条消息写多遍**，
#   聊天流里堆满重复内容。
#   实证：走查 session `a1b2c3d4e5f60718` 每刷新一次页面就 +1 条
#   `first_round_no_synthesis`（前端已另行修复，但后端这层兜底仍需要）。
#
# ⚠️ **口径必须窄**（防止误伤合法重复）：
#
# | 条件 | 取值 | 理由 |
# |---|---|---|
# | **时间窗口** | **60 秒内** | 真实数据里重复消息的间隔：5 秒（重复写入）~ 3 小时（**合法**重复，如用户两次「结束研究」）⇒ 窗口必须窄 |
# | **内容** | 逐字相同 | 内容不同 ⇒ 一律保留 |
# | **action** | 相同 | 不同 action 的同内容是不同语义 ⇒ 保留 |
# | **role** | **非 user** | ⚠️ 用户**发两遍同一句话**是合法的（误触/重试）⇒ **绝不**去重用户消息 |
# | **范围** | 只看**最后一条** | 只挡「紧邻重复」；中间隔了别的消息 ⇒ 视为不同事件，保留 |
#
# ⚠️ **不做永久去重**：用户真的想说两遍同样的话，要能发出去。
DEDUP_WINDOW_SECONDS = 60


def _is_duplicate_message(
    messages: List[Dict[str, Any]],
    msg: Dict[str, Any],
) -> bool:
    """判断 `msg` 是否是 `messages` **最后一条**的短窗口重复。

    ⚠️ 只看最后一条 —— 中间隔了别的消息就不再是「紧邻重复」。
    ⚠️ `role == "user"` 一律**不去重**（用户重发是合法的）。
    """
    if not messages:
        return False
    if str(msg.get("role") or "") == "user":
        return False
    last = messages[-1]
    if not isinstance(last, dict):
        return False
    if str(last.get("role") or "") == "user":
        return False
    # ⚠️ 内容 / action 必须逐字相同
    if str(last.get("content") or "") != str(msg.get("content") or ""):
        return False
    if str(last.get("action") or "") != str(msg.get("action") or ""):
        return False
    # ⚠️ 时间窗口
    try:
        t1 = datetime.fromisoformat(str(last.get("at") or ""))
        t2 = datetime.fromisoformat(str(msg.get("at") or ""))
    except Exception:  # noqa: BLE001 —— 时间戳坏了 ⇒ 不去重（保守）
        return False
    if t1.tzinfo is None:
        t1 = t1.replace(tzinfo=timezone.utc)
    if t2.tzinfo is None:
        t2 = t2.replace(tzinfo=timezone.utc)
    delta = abs((t2 - t1).total_seconds())
    return delta <= DEDUP_WINDOW_SECONDS


def append_message(session_id: str, message: Dict[str, Any]) -> Dict[str, Any]:
    """服务端安全追加一条消息（只读-改写整文件，不接受客户端 messages 整表）。

    ⚠️ **短窗口去重**（S8 批次 4.5 · 2026-12-01）：
    非用户消息若与**最后一条**在 60 秒内内容/action 完全相同 ⇒ **不重复追加**。
    口径见 `_is_duplicate_message` 的说明表。
    """
    with _get_session_lock(session_id):
        record = _load_session_unlocked(session_id)
        if record is None:
            raise FileNotFoundError(f"research session not found: {session_id}")
        msg = dict(message or {})
        if not msg.get("at"):
            msg["at"] = _utc_now()
        msg.setdefault("run_id", None)
        msg.setdefault("action", None)
        msg.setdefault("ref_id", None)
        messages = list(record.get("messages") or [])
        if _is_duplicate_message(messages, msg):
            # ⚠️ 去重时**不改** `updated_at` 之外的内容；返回未变的 record
            return record
        messages.append(msg)
        record["messages"] = messages
        record["updated_at"] = _utc_now()
        atomic_write_json(session_path(session_id), record)
        return record


def _load_session_unlocked(session_id: str) -> Optional[Dict[str, Any]]:
    if not is_valid_session_id(session_id):
        return None
    path = session_path(session_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def patch_session(session_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
    with _get_session_lock(session_id):
        record = _load_session_unlocked(session_id)
        if record is None:
            raise FileNotFoundError(f"research session not found: {session_id}")

        # 禁止整表覆盖 messages
        patch = dict(patch or {})
        patch.pop("messages", None)

        # ── 模块 C · P4：**跨路径写入守卫**（第二道防线）────────────────────
        # ⚠️ **为什么需要**：洞察路径**没有**「创作方向」「选材」「研究结论取舍」
        #    这三件事 —— 洞察报告是**整体交付**，不存在逐条确认/排除。
        # ⇒ 洞察会话写这些字段**一律被忽略**（不报错，保持 patch 的宽容语义）。
        # ⇒ 这补上了阶段 3 的一处真实缺口：当时只给 `exploration_report` 加了
        #    路径守卫，`intent_pack` / `selected_opportunity` /
        #    `research_findings_selection` **没有** ⇒ 任何旁路调用都能把
        #    创作字段写进洞察会话 ⇒ 破坏跨路径隔离。
        #
        # ⚠️ **必须放在所有赋值之前** —— 否则守卫形同虚设。
        _is_insight = (
            str(record.get("research_path") or "creation").strip().lower() == "insight"
        )
        if _is_insight:
            # ⛔ 创作专属字段：洞察路径**不得**写（忽略，不报错）。
            for _forbidden in (
                "intent_pack",
                "selected_opportunity",
                "research_findings_selection",
                "research_supplement",
                "research_supplement_rounds",
                "research_authorization",
                "research_task_id",
                "direction_candidates",
            ):
                patch.pop(_forbidden, None)
        else:
            # ⛔ 洞察专属字段：创作路径**不得**写。
            patch.pop("insight_supplement", None)

        if "user_goal_raw" in patch and patch["user_goal_raw"] is not None:
            record["user_goal_raw"] = str(patch["user_goal_raw"]).strip()
        if "research_brief" in patch:
            record["research_brief"] = patch["research_brief"]
        if "stage" in patch and patch["stage"] is not None:
            record["stage"] = patch["stage"]
        if "append_run_id" in patch and patch["append_run_id"]:
            rid = str(patch["append_run_id"]).strip()
            runs: List[str] = list(record.get("run_ids") or [])
            if rid and rid not in runs:
                runs.append(rid)
            record["run_ids"] = runs
            record["active_run_id"] = rid
        # 放在 append_run_id 之后：同步完成时可显式 active_run_id=None 清掉活动游标
        if "active_run_id" in patch:
            record["active_run_id"] = patch["active_run_id"]
        if "material_refs" in patch and patch["material_refs"] is not None:
            record["material_refs"] = patch["material_refs"]
        if "opportunity_preview_id" in patch:
            record["opportunity_preview_id"] = patch["opportunity_preview_id"]
        if "selected_opportunity" in patch:
            record["selected_opportunity"] = patch["selected_opportunity"]
        if "intent_pack" in patch:
            record["intent_pack"] = patch["intent_pack"]
        # ── S8 批次 4.5 · M2-e：结构化方向候选（可点卡片的落盘数据）─────
        # ⚠️ 点选时**只读这里**（不重跑 LLM）。
        if "direction_candidates" in patch and patch["direction_candidates"] is not None:
            record["direction_candidates"] = list(patch["direction_candidates"])
        if "open_questions" in patch and patch["open_questions"] is not None:
            record["open_questions"] = list(patch["open_questions"])
        if "limitations" in patch and patch["limitations"] is not None:
            record["limitations"] = list(patch["limitations"])
        if "account_id" in patch:
            record["account_id"] = patch["account_id"]
        if "allow_fictional_experience" in patch and patch["allow_fictional_experience"] is not None:
            from app.services.creator_experience_utils import (
                coerce_allow_fictional_experience,
            )

            record["allow_fictional_experience"] = coerce_allow_fictional_experience(
                patch["allow_fictional_experience"], default=True
            )
        if "creator_experience" in patch and patch["creator_experience"] is not None:
            record["creator_experience"] = str(patch["creator_experience"] or "").strip()
        if patch.get("clear_crawl_preview"):
            record["crawl_preview"] = None
        elif "crawl_preview" in patch:
            record["crawl_preview"] = patch["crawl_preview"]
        # 阶段 2：外部事实研究（可选字段；旧 session 缺省兼容）
        if "external_research_assessment" in patch:
            record["external_research_assessment"] = patch["external_research_assessment"]
        if "external_fact_block" in patch:
            record["external_fact_block"] = patch["external_fact_block"]
        if "external_research_status" in patch:
            record["external_research_status"] = patch["external_research_status"]
        if "external_research_updated_at" in patch:
            record["external_research_updated_at"] = patch["external_research_updated_at"]
        if "external_research_context_fingerprint" in patch:
            record["external_research_context_fingerprint"] = patch[
                "external_research_context_fingerprint"
            ]
        # 阶段 6 A6-9：选题研究结果（研究发现 + 证据 + 计数 + 范围/局限披露）。
        # 显式 None 允许清空（用户重跑研究时覆盖旧结果）。
        if "research_topics" in patch:
            record["research_topics"] = patch["research_topics"]
        # ── 报告归属 Run（一个会话只生成一份新报告）────────────────────────
        # ⚠️ 只有洞察会话可写。
        # ⚠️ 写入即固定：这是之后读取报告的唯一依据，不再扫描目录。
        if "report_run_id" in patch:
            _path = str(record.get("research_path") or "creation").strip().lower()
            if _path == "insight":
                record["report_run_id"] = patch["report_run_id"]
        # ── 模块 C · P4：**洞察补采建议（独立字段）**────────────────────────
        # ⚠️ 与创作路径的 `research_supplement` **不是同一件事**：
        #    创作的补采是为「写稿弹药」，洞察的补采是为「把领域理解补深」。
        # ⇒ 独立字段 ⇒ 洞察会话**绝不**占用创作路径的补采语义。
        # ⚠️ 只有洞察会话能写它（创作会话的写入被忽略，保持 patch 的宽容语义）。
        if "insight_supplement" in patch:
            _path = str(record.get("research_path") or "creation").strip().lower()
            if _path == "insight":
                record["insight_supplement"] = patch["insight_supplement"]
        # ── S8 批次 4.5 · M2-a：第二轮定向研究完成标记 ────────────────────
        # ⚠️ 显式 None 允许清空（换方向 / 启动新一轮研究 ⇒ 旧标记失效）。
        # ⚠️ 绑定当前任务 + 当前方向（见 `creation_commit` 模块）。
        if DEEP_DIVE_FIELD in patch:
            record[DEEP_DIVE_FIELD] = patch[DEEP_DIVE_FIELD]
        # ── S8 批次 4.5 · M2-g：「本会话处在第一轮」标记 ──────────────────
        # ⚠️ 第一轮摸底采集完成时写 True；进入第二轮时写 False。
        # ⚠️ 守卫（`creation_commit.is_first_round`）**只读这个字段**。
        if FIRST_ROUND_FIELD in patch:
            record[FIRST_ROUND_FIELD] = bool(patch[FIRST_ROUND_FIELD])
        # S4：本次研究结果的**输入指纹**（brief 需求 + material_mode + note_ids）。
        # 用于判定旧结果是否仍对应当前输入 ——
        # 输入变了（补材料 / 改需求）→ 指纹不同 → 允许重新综合；
        # 输入没变 → 复用旧结果，不重复消耗 LLM。
        if "research_topics_input_fingerprint" in patch:
            new_fp = patch["research_topics_input_fingerprint"]
            old_fp = record.get("research_topics_input_fingerprint")
            record["research_topics_input_fingerprint"] = new_fp
            # 🔒 S5-C3：指纹变化 ⇒ **物理清空**用户选择。
            #    用户确认的是「当时那份研究结果」—— 输入变了，
            #    旧确认不得继续生效，**也不得**在输入日后恢复原样时复活。
            #    ⚠️ 与新指纹在**同一次** Session 更新中完成（原子）。
            if old_fp is not None and str(old_fp) != str(new_fp or ""):
                record["research_findings_selection"] = None
        # S8 批次 2：产出该结果的任务身份。
        # ⚠️ 用途：区分「同一任务的重复提交」（可复用旧结果）
        #         与「用户重新授权相同主题」（必须真正重新研究）。
        if "research_topics_task_id" in patch:
            record["research_topics_task_id"] = patch["research_topics_task_id"]
        # ── S8 批次 3：补充研究闭环（补采）────────────────────────────────
        # 待确认的补采建议（含**版本关联**：这组关键词对应哪一版研究结果）。
        if "research_supplement" in patch:
            record["research_supplement"] = patch["research_supplement"]
        # 本任务已完成了几轮用户确认的补采（**单轮上限**的判定依据）。
        if "research_supplement_rounds" in patch:
            record["research_supplement_rounds"] = patch["research_supplement_rounds"]
        # ── S8 批次 4：出口①「结束研究」────────────────────────────────────
        # ⚠️ **轻量**标记：只表达「用户明确结束了本轮研究」这一个动作。
        # ⚠️ **不新增 stage**（计划 §7.1）—— 它不是研究状态，是**用户操作**的留痕。
        # ⚠️ **不改变**任何研究结果 / Findings / 材料。
        # ⚠️ 传 `None` ⇒ **清除**标记（用户重新打开会话继续研究）。
        if "research_closed_at" in patch:
            record["research_closed_at"] = patch["research_closed_at"]
        # ⚠️ **结果版本变化 ⇒ 旧补采建议失效**（M6 / P1）。
        #    用户确认的是「当时那份研究结果」—— 结果换了，
        #    旧建议里的关键词就不再对应当前结果，**不得**继续展示或执行。
        if "research_topics_result_version" in patch:
            new_ver = patch["research_topics_result_version"]
            old_ver = record.get("research_topics_result_version")
            record["research_topics_result_version"] = new_ver
            # 🔒 S6：版本值变化 ⇒ **物理清空**用户选择。
            #    ⚠️ 条件是「存在旧选择 **且** 版本值不同」——
            #       `old_ver is not None` 是**错的**：首次生成版本（None → V1）
            #       也必须清空历史 Session 遗留的旧选择。
            #    同版本（复用同一结果）→ 不清空。
            #    ⚠️ 与新版本在**同一次** Session 更新中完成（原子）。
            if record.get("research_findings_selection") is not None and str(
                old_ver or ""
            ) != str(new_ver or ""):
                record["research_findings_selection"] = None
            # ⚠️ **S8 批次 3（M6 / P1）**：结果版本变化 ⇒ **旧补采建议失效**。
            #    用户确认的是「当时那份研究结果」——
            #    结果换了，旧建议的关键词就不再对应当前结果，
            #    **不得**继续作为当前建议展示或执行。
            #    ⚠️ 与新版本在**同一次** Session 更新中完成（原子）。
            if str(old_ver or "") != str(new_ver or ""):
                sup = record.get("research_supplement")
                if isinstance(sup, dict) and sup.get("status") == "pending":
                    record["research_supplement"] = {
                        **sup,
                        "status": "stale",
                        "stale_reason": "result_version_changed",
                    }
        # S5：用户对研究发现的选择（**只含 finding_id / status / note**）。
        # ⚠️ 与 `research_topics` 物理分离 —— 前端无法通过它修改模型生成内容。
        if "research_findings_selection" in patch:
            record["research_findings_selection"] = patch["research_findings_selection"]
        # ── S8 批次 2：用户授权 + 研究任务身份 ──────────────────────────
        # ⚠️ 这两个字段**职责不同**，不得互相替代：
        #   · `research_authorization` = 「用户此刻授权我为这个任务采集/研究」
        #   · `research_task_id`      = 「这是同一次研究请求」（重试 ⇒ 同一任务）
        # ⚠️ **不得**用 `research_topics_input_fingerprint` 代替任务身份 ——
        #    用户重新授权相同主题时指纹相同，但那是**新任务**。
        if AUTH_FIELD in patch:
            record[AUTH_FIELD] = patch[AUTH_FIELD]
        if TASK_ID_FIELD in patch:
            record[TASK_ID_FIELD] = patch[TASK_ID_FIELD]
        if "append_message" in patch and patch["append_message"]:
            msg = dict(patch["append_message"])
            if not msg.get("at"):
                msg["at"] = _utc_now()
            msg.setdefault("run_id", None)
            msg.setdefault("action", None)
            msg.setdefault("ref_id", None)
            messages = list(record.get("messages") or [])
            messages.append(msg)
            record["messages"] = messages

        record["updated_at"] = _utc_now()
        atomic_write_json(session_path(session_id), record)
        return record


def update_session_if(
    session_id: str,
    patch: Dict[str, Any],
    validator: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
) -> Dict[str, Any]:
    """**校验 + 写入原子化**：校验通过才写，校验失败则**完全不写**。

    ## 为什么需要

    「先读出来校验，再另行写入」存在 TOCTOU 竞态：
    Session 可能在读与写之间被并发修改，导致基于**过期快照**的校验通过。

    本函数把校验放进**同一把 per-session 锁**内：
    锁内加载 → 校验（抛错即中止）→ 写入。
    校验与写入之间不存在任何可插入的窗口。

    ## 实现说明

    `_get_session_lock` 返回的是 **RLock（可重入）**，
    因此在本函数已持有该锁的情况下调用 `patch_session` 是安全的 ——
    它会重新进入同一把锁，而**其他线程**在整段期间都无法插入。

    ## 参数

    - `validator`：接收**刚加载的 record**；返回即视为通过；
      抛出异常则**不写任何东西**（原 Session 保持不变）。
    - `validator` **可以返回 dict** —— 此时用它**覆盖** `patch`。
      这让「需要基于锁内最新状态构造写入值」的场景也能保持原子性
      （否则构造 payload 时读到的还是旧快照）。
    """
    with _get_session_lock(session_id):
        record = _load_session_unlocked(session_id)
        if record is None:
            raise FileNotFoundError(f"research session not found: {session_id}")

        # ⚠️ 校验在锁内进行 —— 抛错则**不执行任何写入**
        override = validator(record)
        final_patch = override if isinstance(override, dict) else patch

        # RLock 可重入 → 仍在同一把锁内，其他线程无法插入
        return patch_session(session_id, final_patch)


def has_material_notes(record: Optional[Dict[str, Any]]) -> bool:
    refs = (record or {}).get("material_refs") or {}
    if refs.get("note_ids"):
        return True
    if refs.get("run_id") or (refs.get("run_ids") or []):
        return True
    return False


def heal_patch_for_session(record: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """有摸底材料时，把误退回的 brief_ready / 残留 crawl_preview 拉回研讨态。

    ## ⚠️ 模块 C · P4 · A0：洞察路径**完全不受**本修复逻辑影响

    本函数的分支依据**全部是创作语义**（`intent_pack.allow_write_with_samples`
    / `confirmed_title` / `confirmed_angle`）⇒ 洞察会话这些字段**永远为空**。

    若不跳过，后果（实测）：
    - `brief_ready` 被冲成 `sample_ready`（创作"研讨态"）
    - 残留 `crawl_preview` 被清空（误伤洞察的"开始探索"按钮）
    - `evidence_ready` **永远达不到** —— 一旦被改成 `sample_ready`
      （不在下面的生效列表里）就**永久卡死**

    ⇒ 洞察路径直接 `return {}`（洞察有自己的阶段语义，无需创作式修复）。
    ⚠️ **创作路径行为完全不变**（本分支只在 `research_path == "insight"` 时命中）。
    """
    rec = record or {}
    # ⚠️ 模块 C · P4 · A0：洞察路径跳过创作式 heal（见上方说明）。
    _path = str(rec.get("research_path") or "creation").strip().lower() or "creation"
    if _path == "insight":
        return {}
    if not has_material_notes(rec):
        return {}
    stage = str(rec.get("stage") or "")
    if stage == "running":
        return {}
    patch: Dict[str, Any] = {}
    pack = rec.get("intent_pack") if isinstance(rec.get("intent_pack"), dict) else {}
    if stage in ("brief_ready", "clarifying", "materials_ready", "opportunities", "created"):
        if pack.get("allow_write_with_samples"):
            patch["stage"] = "evidence_ready"
        elif pack.get("ready_for_targeted_crawl") or pack.get("confirmed_title") or pack.get("confirmed_angle"):
            patch["stage"] = "intent_ready"
        else:
            patch["stage"] = "sample_ready"
    if rec.get("crawl_preview"):
        patch["clear_crawl_preview"] = True
    return patch
