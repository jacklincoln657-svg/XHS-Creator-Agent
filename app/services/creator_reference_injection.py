"""CreatorReference 下游复用（**用户主动选择** → 注入 Writer 创作指导）。

与 CreatorMemory 的关系
----------------------
两者是**并列**的辅助上下文来源，不是同一套东西：
- CreatorMemory = **本人账号**的既往经验（账号内部积累）
- CreatorReference = **外部创作者**的公开作品提炼出的创作方法（外部参考）

注入门槛（与 CreatorMemory 同样的保守口径）
--------------------------------------------
- 未显式指定 `profile_id` → **不读取、不注入**
- 档案不存在 / 版本不存在 → **不注入**（不猜、不回退到最新版）
- 档案 `status` 不是 `confirmed` → **不注入**（只允许已确认档案参与写稿）

注入字段（严格白名单）
----------------------
只注入真正用于**写稿**的三层：
- `tone_and_style`      表达特点、语气、信息密度、情绪节奏
- `narrative_patterns`  文章组织方式、论证顺序、可复用结构
- `anti_copy`           可借鉴 / 不可照搬

**明确不注入**：`research_lens`（检索视角）、`retrieval_preferences`（检索参数）、
`discussion_signals`（他人评论与受众信号）、原博主作品正文、samples 原文。

优先级（必须在块内显式声明）
--------------------------
参考档案是**辅助指导**，不是新的账号身份。冲突时一律以上方为准：
1. 用户本次写作要求、事实材料与证据
2. 自有账号 YAML 的定位 / 风格 / 内容约束
3. 当前任务确定的选题、内容类型与写作目标
4. 外部 CreatorReference 创作指导（本块）

事实边界
--------
参考档案**只能影响创作方法，不能作为事实来源**。
不得据此自行补充书籍观点、历史事实或负面评价 ——
事实与评价必须来自当前任务的可靠素材。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.models.schemas import CreatorReferenceProfile

# 块标题：与既有上下文块（【我的创作经验】等）区分开，避免被误读为本人经验。
BLOCK_HEADER = "【外部参考创作者的创作指导（辅助参考，非强制约束）】"

# 单条列表项的渲染上限（避免档案长文本把 Prompt 撑爆）
_ITEM_LIMIT = 120
_FIELD_LIMIT = 220
_STRUCT_LIMIT = 160


def _clip(text: str, limit: int) -> str:
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)].rstrip() + "…"


def _bullets(items: Optional[List[str]], *, limit: int = _ITEM_LIMIT) -> List[str]:
    out: List[str] = []
    for x in items or []:
        t = str(x or "").strip()
        if t:
            out.append(f"    - {_clip(t, limit)}")
    return out


def format_reference_guidance_block(
    profile: CreatorReferenceProfile,
) -> str:
    """把档案的创作指导层格式化为 Writer 上下文块。

    空档案（三个层都没有可用内容）→ 返回空串（不注入无意义的空块）。
    """
    ts = profile.tone_and_style
    np_ = profile.narrative_patterns
    ac = profile.anti_copy

    body: List[str] = []

    for key, label in (
        ("tone", "语气"),
        ("density", "信息密度"),
        ("emotional_pace", "情绪节奏"),
    ):
        v = str(getattr(ts, key, "") or "").strip()
        if v:
            body.append(f"  - {label}：{_clip(v, _FIELD_LIMIT)}")

    traits = _bullets(ts.traits)
    if traits:
        body.append("  - 可辨识的表达特点：")
        body.extend(traits)

    taboos = _bullets(ts.taboos)
    if taboos:
        body.append("  - 该创作者规避的写法：")
        body.extend(taboos)

    for key, label in (
        ("organization", "常见结构"),
        ("argument_flow", "论证推进"),
        ("information_order", "信息顺序"),
    ):
        v = str(getattr(np_, key, "") or "").strip()
        if v:
            # 档案字段自带标签时去掉重复前缀（「常见结构：常见结构：…」）
            if v.startswith(label + "："):
                v = v[len(label) + 1:].strip()
            body.append(f"  - {label}：{_clip(v, _FIELD_LIMIT)}")

    structs = _bullets(np_.reusable_structures, limit=_STRUCT_LIMIT)
    if structs:
        body.append("  - 可复用的结构模板：")
        body.extend(structs)

    may = _bullets(ac.may_reuse)
    must_not = _bullets(ac.must_not_copy)
    if may:
        body.append("  - 可借鉴：")
        body.extend(may)
    if must_not:
        body.append("  - 不可照搬：")
        body.extend(must_not)

    if not body:
        # 档案里没有可用创作指导 → 不注入空块。
        return ""

    label = profile.profile_name or profile.creator_name or "外部参考创作者"
    lines: List[str] = []
    lines.append(BLOCK_HEADER)
    lines.append(
        f"以下是从一位**外部创作者**（{_clip(label, 60)}）的公开作品里提炼出的"
        "**创作方法**（写法与组织方式），不是他的内容、结论或事实。"
    )
    lines.append("")
    lines.append("⚠️ 使用边界（务必遵守）：")
    lines.append("  1. 本块**不得覆盖**上方的写作要求、事实材料、账号定位与表达策略块；那些优先级更高。")
    lines.append("  2. 只能借鉴**写法与组织方法**；不得模仿其具体选题、书目、结论、措辞或口头表达。")
    lines.append("  3. **本块不是事实来源**：不得据此自行补充书籍观点、历史事实或负面评价；"
                 "事实与评价必须来自当前任务的可靠素材。素材没有提供依据的判断，不得写成本文结论。")
    lines.append("  4. 参考方法**不适用于当前选题时可以不采用**，不要强行套用结构模板。")
    lines.append("  5. 不得把该创作者的身份、经历、立场写进正文。")
    lines.append("")
    lines.extend(body)

    return "\n".join(lines)


def load_reference_guidance(
    profile_id: str,
    *,
    version: Optional[int] = None,
) -> str:
    """读取指定档案版本的创作指导块；任何异常 → 空串（不注入）。"""
    pid = (profile_id or "").strip()
    if not pid:
        return ""
    try:
        from app.services.creator_reference_store import load_profile

        profile = load_profile(pid, version=version)
    except Exception:
        return ""
    if profile is None:
        return ""
    # 只允许**已确认**档案参与写稿（draft / 其他状态不注入）。
    if str(getattr(profile, "status", "") or "") != "confirmed":
        return ""
    return format_reference_guidance_block(profile)


def build_reference_context(
    profile_id: Optional[str],
    *,
    version: Optional[int] = None,
) -> str:
    """Writer 入口：档案 id (+版本) → 创作指导块。

    - 未指定 profile_id → 返回空串（**不读取、不注入**）。
    - 档案不存在 / 未确认 → 返回空串。
    """
    if not (profile_id or "").strip():
        return ""
    return load_reference_guidance(profile_id, version=version)


def reference_trace(
    profile_id: Optional[str],
    *,
    version: Optional[int] = None,
) -> Dict[str, Any]:
    """注入留档信息（供 writer_input_trace 记录实际用了哪个档案版本）。"""
    pid = (profile_id or "").strip()
    if not pid:
        return {"profile_id": "", "version": None, "injected": False}
    try:
        from app.services.creator_reference_store import load_profile

        profile = load_profile(pid, version=version)
    except Exception:
        profile = None
    if profile is None:
        return {
            "profile_id": pid,
            "version": version,
            "injected": False,
            "reason": "profile_not_found",
        }
    confirmed = str(getattr(profile, "status", "") or "") == "confirmed"
    return {
        "profile_id": profile.profile_id,
        "version": profile.version,
        "injected": confirmed,
        "profile_name": profile.profile_name,
        "creator_name": profile.creator_name,
        "overall_confidence": profile.overall_confidence,
        **({} if confirmed else {"reason": "profile_not_confirmed"}),
    }


__all__ = [
    "BLOCK_HEADER",
    "format_reference_guidance_block",
    "load_reference_guidance",
    "build_reference_context",
    "reference_trace",
]
