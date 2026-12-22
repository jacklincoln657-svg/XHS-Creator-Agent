"""CreatorMemory 下游复用（**用户主动选择** → 注入 Writer / 选题研究）。

注入门槛（Stage 4 第一版统一规则）
--------------------------------
- `confirmed` + `assessed`     → 允许注入
- `confirmed` + `established` → 允许注入
- `provisional`               → **不注入**（只在管理页展示）
- `candidate` / `rejected` / `retired` → 禁止注入

用户主动选择（`use_creator_memory`）
----------------------------------
「按需读取」不等于「自动注入」。本模块要求**显式开启**：

- `use_creator_memory=False`（默认）→ **不读取、不注入**
- `use_creator_memory=True` 且未指定 `selected_memory_ids`
  → 按账号 + 主题 + 方向筛选
- 指定 `selected_memory_ids` → **只加载所选记忆**，并再次校验账号与方向

方向匹配
--------
- **方向级经验**：必须验证当前 `direction_id` 与经验适用方向匹配；
  当前方向未知（未传 direction_ids）→ **不注入**方向级经验。
- **账号级经验**：不受方向限制，仍走主题相关性匹配。

边界
----
1. **无 `owner_account_key` 绑定 → 绝不注入**（不读、不猜）。
2. 主题相关性沿用 `human_feedback_store.topics_related()` 的**保守口径**。
3. `limit` 只限制**本次注入的数量**，不影响底层存储条数。
4. 注入块措辞与 `format_history_feedback_block()` **分开**。
5. 措辞保持**建议性**，不得写成「必须 / 禁止」类硬指令。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from app.models.creator_memory import CreatorMemoryEntry, is_injectable

DEFAULT_LIMIT = 5


def _topic_blob(topic: str = "", subject: str = "", angle: str = "", goal: str = "") -> str:
    parts = [
        (topic or "").strip(),
        (subject or "").strip(),
        (angle or "").strip(),
        (goal or "").strip(),
    ]
    return " ".join(p for p in parts if p)


def load_injectable_memories(
    owner_account_key: str,
    *,
    topic: str = "",
    research_subject: str = "",
    content_angle: str = "",
    task_goal: str = "",
    direction_ids: Optional[Sequence[str]] = None,
    selected_memory_ids: Optional[Sequence[str]] = None,
    limit: int = DEFAULT_LIMIT,
) -> List[CreatorMemoryEntry]:
    """读取与当前任务相关、且**允许注入**的经验。

    无账号键 / 无主题信息 → 返回空列表（保守：不注入）。
    方向级经验在当前方向未知时不注入。
    """
    key = (owner_account_key or "").strip()
    if not key:
        return []

    blob = _topic_blob(topic, research_subject, content_angle, task_goal)
    if not blob.strip():
        # 无主题信息时不做相关性判断 → 保守不注入
        return []

    try:
        from app.services.human_feedback_store import topics_related
    except Exception:
        return []

    try:
        from app.services.creator_memory_store import list_entries

        entries = list_entries(key, limit=1000)
    except Exception:
        return []

    wanted_dirs = set(direction_ids or [])
    selected = set(selected_memory_ids or [])

    out: List[CreatorMemoryEntry] = []
    for e in entries:
        if not is_injectable(e):
            continue
        if selected:
            # 用户指定了具体记忆 → 只加载所选
            if e.memory_id not in selected:
                continue
        # 方向匹配：方向级经验需与当前方向相交；
        # 当前方向未知时，方向级经验不注入。
        if e.scope_level == "direction":
            if not wanted_dirs:
                continue
            if not (set(e.direction_ids or []) & wanted_dirs):
                continue
        if not selected and not topics_related(
            blob, e.scope_note or e.conclusion or ""
        ):
            continue
        out.append(e)
        if len(out) >= max(1, int(limit)):
            break
    return out


def _all_simulated(entries: Sequence[CreatorMemoryEntry]) -> bool:
    """这批经验是否**全部**来自模拟身份。

    键命名空间隔离保证同一账号下的条目角色一致，因此不会出现混合批次；
    保守起见：只要有一条不是 simulated，就按真实账号措辞处理。
    """
    if not entries:
        return False
    return all((e.account_role or "own") == "simulated" for e in entries)


def _simulated_note(entries: Sequence[CreatorMemoryEntry]) -> str:
    """模拟身份经验的标注行；非模拟身份返回空串。

    模拟身份的经验**不得**被读成「本人真实账号的经营结论」——
    注入块必须显式声明这一点。措辞与注入门槛、方向过滤逻辑无关，
    只是给同一批经验加上一句身份边界说明。
    """
    if not any((e.account_role or "own") == "simulated" for e in entries or []):
        return ""
    return (
        "【身份说明】本组经验来自**模拟创作者环境**"
        "（内容派生自公开原型账号，本账号为独立模拟身份）；"
        "仅可在模拟环境内参考，不代表本人真实账号的经营结论。"
    )


def format_memory_block(entries: Sequence[CreatorMemoryEntry]) -> str:
    """格式化为注入块；空则返回空串。"""
    if not entries:
        return ""
    # 模拟身份与真实账号**分行措辞**，避免模拟经验被读成「本人真实账号经验」。
    # 键命名空间隔离保证同一账号下的条目角色一致（own 或 simulated）。
    if _all_simulated(entries):
        lines = [
            "【我的创作经验】（模拟账号经人工确认的经验，仅在模拟环境内可参考）",
            "这些是已审核的**模拟环境**经验，可作为写法与取舍的参考；"
            "若与当前材料或本轮意图冲突，以当前材料与本轮意图为准。",
        ]
    else:
        lines = [
            "【我的创作经验】（本人账号经人工确认的经验，仅在适用范围内可参考）",
            "这些是已审核的账号经验，可作为写法与取舍的参考；"
            "若与当前材料或本轮意图冲突，以当前材料与本轮意图为准。",
        ]
    sim_note = _simulated_note(entries)
    if sim_note:
        lines.append(sim_note)
    for i, e in enumerate(entries, 1):
        bit = f"{i}. 经验：{(e.conclusion or '')[:120]}"
        if e.scope_note:
            bit += f"；适用范围：{e.scope_note[:80]}"
        if e.direction_names:
            bit += f"；方向：{'、'.join(e.direction_names[:4])}"
        bit += f"；强度：{e.assertion_level}"
        # 置信度（证据强度）与审核强度是两个维度，必须分开呈现，
        # 否则 Writer 会把「人工已确认」误读成「这条规律已被反复验证」。
        conf = (e.confidence or "").strip()
        if conf and conf != "unknown":
            bit += f"；置信度：{conf}"
        if e.limitations:
            # 有反例时，必须保住「反例」标记所在的句子 ——
            # 否则反例在渲染结果里消失，等于把边界信息丢了。
            keep = ("反例",) if e.counter_evidence else ()
            bit += f"；限制：{_render_limit(e.limitations[0], keep_markers=keep)}"
        # 反例：仅当**实际渲染出来的**限制文本没有表达反例时才补。
        # 判断对象是截断后的文本，不是原始字段——
        # 否则关键词可能落在截断窗口之外，导致该补的不补、不该补的重复补。
        if e.counter_evidence and not _rendered_limit_states_counter(_render_limit(e.limitations[0] if e.limitations else "")):
            bit += f"；反例：{(e.counter_evidence[0].excerpt or '')[:60]}"
        lines.append(bit)
    return "\n".join(lines)


# 限制文本的渲染上限。截断会切掉「反例如何影响置信度」这类关键尾巴
# （实测 need_2cdb1c7c2e 在 60 字处恰好切在「置信度应降低」之前），
# 因此放宽到 90 字，并按**句边界**截断，避免切在半句中间。
_LIMIT_RENDER_MAX = 90


def _render_limit(text: str, *, keep_markers: Sequence[str] = ()) -> str:
    """限制文本的渲染：超长时按句边界截断，尽量保住完整句子。

    句边界截断优先（分号/句号），实在没有才按字符硬切。

    `keep_markers`：必须保住的语义标记（如「反例」）。若这些标记所在的
    句子落在窗口之外，则**向后延伸**到该句结束 —— 否则会出现
    「反例在原始字段里，但渲染后看不见」的情况，导致反例信息丢失。
    """
    s = (text or "").strip()
    if len(s) <= _LIMIT_RENDER_MAX:
        return s
    head = s[:_LIMIT_RENDER_MAX]
    # 在窗口内找最后一个句边界
    cut = -1
    for sep in ("；", ";", "。", "."):
        pos = head.rfind(sep)
        if pos >= _LIMIT_RENDER_MAX // 2:
            cut = max(cut, pos)
    if cut >= 0:
        head = head[:cut]
    # 句边界截断可能把必须保住的标记切在外面 → 向后延伸到标记所在句末
    for marker in keep_markers or ():
        if marker not in s:
            continue
        idx = s.find(marker)
        if idx < len(head):
            continue  # 已在保留范围内
        # 延伸到该标记所在句末
        end = len(s)
        for sep in ("；", ";", "。", "."):
            p = s.find(sep, idx)
            if p >= 0:
                end = min(end, p)
        head = s[:end]
    return head.rstrip("；;。. ")


def _rendered_limit_states_counter(rendered_limit: str) -> bool:
    """判断**已渲染**的限制文本是否已经表达了反例。

    判据：出现「反例」标记，且其后还有实质内容（不只是提到这两个字）。
    以渲染后的文本为输入 —— 截断可能把反例描述切掉，
    此时必须另外补出反例摘要。
    """
    if "反例" not in rendered_limit:
        return False
    tail = rendered_limit.split("反例", 1)[1].strip("：: 、，,;；")
    # 「反例」之后还要有足够描述才算表达完整
    return len(tail) >= 8


def format_research_memory_block(entries: Sequence[CreatorMemoryEntry]) -> str:
    """**选题研究**专用的经验上下文块。

    与 Writer 的上下文块**分开构造**（不复制 Writer 措辞）：
    选题研究关心的是「这个账号此前验证过什么、边界在哪」，
    而 Writer 关心的是「这次怎么写」。
    """
    if not entries:
        return ""
    if _all_simulated(entries):
        lines = [
            "【账号既往经验（供选题判断参考）】",
            "以下是**模拟环境**中此前经审核的经验，可用于判断选题方向与素材取舍；"
            "不作为本次选题的既定结论，若与当前任务冲突以当前任务为准。",
        ]
    else:
        lines = [
            "【账号既往经验（供选题判断参考）】",
            "以下是本人账号此前经审核的经验，可用于判断选题方向与素材取舍；"
            "不作为本次选题的既定结论，若与当前任务冲突以当前任务为准。",
        ]
    sim_note = _simulated_note(entries)
    if sim_note:
        lines.append(sim_note)
    for i, e in enumerate(entries, 1):
        bit = f"{i}. 既往经验：{(e.conclusion or '')[:110]}"
        if e.scope_note:
            bit += f"；适用边界：{e.scope_note[:80]}"
        if e.direction_names:
            bit += f"；方向：{'、'.join(e.direction_names[:4])}"
        if e.limitations:
            bit += f"；限制：{e.limitations[0][:60]}"
        lines.append(bit)
    return "\n".join(lines)


def build_memory_context(
    account_id: str,
    *,
    use_creator_memory: bool = False,
    selected_memory_ids: Optional[Sequence[str]] = None,
    research_subject: str = "",
    content_angle: str = "",
    task_goal: str = "",
    direction_ids: Optional[Sequence[str]] = None,
    limit: int = DEFAULT_LIMIT,
) -> str:
    """Writer 入口：解析账号键 → 读取 → 格式化。

    - **未开启 `use_creator_memory` → 返回空串**（不读、不猜、不注入）。
    - 无 YAML 绑定 → 返回空串。
    """
    if not use_creator_memory:
        return ""
    aid = (account_id or "").strip()
    if not aid:
        return ""
    try:
        from app.services.creator_memory_account import (
            resolve_owner_account_key_from_yaml,
        )

        key = resolve_owner_account_key_from_yaml(aid)
    except Exception:
        return ""
    if not key:
        return ""
    try:
        entries = load_injectable_memories(
            key,
            research_subject=research_subject,
            content_angle=content_angle,
            task_goal=task_goal,
            direction_ids=direction_ids,
            selected_memory_ids=selected_memory_ids,
            limit=limit,
        )
    except Exception:
        return ""
    return format_memory_block(entries)


def build_research_memory_context(
    account_id: str,
    *,
    use_creator_memory: bool = False,
    selected_memory_ids: Optional[Sequence[str]] = None,
    research_subject: str = "",
    content_angle: str = "",
    task_goal: str = "",
    direction_ids: Optional[Sequence[str]] = None,
    limit: int = DEFAULT_LIMIT,
) -> str:
    """选题研究入口：与 Writer **分开构造**上下文块。"""
    if not use_creator_memory:
        return ""
    aid = (account_id or "").strip()
    if not aid:
        return ""
    try:
        from app.services.creator_memory_account import (
            resolve_owner_account_key_from_yaml,
        )

        key = resolve_owner_account_key_from_yaml(aid)
    except Exception:
        return ""
    if not key:
        return ""
    try:
        entries = load_injectable_memories(
            key,
            research_subject=research_subject,
            content_angle=content_angle,
            task_goal=task_goal,
            direction_ids=direction_ids,
            selected_memory_ids=selected_memory_ids,
            limit=limit,
        )
    except Exception:
        return ""
    return format_research_memory_block(entries)


__all__ = [
    "DEFAULT_LIMIT",
    "load_injectable_memories",
    "format_memory_block",
    "format_research_memory_block",
    "build_memory_context",
    "build_research_memory_context",
]
