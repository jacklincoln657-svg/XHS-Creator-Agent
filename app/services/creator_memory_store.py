"""CreatorMemory 落盘存储（独立 store，按账号隔离）。

落盘位置：data/raw/creator_memory/{owner_account_key}/entries/{memory_id}.json

隔离约定
--------
1. 目录名 = `owner_account_key`。
   - `own_{24位十六进制}`：真实自有账号（规则**不变**）。
   - `sim_{sim_creator_id}`：内部模拟创作者身份（独立命名空间）。
2. `owner_account_key` **只能**由 `build_owner_account_key()` 从
   **可信 Dataset** 追溯生成；本模块不接受调用方直接声明的键。
3. `build_owner_account_key()` **先严格校验格式再生成**：
   - `account_role != "own" and account_role != "simulated"` → 空串
     （demo / external 一律拒绝）
   - own 分支：`account_user_id` 不匹配 24 位十六进制 → 空串
   - simulated 分支：`account_user_id` 不匹配 `sim_*` 格式 → 空串
   - **不做有损替换、不做截断** —— 格式已保证唯一，不会产生目录名碰撞。
4. 写入时二次校验：条目内 `owner_account_key` 必须与目标目录一致。
5. 读取时二次校验：条目内 `owner_account_key` 必须与请求的键一致，
   否则视为越权，返回 None。
6. **前缀与角色必须交叉一致**：`own_*` 键只接受 `account_role="own"`，
   `sim_*` 键只接受 `account_role="simulated"`。交叉即拒 —— 这是模拟身份
   与真实身份之间最重要的一道隔离闸门。
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.models.creator_memory import CreatorMemoryEntry
from app.services.research.run_store import atomic_write_json

MEMORY_ROOT = Path("data/raw/creator_memory")

# 小红书 user id 格式：24 位小写十六进制
# 严格校验（不做有损替换/截断）—— 格式通过即唯一，不会产生目录名碰撞。
_OWN_UID_RE = re.compile(r"^[0-9a-f]{24}$")

# 账号键格式：own_{24位十六进制}
_OWNER_KEY_RE = re.compile(r"^own_[0-9a-f]{24}$")

# 模拟创作者键格式：sim_{sim_creator_id}
# sim_creator_id 规则：小写字母/数字开头，其余为小写字母/数字/下划线/连字符，
# 总长 3–60 字符。**不含** 24 位十六进制约束（那属于 own 命名空间）。
_SIM_KEY_RE = re.compile(r"^sim_[a-z0-9][a-z0-9_-]{2,59}$")

# 记忆 id 格式：mem_ + 12 位十六进制
_MEMORY_ID_RE = re.compile(r"^mem_[0-9a-f]{12}$")


class CreatorMemoryError(ValueError):
    """CreatorMemory 存储层错误（账号隔离 / 键非法等）。"""


def new_memory_id() -> str:
    return "mem_" + uuid.uuid4().hex[:12]


def build_owner_account_key(account_user_id: str, account_role: str) -> str:
    """从可信 Dataset 的账号身份生成 owner_account_key。

    **先校验后生成**：任何不合规输入都返回空串（表示「不得进入长期记忆」）。
    绝不做有损替换或截断，避免不同原始 id 被映射到同一目录。

    - `own`：**规则不变** —— 24 位小写十六进制 UID → `own_{uid}`。
    - `simulated`：模拟身份 UID 必须是 `sim_*` 形式 → 原样返回。
    - 其他角色（demo_account / external_public / 空）→ 空串。
    """
    role = (account_role or "").strip()

    if role == "own":
        uid = (account_user_id or "").strip().lower()
        if not _OWN_UID_RE.fullmatch(uid):
            return ""
        return f"own_{uid}"

    if role == "simulated":
        # 模拟身份：account_user_id 本身就是 sim_* 键（= sim_{sim_creator_id}），
        # 不做二次加前缀 —— 避免出现 sim_sim_* 这种重复前缀。
        #
        # **不做大小写折叠**：键必须在 YAML 绑定与 Dataset 之间**逐字节一致**，
        # 否则会出现「一边认、一边不认」的静默隔离漏洞。
        uid = (account_user_id or "").strip()
        if not _SIM_KEY_RE.fullmatch(uid):
            return ""
        return uid

    return ""


def is_valid_owner_account_key(key: str) -> bool:
    """校验 owner_account_key 格式（用于读取路径的二次校验）。

    接受两种命名空间：`own_{24位十六进制}`（真实自有账号）
    与 `sim_{sim_creator_id}`（内部模拟身份）。
    """
    k = (key or "").strip()
    return bool(_OWNER_KEY_RE.fullmatch(k) or _SIM_KEY_RE.fullmatch(k))


def is_simulated_owner_key(key: str) -> bool:
    """该键是否属于模拟身份命名空间（`sim_*`）。"""
    return bool(_SIM_KEY_RE.fullmatch((key or "").strip()))


def expected_role_for_key(key: str) -> str:
    """键所要求的 `account_role`；键非法返回空串。

    用于写入前的**交叉校验**：键前缀与条目角色必须一致。
    """
    k = (key or "").strip()
    if _OWNER_KEY_RE.fullmatch(k):
        return "own"
    if _SIM_KEY_RE.fullmatch(k):
        return "simulated"
    return ""


def account_dir(owner_account_key: str) -> Path:
    """返回账号目录；键非法直接抛错（不做静默兜底）。"""
    key = (owner_account_key or "").strip()
    if not is_valid_owner_account_key(key):
        raise CreatorMemoryError(f"非法 owner_account_key：{owner_account_key!r}")
    return MEMORY_ROOT / key


def entries_dir(owner_account_key: str) -> Path:
    return account_dir(owner_account_key) / "entries"


def entry_path(owner_account_key: str, memory_id: str) -> Path:
    mid = (memory_id or "").strip()
    if not _MEMORY_ID_RE.fullmatch(mid):
        raise CreatorMemoryError(f"非法 memory_id：{memory_id!r}")
    return entries_dir(owner_account_key) / f"{mid}.json"


def save_entry(
    owner_account_key: str,
    entry: CreatorMemoryEntry | Dict[str, Any],
) -> CreatorMemoryEntry:
    """写入一条经验。账号键非法或条目键不一致 → 抛错。"""
    if isinstance(entry, dict):
        rec = CreatorMemoryEntry.model_validate(entry)
    else:
        rec = entry
    key = (owner_account_key or "").strip()
    if not is_valid_owner_account_key(key):
        raise CreatorMemoryError(f"非法 owner_account_key：{owner_account_key!r}")
    if (rec.owner_account_key or "").strip() != key:
        raise CreatorMemoryError(
            "条目 owner_account_key 与目标目录不一致："
            f"{rec.owner_account_key!r} != {key!r}"
        )
    if not (rec.memory_id or "").strip():
        rec.memory_id = new_memory_id()
    if (rec.account_role or "own") not in ("own", "simulated"):
        raise CreatorMemoryError(
            f"只允许自有账号或模拟身份经验写入：account_role={rec.account_role!r}"
        )
    # 交叉校验：键前缀必须与条目 account_role 一致。
    # own_* 键 ↔ own 角色；sim_* 键 ↔ simulated 角色。交叉即拒。
    want_role = expected_role_for_key(key)
    if want_role and (rec.account_role or "own") != want_role:
        raise CreatorMemoryError(
            f"owner_account_key 前缀与 account_role 不一致："
            f"键 {key!r} 要求 account_role={want_role!r}，"
            f"实际 {rec.account_role!r}"
        )
    path = entry_path(key, rec.memory_id)
    atomic_write_json(path, rec.model_dump(mode="json"))
    return rec


def load_entry(
    owner_account_key: str,
    memory_id: str,
) -> Optional[CreatorMemoryEntry]:
    """读取一条经验；键非法、文件缺失、越权或解析失败 → None。"""
    key = (owner_account_key or "").strip()
    if not is_valid_owner_account_key(key):
        return None
    try:
        path = entry_path(key, memory_id)
    except CreatorMemoryError:
        return None
    if not path.is_file():
        return None
    try:
        rec = CreatorMemoryEntry.model_validate(
            json.loads(path.read_text(encoding="utf-8"))
        )
    except Exception:
        return None
    # 二次校验：条目内键必须与请求的账号一致（防越权 / 防手工改文件）
    if (rec.owner_account_key or "").strip() != key:
        return None
    # 三次校验：键前缀与条目角色必须一致（防手工改文件伪造身份）
    want_role = expected_role_for_key(key)
    if want_role and (rec.account_role or "own") != want_role:
        return None
    return rec


def list_entries(
    owner_account_key: str,
    *,
    status: Optional[str] = None,
    direction_id: str = "",
    limit: int = 200,
) -> List[CreatorMemoryEntry]:
    """列出某账号的经验（按更新时间倒序）。键非法 → 空列表。"""
    key = (owner_account_key or "").strip()
    if not is_valid_owner_account_key(key):
        return []
    base = entries_dir(key)
    if not base.is_dir():
        return []
    rows: List[CreatorMemoryEntry] = []
    try:
        files = list(base.glob("*.json"))
    except OSError:
        return []
    for p in files:
        if p.name.startswith("."):
            continue
        try:
            rec = CreatorMemoryEntry.model_validate(
                json.loads(p.read_text(encoding="utf-8"))
            )
        except Exception:
            continue
        if (rec.owner_account_key or "").strip() != key:
            continue
        want_role = expected_role_for_key(key)
        if want_role and (rec.account_role or "own") != want_role:
            continue
        if status and rec.status != status:
            continue
        if direction_id and direction_id not in (rec.direction_ids or []):
            continue
        rows.append(rec)
    rows.sort(key=lambda e: (e.updated_at or e.created_at or ""), reverse=True)
    return rows[: max(1, int(limit))]


def delete_entry(owner_account_key: str, memory_id: str) -> bool:
    """删除一条经验（用于测试清理）。"""
    key = (owner_account_key or "").strip()
    if not is_valid_owner_account_key(key):
        return False
    try:
        path = entry_path(key, memory_id)
    except CreatorMemoryError:
        return False
    try:
        path.unlink()
        return True
    except OSError:
        return False


def list_owner_keys() -> List[str]:
    """列出已有的账号键（管理页用）。"""
    if not MEMORY_ROOT.is_dir():
        return []
    out: List[str] = []
    try:
        for child in MEMORY_ROOT.iterdir():
            if child.is_dir() and is_valid_owner_account_key(child.name):
                out.append(child.name)
    except OSError:
        return []
    return sorted(out)


__all__ = [
    "MEMORY_ROOT",
    "CreatorMemoryError",
    "new_memory_id",
    "build_owner_account_key",
    "is_valid_owner_account_key",
    "is_simulated_owner_key",
    "expected_role_for_key",
    "account_dir",
    "entries_dir",
    "entry_path",
    "save_entry",
    "load_entry",
    "list_entries",
    "delete_entry",
    "list_owner_keys",
]
