# -*- coding: utf-8 -*-
"""M3-B 诊断层：材料覆盖诊断（纯规则 · 不联网 · 不改 Writer）。

产品语义（锁定）：
  · 候选材料关联 ≠ 已证明材料充分
  · 材料覆盖诊断 ≠ 已经验证能够支撑交付
  · 尚未解决的证据缺口 ≠ 事实不存在 ≠ 触发外搜

本模块只读 WritingAmmoPack 已有结构化数据，不解析 external_reference_block，
不调用 LLM，不自动补研，不改变生产任务出口。
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set

# 分句 / 并列切分（creation_goal → 硬性交付点）
_SPLIT_RE = re.compile(
    r"[；;。！？!\?\n]+|(?:、)|(?:，)|(?:,)|(?:\s+和\s+)|(?:以及)|(?:并(?!且))"
)
MAX_DELIVERY_POINTS = 5

# 诊断级出口建议（不得驱动生产成功态 / 不得改写成 continue）
EXIT_NO_HARD_POINTS = "no_hard_delivery_points"
EXIT_DIAG_OK = "diagnostic_coverage_recorded"
EXIT_DIAG_GAPS = "diagnostic_gaps_recorded"
EXIT_CONFLICT_DIAG_ONLY = "conflict_detected_diagnostic_only"

FLAG_DIAGNOSTIC_ONLY = "DIAGNOSTIC_ONLY"
FLAG_NOT_RESOLVED = "NOT_RESOLVED"
FLAG_NOT_DECISION_LOOP = "NOT_A_COMPLETE_USER_DECISION_LOOP"

# 用户可见一等字段 delivery_diag_status（产品锁定五态）
DIAG_STATUS_OK = "ok"
DIAG_STATUS_GAPS = "gaps"
DIAG_STATUS_CONFLICT = "conflict_unresolved"
DIAG_STATUS_NOT_APPLICABLE = "not_applicable"
DIAG_STATUS_UNAVAILABLE = "unavailable"


def map_delivery_diag_status(
    diag: Optional["DeliveryCoverageDiagnosis"] = None,
    *,
    failed: bool = False,
) -> str:
    """将诊断结果映射为用户可见五态。失败禁止默认 ok；无硬性点 → not_applicable。"""
    if failed or diag is None:
        return DIAG_STATUS_UNAVAILABLE
    if diag.conflict_diagnosis is not None or diag.exit_advice == EXIT_CONFLICT_DIAG_ONLY:
        return DIAG_STATUS_CONFLICT
    if diag.exit_advice == EXIT_NO_HARD_POINTS:
        return DIAG_STATUS_NOT_APPLICABLE
    if diag.exit_advice == EXIT_DIAG_GAPS:
        return DIAG_STATUS_GAPS
    if diag.exit_advice == EXIT_DIAG_OK:
        return DIAG_STATUS_OK
    # 未知 exit_advice：不可当作通过
    return DIAG_STATUS_UNAVAILABLE


@dataclass
class MaterialRef:
    """候选材料关联记录（保留原始状态与来源；不升级 status）。"""

    source_kind: str  # external_item | content_finding | body_claim | audience_signal
    ref_id: str = ""
    text: str = ""
    status: str = ""
    note_id: str = ""
    urls: List[str] = field(default_factory=list)
    excerpts: List[str] = field(default_factory=list)
    # 语义标签：候选关联，非充分性证明
    association: str = "candidate_match"


@dataclass
class DeliveryPointDiag:
    index: int
    text: str
    hard: bool  # True = 来自用户明确 creation_goal
    material_refs: List[MaterialRef] = field(default_factory=list)
    has_candidate: bool = False
    # 材料支持程度摘要（原始状态集合，非「已充分」）
    raw_statuses: List[str] = field(default_factory=list)


@dataclass
class DeliveryGap:
    point_index: int
    point_text: str
    reason: str  # 统一用语：尚未解决的证据缺口 …
    suggested_action: str  # keep|demote|drop（诊断建议，非 Writer 指令）


@dataclass
class ClaimAction:
    point_index: int
    action: str  # keep|demote|drop
    rationale: str


@dataclass
class ConflictDiagnosis:
    """实质冲突诊断记录；强制未解决 / 非决策闭环。"""

    summary: str
    creation_goal: str
    content_angle: str
    flags: List[str] = field(
        default_factory=lambda: [
            FLAG_DIAGNOSTIC_ONLY,
            FLAG_NOT_RESOLVED,
            FLAG_NOT_DECISION_LOOP,
        ]
    )
    resolved: bool = False  # 恒 False；禁止宣称已解决


@dataclass
class DeliveryCoverageDiagnosis:
    delivery_points: List[DeliveryPointDiag] = field(default_factory=list)
    delivery_gaps: List[DeliveryGap] = field(default_factory=list)
    claim_actions: List[ClaimAction] = field(default_factory=list)
    conflict_diagnosis: Optional[ConflictDiagnosis] = None
    exit_advice: str = EXIT_NO_HARD_POINTS
    flags: Dict[str, Any] = field(default_factory=dict)
    soft_notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "delivery_points": [asdict(p) for p in self.delivery_points],
            "delivery_gaps": [asdict(g) for g in self.delivery_gaps],
            "claim_actions": [asdict(a) for a in self.claim_actions],
            "conflict_diagnosis": (
                asdict(self.conflict_diagnosis) if self.conflict_diagnosis else None
            ),
            "exit_advice": self.exit_advice,
            "flags": dict(self.flags),
            "soft_notes": list(self.soft_notes),
            # 产品语义锚点（落盘可读，防误读为「已验证充分」）
            "semantics": {
                "capability": "材料覆盖诊断",
                "association": "候选材料关联",
                "gap_term": "尚未解决的证据缺口",
                "not": [
                    "不是网络检索",
                    "候选匹配不等于证据充分",
                    "未找到候选不等于事实不存在",
                    "不自动外搜补料",
                    "诊断成功不等于 Writer 已受约束",
                ],
            },
        }
        return d


def extract_delivery_points(creation_goal: str, *, limit: int = MAX_DELIVERY_POINTS) -> List[str]:
    """纯规则：从用户明确 creation_goal 拆解交付要求；不凑数、不编造。"""
    raw = (creation_goal or "").strip()
    if not raw:
        return []
    parts = [p.strip() for p in _SPLIT_RE.split(raw) if p and p.strip()]
    # 过短碎片丢弃（单字标点残留）
    parts = [p for p in parts if len(p) >= 2]
    if not parts:
        # 整句作为单点（未切开）
        return [raw[:200]] if len(raw) >= 2 else []
    # 去重保序
    seen: Set[str] = set()
    out: List[str] = []
    for p in parts:
        if p in seen:
            continue
        seen.add(p)
        out.append(p[:200])
        if len(out) >= max(1, int(limit)):
            break
    return out


def _tokens(text: str) -> Set[str]:
    """中英弱匹配用词元：拉丁词 + 汉字 bigram/trigram（避免整句粘成一词）。"""
    s = (text or "").strip().lower()
    out: Set[str] = set()
    for m in re.finditer(r"[a-z0-9_]{2,}", s):
        out.add(m.group(0))
    cjk = "".join(ch for ch in s if "\u4e00" <= ch <= "\u9fff")
    if len(cjk) >= 2:
        for i in range(len(cjk) - 1):
            out.add(cjk[i : i + 2])
        if len(cjk) >= 3:
            for i in range(len(cjk) - 2):
                out.add(cjk[i : i + 3])
    return out


def _overlap(a: Set[str], b: Set[str]) -> bool:
    return bool(a and b and (a & b))


def _source_trace(sources: Sequence[Any]) -> tuple[List[str], List[str]]:
    urls: List[str] = []
    excerpts: List[str] = []
    for s in sources or []:
        url = str(getattr(s, "url", "") or "").strip()
        if not url and isinstance(s, dict):
            url = str(s.get("url") or "").strip()
        ex = str(getattr(s, "relevant_excerpt", "") or "").strip()
        if not ex and isinstance(s, dict):
            ex = str(s.get("relevant_excerpt") or s.get("excerpt") or "").strip()
        if url:
            urls.append(url)
        if ex:
            excerpts.append(ex[:240])
    return urls, excerpts


def _match_score(point_tokens: Set[str], text: str) -> int:
    t = _tokens(text)
    if not point_tokens or not t:
        return 0
    return len(point_tokens & t)


def _collect_candidates_for_point(
    point_text: str,
    *,
    ammo_pack: Any,
) -> List[MaterialRef]:
    """候选材料关联（弱匹配）；不升级状态、不解析渲染文本块。"""
    pt = _tokens(point_text)
    if not pt:
        return []
    refs: List[MaterialRef] = []
    scored: List[tuple[int, MaterialRef]] = []

    block = getattr(ammo_pack, "external_fact_block", None)
    if block is not None:
        for item in list(getattr(block, "items", None) or []):
            claim = str(getattr(item, "claim", "") or "")
            score = _match_score(pt, claim)
            if score <= 0:
                continue
            urls, excerpts = _source_trace(getattr(item, "sources", None) or [])
            scored.append(
                (
                    score,
                    MaterialRef(
                        source_kind="external_item",
                        ref_id=str(getattr(item, "claim_id", "") or ""),
                        text=claim[:240],
                        status=str(getattr(item, "status", "") or ""),
                        urls=urls,
                        excerpts=excerpts,
                    ),
                )
            )
        for finding in list(getattr(block, "content_findings", None) or []):
            blob = " ".join(
                [
                    str(getattr(finding, "direction", "") or ""),
                    str(getattr(finding, "finding", "") or ""),
                ]
            )
            score = _match_score(pt, blob)
            if score <= 0:
                continue
            urls, excerpts = _source_trace(getattr(finding, "sources", None) or [])
            scored.append(
                (
                    score,
                    MaterialRef(
                        source_kind="content_finding",
                        ref_id=str(getattr(finding, "direction_id", "") or ""),
                        text=blob[:240],
                        status=str(getattr(finding, "support_status", "") or ""),
                        urls=urls,
                        excerpts=excerpts,
                    ),
                )
            )

    for note in list(getattr(ammo_pack, "notes", None) or []):
        note_id = str(getattr(note, "note_id", "") or "")
        body = getattr(note, "body_analysis", None)
        if body is not None:
            for claim in list(getattr(body, "claims", None) or []):
                text = str(getattr(claim, "text", "") or "")
                score = _match_score(pt, text)
                if score <= 0:
                    continue
                ev_excerpts: List[str] = []
                for ev in list(getattr(claim, "evidence", None) or [])[:3]:
                    frag = str(getattr(ev, "text", "") or getattr(ev, "quote", "") or "")
                    if isinstance(ev, dict):
                        frag = str(ev.get("text") or ev.get("quote") or "")
                    if frag.strip():
                        ev_excerpts.append(frag.strip()[:160])
                scored.append(
                    (
                        score,
                        MaterialRef(
                            source_kind="body_claim",
                            ref_id="",
                            text=text[:240],
                            status="third_party_unverified",
                            note_id=note_id,
                            excerpts=ev_excerpts,
                        ),
                    )
                )
        # 评论 / 受众信号：只作 audience_signal，不当作品事实
        for sig in list(getattr(note, "audience_signals", None) or [])[:8]:
            s = str(sig or "")
            score = _match_score(pt, s)
            if score <= 0:
                continue
            scored.append(
                (
                    score,
                    MaterialRef(
                        source_kind="audience_signal",
                        text=s[:200],
                        status="audience_signal_only",
                        note_id=note_id,
                    ),
                )
            )

    scored.sort(key=lambda x: (-x[0], x[1].source_kind, x[1].ref_id))
    # 每点最多保留 5 条候选，避免膨胀
    for _, ref in scored[:5]:
        refs.append(ref)
    return refs


def _suggest_action(refs: List[MaterialRef]) -> tuple[str, str]:
    """诊断建议：keep/demote/drop；非 Writer 指令。"""
    if not refs:
        return (
            "drop",
            "尚未解决的证据缺口：未找到候选材料（≠证明事实不存在；≠自动外搜）",
        )
    kinds = {r.source_kind for r in refs}
    statuses = {r.status for r in refs}
    if kinds <= {"audience_signal"}:
        return (
            "drop",
            "仅有受众信号候选；不得当作作品事实",
        )
    if "external_item" in kinds or "content_finding" in kinds:
        if "supported" in statuses:
            return (
                "keep",
                "存在外研 supported 候选关联（候选≠已证明充分；状态未升级）",
            )
        if statuses & {"partial", "unverified", "conflicting", "contradicted"}:
            return (
                "demote",
                "外研候选存在但原始状态非 supported；禁止升级，建议降级表述",
            )
        return ("demote", "有外研候选但状态不明；建议降级表述")
    if "body_claim" in kinds:
        return (
            "demote",
            "仅有第三方笔记 BodyClaim（third_party_unverified）；非官方核验",
        )
    return ("demote", "候选材料偏弱；建议降级或不写成定论")


def _maybe_conflict(
    *,
    creation_goal: str,
    content_angle: str,
    hard_points: Sequence[str],
) -> Optional[ConflictDiagnosis]:
    """保守启发式：承诺与确认角度几乎无词重叠 → 诊断记录（未解决）。"""
    goal = (creation_goal or "").strip()
    angle = (content_angle or "").strip()
    if not goal or not angle or not hard_points:
        return None
    g_tok = _tokens(goal)
    a_tok = _tokens(angle)
    if len(g_tok) < 4 or len(a_tok) < 4:
        return None
    # 多数硬性点与角度无重叠，且目标整体与角度重叠很少（bigram 级）
    no_overlap_points = sum(1 for p in hard_points if not _overlap(_tokens(p), a_tok))
    if no_overlap_points < max(1, (len(hard_points) + 1) // 2):
        return None
    inter = g_tok & a_tok
    # 允许偶然共用虚词级短串；有效重叠过少才记冲突
    if len(inter) >= 3:
        return None
    return ConflictDiagnosis(
        summary=(
            "诊断：用户明确交付承诺与确认切入角度词面重叠极低，"
            "可能无法同时满足；仅记录，未解决，非用户决策闭环。"
        ),
        creation_goal=goal[:300],
        content_angle=angle[:300],
        flags=[FLAG_DIAGNOSTIC_ONLY, FLAG_NOT_RESOLVED, FLAG_NOT_DECISION_LOOP],
        resolved=False,
    )


def diagnose_delivery_coverage(
    *,
    creation_goal: str = "",
    inferred_execution_goal: str = "",
    content_angle: str = "",
    ammo_pack: Any = None,
) -> DeliveryCoverageDiagnosis:
    """执行材料覆盖诊断。不改变写稿行为、不联网、不升格证据状态。"""
    diag = DeliveryCoverageDiagnosis()
    c_goal = (creation_goal or "").strip()
    inferred = (inferred_execution_goal or "").strip()
    angle = (content_angle or "").strip()
    pack = ammo_pack

    hard_points = extract_delivery_points(c_goal) if c_goal else []
    diag.flags = {
        "hard_points": bool(hard_points),
        "creation_goal_empty": not bool(c_goal),
        "writer_unchanged": True,
        "constraint_layer": False,
        "auto_research": False,
    }

    if not hard_points:
        diag.exit_advice = EXIT_NO_HARD_POINTS
        if not c_goal:
            diag.soft_notes.append(
                "无用户明确交付承诺；不编造硬性关键点；允许一般写作。"
            )
        if inferred:
            diag.soft_notes.append(
                "inferred_execution_goal 仅作组织辅助观察，不得单独当作用户交付验收标准："
                + inferred[:200]
            )
        if angle:
            diag.soft_notes.append("content_angle 为确认切入，不单独生成交付点。")
        return diag

    gaps: List[DeliveryGap] = []
    actions: List[ClaimAction] = []

    for i, text in enumerate(hard_points):
        refs = _collect_candidates_for_point(text, ammo_pack=pack) if pack is not None else []
        # 过滤：audience_signal 单独不算「有作品事实候选」用于缺口判定
        substance_refs = [r for r in refs if r.source_kind != "audience_signal"]
        point = DeliveryPointDiag(
            index=i,
            text=text,
            hard=True,
            material_refs=refs,
            has_candidate=bool(substance_refs),
            raw_statuses=[r.status for r in refs if r.status],
        )
        diag.delivery_points.append(point)

        action, rationale = _suggest_action(refs)
        actions.append(ClaimAction(point_index=i, action=action, rationale=rationale))
        if not substance_refs:
            gaps.append(
                DeliveryGap(
                    point_index=i,
                    point_text=text,
                    reason=(
                        "尚未解决的证据缺口：未找到候选材料"
                        "（候选关联失败；≠证明事实不存在；≠触发外搜）"
                    ),
                    suggested_action=action,
                )
            )
        elif action == "demote":
            gaps.append(
                DeliveryGap(
                    point_index=i,
                    point_text=text,
                    reason=(
                        "尚未解决的证据缺口：仅有弱/未核验/第三方候选，"
                        "不足以写成定论（≠已证明充分）"
                    ),
                    suggested_action=action,
                )
            )

    diag.delivery_gaps = gaps
    diag.claim_actions = actions
    diag.conflict_diagnosis = _maybe_conflict(
        creation_goal=c_goal,
        content_angle=angle,
        hard_points=hard_points,
    )

    if diag.conflict_diagnosis is not None:
        diag.exit_advice = EXIT_CONFLICT_DIAG_ONLY
        diag.flags["conflict_diagnostic_only"] = True
        diag.flags["user_decision_loop"] = "NOT_DELIVERED"
    elif gaps:
        diag.exit_advice = EXIT_DIAG_GAPS
    else:
        diag.exit_advice = EXIT_DIAG_OK

    # 明确：exit_advice 不得被解释为生产 continue / 冲突已解决
    diag.flags["exit_advice_is_diagnostic_only"] = True
    diag.flags["not_production_continue"] = True
    return diag


__all__ = [
    "ClaimAction",
    "ConflictDiagnosis",
    "DIAG_STATUS_CONFLICT",
    "DIAG_STATUS_GAPS",
    "DIAG_STATUS_NOT_APPLICABLE",
    "DIAG_STATUS_OK",
    "DIAG_STATUS_UNAVAILABLE",
    "DeliveryCoverageDiagnosis",
    "DeliveryGap",
    "DeliveryPointDiag",
    "MaterialRef",
    "diagnose_delivery_coverage",
    "extract_delivery_points",
    "map_delivery_diag_status",
]
