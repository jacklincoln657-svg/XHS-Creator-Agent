"""材料选择（写稿选材）—— **只改标记，不动研究集合**。

> 归属：S8 工作包 B（选题研究页面可用性 · 材料选择安全）
> 依据：`S8_AB_IMPLEMENTATION_PLAN.md` §一

## 这个服务解决什么

用户在小红书研究页面上用**复选框**勾选「哪些材料交给写稿助手」。
前端**不应**承担「回传完整 `material_refs`」的责任 ——
`session_store.patch_session` 对 `material_refs` 是**整体替换**（`session_store.py:234-235`），
前端漏传 `note_ids` / `run_ids` 就会**清空研究材料集合** ⇒ 指纹变化 ⇒ 结果 stale ⇒ 后续 409。

⇒ 本服务提供**专用入口**：前端只提交 `selected_note_ids`，
后端在**同一把 Session 锁内**完成「读 → 校验 → 构造 → 原子写」。

## 语义边界（**与研究身份严格分离**）

| 字段 | 语义 | 本服务可否改动 |
|---|---|---|
| `material_refs.note_ids` | **当前研究材料集合**（研究身份的组成部分） | ❌ **永不** |
| `material_refs.run_id` / `run_ids` | 采集轮次引用 | ❌ **永不** |
| `material_refs.notes[].selected_for_writing` | **写稿选材标记** | ✅ **只改这个** |

## 三条硬保证

1. **锁内完整操作** —— 读取、校验、构造、写回全在 per-session `RLock` 内完成
   （复用 `session_store.update_session_if`），杜绝「先读 → 锁外改 → 整体覆盖」的 TOCTOU。
2. **非法 ID 零写入** —— 提交的 ID 不属于当前 `material_refs.note_ids` 时
   **抛错且不写任何东西**（不落消息、不更新 `updated_at`、不改任何字段）。
3. **不新增材料** —— 借「选择」操作把「历史 Finding 证据来源」写进当前研究集合，
   属于**改变研究身份**，必须拒绝。

## ⚠️ 与 `material_chat_service.apply_kept_notes_to_refs` 的区别

| 函数 | 语义 | 能否取消勾选 |
|---|---|---|
| `apply_kept_notes_to_refs` | **追加**选中（只设 `True`） | ❌ 不能 |
| 本服务 | **设置**选中集合 | ✅ 能（`selected_for_writing = nid in selected`） |

本服务复用 `handoff_store.merge_selected_flags_into_refs`（后者是「设置」语义）。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List, Optional

from app.services.research import session_store
from app.services.research.handoff_store import merge_selected_flags_into_refs
from app.services.research.material_limits import MAX_WRITING_MATERIALS
from app.services.research.session_store import update_session_if

logger = logging.getLogger(__name__)

#: 业务错误码（**不**用 HTTP 状态码表达，便于前端按业务语义分支）
ERR_UNKNOWN_NOTE_ID = "unknown_note_id"
ERR_SESSION_NOT_FOUND = "session_not_found"
#: ⚠️ 阶段三：勾选数量超过上限（**不静默截断** —— 明确报错，让用户自己取消部分）。
ERR_TOO_MANY_SELECTED = "too_many_selected"


class MaterialSelectionError(ValueError):
    """材料选择失败。

    - `code`：机器可读的业务错误码（如 `unknown_note_id`）
    - `detail`：**等于 `code`**（路由按它映射 HTTP 状态码；前端按它分支）
    - `message`：人类可读的说明（**不**参与机器判断）
    - `unknown_ids`：不在研究材料集合内的 ID 列表
    - `limit`：数量上限（仅 `too_many_selected` 时有值）
    - `requested_count`：本次请求的勾选数（仅 `too_many_selected` 时有值）
    """

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        unknown_ids: Optional[List[str]] = None,
        limit: Optional[int] = None,
        requested_count: Optional[int] = None,
    ):
        super().__init__(code)
        self.code = code
        self.detail = code
        self.message = message or code
        self.unknown_ids = list(unknown_ids or [])
        self.limit = limit
        self.requested_count = requested_count


def _clean_ids(ids: Optional[Iterable[Any]]) -> List[str]:
    """去空 + 去重保序。"""
    out: List[str] = []
    seen = set()
    for raw in ids or []:
        nid = str(raw or "").strip()
        if nid and nid not in seen:
            seen.add(nid)
            out.append(nid)
    return out


def _material_note_ids(record: Dict[str, Any]) -> List[str]:
    """当前 Session 的**研究材料集合**（严格口径）。

    ⚠️ 只认 `material_refs.note_ids`。
    **不**把 `research_topics.note_ids_used`（历史 Finding 证据来源）并进来 ——
    否则「借选择操作添加新材料」就成立了（违反保证 3）。
    """
    refs = record.get("material_refs")
    refs = refs if isinstance(refs, dict) else {}
    return _clean_ids(refs.get("note_ids") or [])


def update_material_selection(
    session_id: str,
    selected_note_ids: Optional[Iterable[Any]],
) -> Dict[str, Any]:
    """设置本次写稿选材集合。

    ## 参数

    - `selected_note_ids`：用户勾选的材料 ID 集合。
      **允许空列表**（= 全部取消勾选）—— 这是一个**合法状态**，
      「至少保留一篇」是**写稿交接**的前置要求，不是**选择操作**的要求。

    ## 返回

    ```python
    {
        "selected_note_ids": [...],   # 实际生效的选中集合（去重保序）
        "selected_count": 5,
        "total_count": 20,            # 当前研究材料总数
    }
    ```

    ⚠️ **不返回研究指纹** —— 指纹是内部实现信息，前端不需要它。
    「选择操作不改变研究身份」由**测试**用
    `research_topics_service.compute_current_input_fingerprint()` 验证，不由接口暴露。

    ## 异常

    `MaterialSelectionError`：
    - `session_not_found` —— Session 不存在
    - `unknown_note_id` —— 提交的 ID 不属于当前 `material_refs.note_ids`
      （**此时 Session 零写入**）
    - `too_many_selected` —— 勾选数量超过 `MAX_WRITING_MATERIALS`（=20）
      （**此时 Session 零写入**；**不静默截断**）
    """
    requested = _clean_ids(selected_note_ids)

    def _validator(record: Dict[str, Any]) -> Dict[str, Any]:
        # ── 锁内读 ────────────────────────────────────────────────
        refs = record.get("material_refs")
        refs = refs if isinstance(refs, dict) else {}
        allowed = _material_note_ids(record)

        # ── 锁内校验（保证 2 + 3）────────────────────────────────
        unknown = [nid for nid in requested if nid not in set(allowed)]
        if unknown:
            # ⚠️ 抛错 ⇒ `update_session_if` **不执行任何写入**
            raise MaterialSelectionError(
                ERR_UNKNOWN_NOTE_ID,
                f"以下材料不属于当前研究材料集合：{', '.join(unknown[:5])}",
                unknown_ids=unknown,
            )
        # ⚠️ 阶段三：**数量硬闸**（后端权威）。
        #   前端已拦（`MAX_WRITING_MATERIALS`），但前端可绕过 ⇒ 后端必须自己拦。
        #   ⚠️ **不静默截断** —— 明确报错，让用户自己取消部分后再提交。
        #   ⚠️ 校验放在**锁内**、写入之前 ⇒ 超限时 Session **零写入**。
        if len(requested) > MAX_WRITING_MATERIALS:
            raise MaterialSelectionError(
                ERR_TOO_MANY_SELECTED,
                f"最多保留 {MAX_WRITING_MATERIALS} 篇材料"
                f"（本次提交 {len(requested)} 篇），请先取消部分再提交",
                limit=MAX_WRITING_MATERIALS,
                requested_count=len(requested),
            )
        # ── 锁内构造（保证 3：只改标记）────────────────────────────
        # `merge_selected_flags_into_refs` 是「设置」语义：
        # `selected_for_writing = nid in selected` ⇒ **能取消勾选**；
        # 且 `note_ids` / `run_id` / `run_ids` 原样保留。
        new_refs = merge_selected_flags_into_refs(refs, requested)

        return {"material_refs": new_refs}

    try:
        update_session_if(session_id, {}, _validator)
    except FileNotFoundError as exc:
        raise MaterialSelectionError(
            ERR_SESSION_NOT_FOUND, "研究会话不存在"
        ) from exc

    # ── 写后读取（用于响应体；写已原子完成）────────────────────────
    record = session_store.load_session(session_id) or {}
    final_selected = _clean_ids(
        [
            n.get("note_id")
            for n in ((record.get("material_refs") or {}).get("notes") or [])
            if isinstance(n, dict) and n.get("selected_for_writing")
        ]
    )
    total = len(_material_note_ids(record))
    return {
        "selected_note_ids": final_selected,
        "selected_count": len(final_selected),
        "total_count": total,
    }
