"""CreatorMemory 审核与状态机。

状态流转（程序强制）
--------------------
    candidate ──promote──▶ confirmed ──weaken──▶ provisional
       └─reject─▶ rejected       confirmed/provisional ──retire──▶ retired

- `promote` 前置：`limitations` 非空、证据非空、`scope_note` 非空。
- `weaken`：出现反证或超出适用范围。
- `retire` / `reject`：任何非终态均可进入；`retired` / `rejected` 为终态。
- **反证不得删除**：流转时若移除反证 → 拒绝。

断言强度升级（established）
---------------------------
一次人工点「有效」**只能**得到 `assessed`。升级到 `established`
必须**同时**满足全部程序化条件：

1. ≥2 个**不同**的 `experiment` 类来源，且各自结论为 `effective`。
2. 不得通过同一实验的多个引用凑数（按 `source_id` 去重）。
3. 后续作品可区分：两来源的 `followup_note_ids` 不能完全相同
   （要求存在非空差集），不能仅重复引用同一批作品。
4. 适用范围一致：方向级经验要求各来源方向交集非空，且在交集内验证。
5. 各来源结论均支持同一判断（均为 `effective`）。
6. 反证必须保留并参与判断 —— 存在反证时不得升级。
7. `creator_confirmed` **单独**不能作为独立复现来源
   （可附加，但不计入独立来源计数）。
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from app.models.creator_memory import (
    AssertionLevel,
    CreatorMemoryEntry,
    MemorySource,
)
from app.services.creator_memory_store import save_entry

# 允许的状态流转
ALLOWED_TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    "candidate": ("confirmed", "rejected", "retired"),
    "confirmed": ("provisional", "retired", "rejected"),
    "provisional": ("confirmed", "retired", "rejected"),
    "retired": (),
    "rejected": (),
}

# 终态
TERMINAL_STATUSES = ("retired", "rejected")


class ReviewError(ValueError):
    """非法状态流转或审核前置条件不满足。"""


def _experiment_sources(entry: CreatorMemoryEntry) -> List[MemorySource]:
    return [
        s
        for s in (entry.sources or [])
        if s.source_kind == "experiment"
        and (s.experiment_conclusion or "").strip() == "effective"
        and (s.source_id or "").strip()
    ]


def _source_direction_scope(entry: CreatorMemoryEntry) -> List[str]:
    """经验适用的方向集合（方向级取条目方向，账号级取所有来源方向的并集）。"""
    if entry.scope_level == "direction":
        return list(entry.direction_ids or [])
    out: List[str] = []
    for s in entry.sources or []:
        for d in s.direction_ids or []:
            if d not in out:
                out.append(d)
    return out


def check_established_eligibility(entry: CreatorMemoryEntry) -> Tuple[bool, str]:
    """判定一条经验是否满足升级到 `established` 的全部条件。

    返回 `(ok, reason)`；reason 说明不满足的具体条款。

    独立性判定采用**双向差集**（不是「不完全相同」）：
        A \\ B ≠ ∅  且  B \\ A ≠ ∅
    即两个实验**各自**都至少有一篇不属于对方的后续作品，
    避免「A 有 n1,n2,n3；B 有 n1,n2,n3,n4」这种只有一方独立的凑数。

    反证处理（不机械否决）：
    - 反证与**当前适用范围直接冲突** → 禁止升级
    - 反证属于**其他适用范围** → 保留反证，建议先缩小范围再判断
    - **无法解释**反证 → 保持 assessed，不升级
    """
    # 反证参与判断（条款 6）：区分「冲突」「他域」「无法解释」
    if entry.counter_evidence:
        conflict, other_scope, unexplained = _classify_counter_evidence(entry)
        if conflict:
            return False, (
                f"存在 {len(conflict)} 条与当前适用范围直接冲突的反证，"
                "禁止升级为 established（应先缩小适用范围）"
            )
        if unexplained:
            return False, (
                f"存在 {len(unexplained)} 条无法解释的反证，"
                "保持 assessed，不升级为 established"
            )
        if other_scope:
            # 他域反证：不阻止升级，但必须保留在条目中
            pass

    # 条款 1+2：≥2 个不同的实验来源（按 source_id 去重）
    sources = _experiment_sources(entry)
    unique: Dict[str, MemorySource] = {}
    for s in sources:
        unique.setdefault(s.source_id, s)
    distinct = list(unique.values())
    if len(distinct) < 2:
        return False, (
            f"仅有 {len(distinct)} 个独立的已完成评估实验来源"
            f"（需 ≥2），不得升级为 established"
        )

    # 条款 4：适用范围一致（方向级）
    if entry.scope_level == "direction":
        entry_dirs = set(entry.direction_ids or [])
        if not entry_dirs:
            return False, "方向级经验缺少 direction_ids，无法验证适用范围一致性"
        for s in distinct:
            s_dirs = set(s.direction_ids or [])
            if not s_dirs:
                return False, (
                    f"来源 {s.source_id} 缺少适用方向，无法验证适用范围一致性"
                )
            if not (s_dirs & entry_dirs):
                return False, (
                    f"来源 {s.source_id} 的适用方向 {sorted(s_dirs)} "
                    f"与经验方向 {sorted(entry_dirs)} 无交集，不得作为独立复现"
                )

    # 条款 3：后续作品双向可区分
    #   A\B ≠ ∅ 且 B\A ≠ ∅
    note_sets: List[Tuple[str, set]] = []
    for s in distinct:
        notes = set(s.followup_note_ids or [])
        if not notes:
            return False, (
                f"来源 {s.source_id} 缺少后续作品（followup_note_ids），"
                "无法证明是独立复现"
            )
        note_sets.append((s.source_id, notes))

    first_id, first_notes = note_sets[0]
    for other_id, other_notes in note_sets[1:]:
        only_first = first_notes - other_notes
        only_other = other_notes - first_notes
        if not only_first or not only_other:
            return False, (
                f"来源 {first_id} 与 {other_id} 的后续作品缺少双向独立性"
                f"（{first_id}独有={sorted(only_first) or '无'}，"
                f"{other_id}独有={sorted(only_other) or '无'}），"
                "不能仅重复引用同一批作品凑数"
            )

    return True, (
        f"{len(distinct)} 个独立已完成评估实验提供复现，"
        f"后续作品双向可区分，适用范围一致"
    )


def _classify_counter_evidence(
    entry: CreatorMemoryEntry,
) -> Tuple[List, List, List]:
    """把反证分类为「与当前范围冲突」「属于其他范围」「无法解释」。

    分类依据（保守、可程序判定）：
    - 反证作品的 note_id 出现在当前经验涉及的证据作品集合内 → 视为**直接冲突**
    - 反证作品属于经验适用方向之外 → 视为**其他范围**
    - 其余 → **无法解释**
    """
    own_work_ids = set()
    for r in entry.evidence_refs or []:
        nid = (getattr(r, "note_id", "") or "").strip()
        if nid:
            own_work_ids.add(nid)
    for s in entry.sources or []:
        for nid in s.evidence_work_ids or []:
            own_work_ids.add(nid)

    entry_dirs = set(entry.direction_ids or [])
    conflict: List = []
    other_scope: List = []
    unexplained: List = []
    for r in entry.counter_evidence or []:
        nid = (getattr(r, "note_id", "") or "").strip()
        if nid and nid in own_work_ids:
            conflict.append(r)
            continue
        # 其他范围：反证来源带方向信息且与经验方向无交集
        src_dirs: set = set()
        for s in entry.sources or []:
            if nid and nid in (s.evidence_work_ids or []):
                src_dirs = set(s.direction_ids or [])
                break
        if entry_dirs and src_dirs and not (src_dirs & entry_dirs):
            other_scope.append(r)
            continue
        unexplained.append(r)
    return conflict, other_scope, unexplained


def _validate_promote(entry: CreatorMemoryEntry) -> Optional[str]:
    """promote 到 confirmed 的前置条件。返回错误原因；None 表示通过。"""
    if not (entry.conclusion or "").strip():
        return "经验结论为空，不得确认为正式经验"
    if not (entry.scope_note or "").strip():
        return "缺少适用范围说明（scope_note），不得确认为正式经验"
    if not (entry.limitations or []):
        return "缺少适用范围限制（limitations），不得确认为正式经验"
    # 创作者自述来源不引用评论证据 —— 用 creator_rationale 代替 EvidenceRef。
    # 但它必须有 rationale，否则无法审核。
    if entry.is_creator_asserted:
        if not (entry.creator_rationale or "").strip():
            return "创作者自述来源缺少判断依据（creator_rationale），不得确认"
    elif not (entry.evidence_refs or []):
        return "缺少已核验证据，不得确认为正式经验"
    return None


def apply_review(
    entry: CreatorMemoryEntry,
    *,
    action: str,
    review_note: str = "",
    reviewed_by: str = "",
    updated_at: str = "",
    assertion_level: Optional[AssertionLevel] = None,
    counter_evidence: Optional[List] = None,
) -> CreatorMemoryEntry:
    """执行一次审核操作，返回更新后的条目（不落盘）。

    `action`：`promote` / `weaken` / `retire` / `reject` / `set_assertion`
    非法流转或前置条件不满足 → 抛 `ReviewError`。
    """
    act = (action or "").strip()
    if act not in ("promote", "weaken", "retire", "reject", "set_assertion"):
        raise ReviewError(f"未知审核动作：{action!r}")

    target_map = {
        "promote": "confirmed",
        "weaken": "provisional",
        "retire": "retired",
        "reject": "rejected",
        "set_assertion": entry.status,
    }
    target = target_map[act]

    if act != "set_assertion":
        allowed = ALLOWED_TRANSITIONS.get(entry.status, ())
        if target not in allowed:
            raise ReviewError(
                f"非法流转：{entry.status} → {target}"
                f"（允许：{', '.join(allowed) or '无，终态'}）"
            )

    # 反证不得删除
    if counter_evidence is not None:
        kept = len(entry.counter_evidence or [])
        if len(counter_evidence) < kept:
            raise ReviewError(
                f"反证不得删除：原有 {kept} 条，提交 {len(counter_evidence)} 条"
            )
        entry.counter_evidence = list(counter_evidence)

    if act == "promote":
        err = _validate_promote(entry)
        if err:
            raise ReviewError(err)
        entry.status = "confirmed"
        # 一次人工确认只能得到 assessed；established 需独立复现。
        # 创作者自述来源例外：自述不等于评估结论，保持 observation。
        if entry.assertion_level == "observation" and not entry.is_creator_asserted:
            entry.assertion_level = "assessed"

    elif act == "weaken":
        entry.status = "provisional"

    elif act == "retire":
        entry.status = "retired"

    elif act == "reject":
        entry.status = "rejected"

    elif act == "set_assertion":
        level = (assertion_level or "").strip()
        if level not in ("observation", "assessed", "established"):
            raise ReviewError(f"非法断言强度：{assertion_level!r}")
        # ⚠️ 创作者自述来源的审核约束（**后端强制**，不只靠 UI 隐藏按钮）：
        #    自述 ≠ 经作品/数据评估的结论。
        #
        #    判据是**证据基础**，不是「最初来自哪里」这个标志：
        #      - 升到 assessed：eligibility 不要求实验来源 ⇒ 纯自述可借此绕过
        #        promote 分支的限制 ⇒ 必须拦住。
        #      - 升到 established：既有 eligibility 强制要求「≥2 个独立且已评估的
        #        实验来源」⇒ 能通过就说明已积累真实评估证据，不再是纯自述，
        #        放行不违反原则，也不放宽既有门槛。
        if entry.is_creator_asserted and level == "assessed":
            raise ReviewError(
                "创作者自述来源的经验仅存档，不参与正文注入；"
                "不得升级为 assessed（需先有独立实验评估证据）"
            )
        if level == "established":
            ok, reason = check_established_eligibility(entry)
            if not ok:
                raise ReviewError(f"不满足 established 条件：{reason}")
            if entry.status != "confirmed":
                raise ReviewError(
                    f"只有 confirmed 状态可升级为 established（当前 {entry.status}）"
                )
        entry.assertion_level = level  # type: ignore[assignment]

    if review_note:
        entry.review_note = review_note
    if reviewed_by:
        entry.reviewed_by = reviewed_by
    if updated_at:
        entry.updated_at = updated_at
    return entry


def review_and_save(
    entry: CreatorMemoryEntry,
    *,
    action: str,
    review_note: str = "",
    reviewed_by: str = "",
    updated_at: str = "",
    assertion_level: Optional[AssertionLevel] = None,
    counter_evidence: Optional[List] = None,
) -> CreatorMemoryEntry:
    """执行审核并落盘。"""
    updated = apply_review(
        entry,
        action=action,
        review_note=review_note,
        reviewed_by=reviewed_by,
        updated_at=updated_at,
        assertion_level=assertion_level,
        counter_evidence=counter_evidence,
    )
    return save_entry(updated.owner_account_key, updated)


__all__ = [
    "ALLOWED_TRANSITIONS",
    "TERMINAL_STATUSES",
    "ReviewError",
    "check_established_eligibility",
    "apply_review",
    "review_and_save",
]
