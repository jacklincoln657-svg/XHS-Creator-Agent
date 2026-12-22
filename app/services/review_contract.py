"""核心交付契约：从创作要求抽出硬性结构，并用确定性规则判定完成度。

不调用 LLM。无硬性要求时 has_hard_requirements=False，走旧审稿语义。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence

STATUS_PASS = "PASS"
STATUS_REVISED = "REVISED"
STATUS_BLOCKED = "BLOCKED_NEEDS_EVIDENCE"
STATUS_COMPAT = "COMPAT"
# 阶段 B：创作策略本身需要重新决策（策略层问题，正文不改写）
STATUS_NEEDS_STRATEGY_REVIEW = "NEEDS_STRATEGY_REVIEW"
# 已识别 must_fix（含内部泄露），但修订后正文仍含过程腔 → 不得当作审稿通过
STATUS_REVISION_INCOMPLETE = "REVISION_INCOMPLETE"

COMPARISON_MARKERS = (
    "对照表",
    "对比表",
    "对比清单",
    "做成对照",
    "做成对比",
    "三款对比",
    "横向对比",
    "对比一下",
)

_TITLE_RE = re.compile(r"《([^》]{1,40})》")
_MD_ROW_RE = re.compile(r"^\s*\|.+\|\s*$", re.M)


def _join_sources(*parts: str) -> str:
    chunks = []
    seen = set()
    for p in parts:
        s = (p or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        chunks.append(s)
    return "\n".join(chunks)


def empty_contract() -> Dict[str, Any]:
    return {
        "required_deliverable": "",
        "required_objects": [],
        "required_structure": "",
        "completeness_gate": "",
        "has_hard_requirements": False,
        "source_excerpt": "",
    }


def _uniq_keep_order(items: Sequence[str]) -> List[str]:
    out: List[str] = []
    seen = set()
    for x in items:
        t = (x or "").strip()
        if not t or t in seen:
            continue
        seen.add(t)
        out.append(t)
    return out


def extract_named_objects(text: str) -> List[str]:
    titles = _TITLE_RE.findall(text or "")
    return _uniq_keep_order(titles)


def looks_like_comparison_request(text: str) -> bool:
    s = text or ""
    return any(m in s for m in COMPARISON_MARKERS)


def build_review_contract(
    *,
    task_goal: str = "",
    content_angle: str = "",
    writing_constraints: str = "",
    aligned_intent_context: str = "",
    task_context: str = "",
    explicit: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """优先用前端显式契约；否则从**本次确认的创作要求**抽出对照表等硬性交付。

    P0：契约抽取**不读** task_context（其中常含账号风格/禁令参考）。
    账号 YAML 里的「不编造…对照表」等禁令不得被误判成用户要求交付对照表。
    ``task_context`` 参数保留仅为兼容旧调用签名，不参与硬性交付判定。
    """
    del task_context  # 兼容保留；硬性交付只看用户确认字段
    if isinstance(explicit, dict) and (
        explicit.get("has_hard_requirements") or explicit.get("required_deliverable")
    ):
        objects = explicit.get("required_objects") or []
        if not isinstance(objects, list):
            objects = []
        deliverable = str(explicit.get("required_deliverable") or "").strip()
        return {
            "required_deliverable": deliverable,
            "required_objects": _uniq_keep_order([str(x) for x in objects]),
            "required_structure": str(explicit.get("required_structure") or "").strip(),
            "completeness_gate": str(explicit.get("completeness_gate") or "").strip(),
            "has_hard_requirements": True,
            "source_excerpt": str(explicit.get("source_excerpt") or "")[:800],
        }

    source = _join_sources(
        task_goal, writing_constraints, content_angle, aligned_intent_context
    )
    if not looks_like_comparison_request(source):
        c = empty_contract()
        c["source_excerpt"] = source[:800]
        return c

    objects = extract_named_objects(source)
    return {
        "required_deliverable": "comparison_table",
        "required_objects": objects[:8],
        "required_structure": (
            "正文需出现可扫读的对照结构（Markdown 表，或按对象分行写清差异），"
            "覆盖全部点名对象。"
        ),
        "completeness_gate": (
            "每个指定对象至少有一条可核对的差异描述；材料不足以支撑的对象不得编造。"
        ),
        "has_hard_requirements": True,
        "source_excerpt": source[:800],
    }


def format_contract_for_prompt(contract: Optional[Dict[str, Any]]) -> str:
    if not contract or not contract.get("has_hard_requirements"):
        return "（无硬性结构契约；按原审查维度，不要为显得有用而强行挑结构问题。）"
    objects = "、".join(contract.get("required_objects") or []) or "（未点名具体对象）"
    return (
        f"交付类型：{contract.get('required_deliverable') or '未标明'}\n"
        f"必须覆盖对象：{objects}\n"
        f"结构要求：{contract.get('required_structure') or '—'}\n"
        f"完成门槛：{contract.get('completeness_gate') or '—'}"
    )


def draft_has_comparison_structure(body: str, objects: Sequence[str]) -> bool:
    text = body or ""
    objs = [o for o in objects if (o or "").strip()]
    md_rows = _MD_ROW_RE.findall(text)
    has_table = len(md_rows) >= 3 and text.count("|") >= 8
    if objs:
        covered = [o for o in objs if o in text]
        if len(covered) < len(objs):
            return False
        if has_table:
            return True
        # 按对象成段：名称后紧跟冒号/破折号/换行差异
        scored = 0
        for o in objs:
            if re.search(re.escape(o) + r"[^\n]{0,12}[：:\-—]", text):
                scored += 1
            elif text.count(o) >= 2:
                scored += 1
        return scored >= len(objs) and len(text) >= 80
    # 未点名对象：有对照表形态即算结构在
    return has_table


_NEG_NEAR = re.compile(r"(没有|未出现|未提供|缺少|并无|无法给出|不能编造|暂时无法)")


def has_positive_object_evidence(text: str, name: str) -> bool:
    """点名必须带可比较描述；「没有《X》」不算证据。"""
    raw = text or ""
    name = (name or "").strip()
    if not name or name not in raw:
        return False
    for m in re.finditer(re.escape(name), raw):
        left = raw[max(0, m.start() - 18) : m.start()]
        around = raw[max(0, m.start() - 10) : m.end() + 14]
        if _NEG_NEAR.search(left) or _NEG_NEAR.search(around):
            continue
        right = raw[m.end() : m.end() + 100]
        blob = re.sub(r"\s+", "", right)
        if len(blob) >= 12:
            return True
    return False


def evidence_gaps_for_objects(insights: str, objects: Sequence[str]) -> List[str]:
    text = insights or ""
    gaps: List[str] = []
    if not (text or "").strip() or text.strip() in ("（无线索）", "（无写作素材包，请仅依据上方分析生成）"):
        if objects:
            return [f"材料未提供「{o}」的可比较描述" for o in objects]
        return ["没有可用材料线索，无法支撑对照表中的具体差异"]
    for o in objects:
        name = (o or "").strip()
        if not name:
            continue
        if not has_positive_object_evidence(text, name):
            if name in text:
                gaps.append(f"「{name}」无可用比较描述（点名不足或仅出现在「没有/缺少」里）")
            else:
                gaps.append(f"材料未出现「{name}」")
    return gaps


def evaluate_completeness(
    *,
    draft_title: str,
    draft_body: str,
    contract: Optional[Dict[str, Any]],
    audience_insights: str = "",
) -> Dict[str, Any]:
    body = "\n".join([(draft_title or "").strip(), (draft_body or "").strip()])
    if not contract or not contract.get("has_hard_requirements"):
        return {
            "applies": False,
            "core_met": True,
            "evidence_sufficient": True,
            "missing_requirements": [],
            "missing_evidence": [],
        }
    deliverable = str(contract.get("required_deliverable") or "")
    objects = list(contract.get("required_objects") or [])
    missing_req: List[str] = []
    core_met = True
    if deliverable == "comparison_table":
        core_met = draft_has_comparison_structure(body, objects)
        if not core_met:
            cover = "、".join(objects) if objects else "用户点名的对比项"
            missing_req.append(f"缺少对照表/对照结构（需覆盖：{cover}）")
    gaps = evidence_gaps_for_objects(audience_insights, objects)
    # 对照表：至少两个对象都要有材料，否则不能安全补表
    evidence_ok = not gaps
    if deliverable == "comparison_table" and len(objects) >= 2:
        named_in_insights = [
            o for o in objects if has_positive_object_evidence(audience_insights or "", o)
        ]
        if len(named_in_insights) < 2:
            evidence_ok = False
            extra = "对照所需对象在材料中不足两款，无法安全补表"
            if extra not in gaps:
                gaps.append(extra)
    return {
        "applies": True,
        "core_met": core_met,
        "evidence_sufficient": evidence_ok,
        "missing_requirements": missing_req,
        "missing_evidence": gaps,
    }


def completeness_issue(completeness: Dict[str, Any], draft_body: str) -> Dict[str, str]:
    req = "；".join(completeness.get("missing_requirements") or []) or "核心交付未完成"
    return {
        "quote": (draft_body or "")[:48] or "（全文）",
        "issue_type": "completeness",
        "severity": "must_fix",
        "reason": req,
        "material_support": (
            "材料足以支撑补结构"
            if completeness.get("evidence_sufficient")
            else "材料不足以支撑：" + "；".join(completeness.get("missing_evidence") or [])
        ),
        "suggested_fix": (
            "只根据材料把对照结构补齐，禁止编造未出现的差异。"
            if completeness.get("evidence_sufficient")
            else "不要用措辞修补冒充完成；应标明缺哪些对象的比较证据。"
        ),
    }


def decide_review_status(
    *,
    contract: Optional[Dict[str, Any]],
    completeness: Dict[str, Any],
    changed: bool,
    blocked: bool,
    has_strategy_error: bool = False,
) -> str:
    # 策略层问题优先：策略不成立时，「材料是否支撑核心交付」的判断基准本身存疑
    if has_strategy_error:
        return STATUS_NEEDS_STRATEGY_REVIEW
    if blocked:
        return STATUS_BLOCKED
    if not contract or not contract.get("has_hard_requirements"):
        return STATUS_REVISED if changed else STATUS_PASS
    if completeness.get("applies") and not completeness.get("core_met"):
        if not completeness.get("evidence_sufficient"):
            return STATUS_BLOCKED
        return STATUS_REVISED if changed else STATUS_BLOCKED
    return STATUS_REVISED if changed else STATUS_PASS
