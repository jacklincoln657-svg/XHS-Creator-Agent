"""C 层：创作机会分析（A 整体讨论 + B 真实用户洞察 → 面向创作者的机会）。

## 定位

| 层 | 回答的问题 |
|---|---|
| A | 大家在讨论什么、争什么、以什么方式讨论 |
| B | 参与讨论的人处在什么处境、经历什么、在意什么 |
| **C** | **这些发现里，什么值得创作者去表达** |

C 不是 `content_opportunity` 的第二套实现：那个是「单篇 + 账号画像 → 可直接写作的选题」，
C 是**全语料**层面的机会发现，输出不带标题、结构、风格。

## 程序负责的事（不由模型决定）

- 输入编号（`A1` / `X1` / `P1` / `N1` / `B1`）：模型只能引用这些编号，程序负责反查。
- 证据坐标的合法性：必须落在 A/B 已给出的坐标并集内，且必须是该机会
  `derived_from` 所引用条目的坐标子集。
- 派生计数 `evidence_count` / `note_count` / `concentration`（**绝不采信模型**）。
- 输出是否完整：`finish_reason` 非正常结束 ⇒ 视为失败，不解析成成功。

## 判据的分级

只有**事实与证据**类问题是 violation（可判失败）。关系类型、篇幅、切入点形态、
是否属于四类关系之一，都是**分析指导与表达建议**，程序一律不判定。

## 不做的事

- 不改 A/B 的任何逻辑、Prompt 或判据。
- 不写 `session.exploration_report`。
"""

from __future__ import annotations

import re
import time
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from app.services.research.insight_a_stages import (
    SINGLE_SOURCE_REPEAT_RATIO,
    _emit,
    _invoke_json,
    parse_coord,
)
from app.services.research.insight_b_stages import StageError, brief_fields

PROMPT_C = "insight_creator_opportunity_prompt.txt"

#: C 的采样温度。与 A/B 一致：分析类任务不追求发散。
TEMP_C = 0.2

#: C 单次调用的默认输出 token 上限（由 `settings.insight_c_max_output_tokens` 覆盖）。
DEFAULT_C_MAX_OUTPUT_TOKENS = 32000
MAX_ATTEMPTS = 2

#: 疑似伪造统计数字：百分比，或「N 篇 / N 人 / N 位」这类凭空的计数断言。
#: ⚠️ 只拦最明显的形态：真正的判断仍由人做，程序不装作能校验所有措辞。
_FAKE_STATS = re.compile(r"\d+(?:\.\d+)?\s*[%％]|\d+\s*(?:篇|人|位|条笔记)")


class CValidationError(StageError):
    """C 输出违反结构或证据约束（带违规项与原始响应，供追溯）。"""

    def __init__(
        self,
        message: str,
        *,
        violations: Sequence[str],
        raw: str = "",
        finish_reason: str = "",
    ):
        super().__init__(message)
        self.violations = list(violations)
        self.raw = raw
        self.finish_reason = finish_reason

    def detail(self) -> Dict[str, Any]:
        return {
            "message": str(self),
            "violations": list(self.violations),
            "finish_reason": self.finish_reason,
            "raw_chars": len(self.raw),
            "raw_head": self.raw[:2000],
        }


# ── 输入渲染：给每个可引用条目一个稳定编号 ────────────────────────────


def _refs(refs: Any) -> str:
    items = [str(r) for r in (refs or []) if str(r).strip()]
    return "、".join(items) if items else "（无）"


def a_block(a_payload: Dict[str, Any]) -> str:
    """把 A2 的最终成果渲染成带编号的文本块。

    编号只在**本次 Prompt 内**有效，由 :func:`a_index` 与校验共用同一套规则。
    """
    a2 = a_payload.get("a2") or {}
    lines: List[str] = []

    overview = str(a2.get("overview") or "").strip()
    if overview:
        lines.append(f"整体面貌：{overview}")
    limitations = str(a2.get("limitations") or "").strip()
    if limitations:
        lines.append(f"证据范围与局限：{limitations}")
    lines.append("")

    lines.append("### 议题")
    topics = [t for t in (a2.get("topics") or []) if isinstance(t, dict)]
    for i, t in enumerate(topics, start=1):
        lines.append(
            f"A{i} | {t.get('name') or ''} | {t.get('relevance') or ''} | {t.get('description') or ''}"
        )
        if str(t.get("interpretation") or "").strip():
            lines.append(f"    综合：{t.get('interpretation')}")
        if t.get("evidence_refs"):
            lines.append(f"    证据：{_refs(t.get('evidence_refs'))}")
        if t.get("counter_evidence_refs"):
            lines.append(f"    反向证据：{_refs(t.get('counter_evidence_refs'))}")
    if not topics:
        lines.append("（本批没有保留任何议题）")

    axes = [x for x in (a2.get("controversy_axes") or []) if isinstance(x, dict)]
    lines.append("")
    lines.append("### 争议轴")
    for i, x in enumerate(axes, start=1):
        lines.append(f"X{i} | {x.get('axis') or ''} | {x.get('description') or ''}")
        for side in x.get("sides") or []:
            if not isinstance(side, dict):
                continue
            notes = "、".join(str(n) for n in (side.get("note_ids") or []))
            lines.append(f"    立场：{side.get('stance') or ''}（{notes}）")
        if x.get("evidence_refs"):
            lines.append(f"    证据：{_refs(x.get('evidence_refs'))}")
    if not axes:
        lines.append("（本批没有争议轴：不代表没有分歧，只表示没有达到跨来源断言的标准）")

    patterns = [p for p in (a2.get("discussion_patterns") or []) if isinstance(p, dict)]
    lines.append("")
    lines.append("### 讨论形态")
    for i, p in enumerate(patterns, start=1):
        lines.append(f"P{i} | {p.get('pattern') or ''} | {p.get('description') or ''}")
        if p.get("evidence_refs"):
            lines.append(f"    证据：{_refs(p.get('evidence_refs'))}")
    if not patterns:
        lines.append("（本批没有归纳出讨论形态）")

    phenomena = [n for n in (a2.get("notable_phenomena") or []) if isinstance(n, dict)]
    lines.append("")
    lines.append("### 特殊现象")
    for i, n in enumerate(phenomena, start=1):
        lines.append(f"N{i} | {n.get('description') or ''} | 为何值得注意：{n.get('why_notable') or ''}")
        if n.get("evidence_refs"):
            lines.append(f"    证据：{_refs(n.get('evidence_refs'))}")
    if not phenomena:
        lines.append("（本批没有特殊现象）")

    return "\n".join(lines).strip()


def b_block(b_payload: Dict[str, Any]) -> str:
    """把 B 的 `final_insights` 渲染成带编号的文本块。"""
    insights = [x for x in (b_payload.get("final_insights") or []) if isinstance(x, dict)]
    lines: List[str] = []
    for i, ins in enumerate(insights, start=1):
        lines.append(
            f"B{i} | {ins.get('level') or ''} | {ins.get('title') or ''}"
            + (f" | 状态：{ins.get('status')}" if ins.get("status") else "")
        )
        if str(ins.get("content") or "").strip():
            lines.append(f"    {ins.get('content')}")
        if str(ins.get("shared_ground") or "").strip():
            lines.append(f"    共同点：{ins.get('shared_ground')}")
        if str(ins.get("differences") or "").strip():
            lines.append(f"    差异：{ins.get('differences')}")
        if str(ins.get("tensions") or "").strip():
            lines.append(f"    张力：{ins.get('tensions')}")
    if not lines:
        lines.append("（本批没有可用的用户洞察）")
    return "\n".join(lines)


def build_c_prompt(
    template: str,
    a_payload: Dict[str, Any],
    b_payload: Dict[str, Any],
    brief: Dict[str, Any],
) -> str:
    """C 的完整 Prompt。占位符与 A/B 一致，另加 A、B 两个文本块。"""
    b = brief_fields(brief)
    return template.format(
        subject=b["subject"],
        task_goal=b["task_goal"],
        content_angle=b["content_angle"],
        a_block=a_block(a_payload),
        b_block=b_block(b_payload),
    )


# ── 可引用集合：编号 → 证据坐标 ────────────────────────────────────────


def _b_insight_coords(b_payload: Dict[str, Any]) -> Dict[str, Set[str]]:
    """B 的 Stage 1 洞察 → 证据坐标集合。

    `source_record_ids` 是记录下标，记录本身带 `(note_id, source_indices)`，
    所以坐标可以一路回溯到具体评论。
    """
    records = [r for r in (b_payload.get("records") or []) if isinstance(r, dict)]
    stage1 = b_payload.get("stage1") or {}
    out: Dict[str, Set[str]] = {}
    for note in stage1.get("notes") or []:
        if not isinstance(note, dict):
            continue
        note_id = str(note.get("note_id") or "")
        for k, ins in enumerate(note.get("insights") or [], start=1):
            if not isinstance(ins, dict):
                continue
            coords: Set[str] = set()
            for rid in ins.get("source_record_ids") or []:
                if not isinstance(rid, int) or rid < 0 or rid >= len(records):
                    continue
                rec = records[rid]
                rec_note = str(rec.get("note_id") or note_id)
                for idx in rec.get("source_indices") or []:
                    if isinstance(idx, int):
                        coords.add(f"{rec_note}#{idx}")
            out[f"{note_id[:8]}-i{k}"] = coords
    return out


#: 来源条目可展示字段的**顺序**与**名称**（A / B / C 共用一份）。
#: 只列分析内容本身；编号、状态、计数由外层单独呈现。
_FIELD_ORDER: Tuple[str, ...] = (
    "description",
    "interpretation",
    "content",
    "shared_ground",
    "differences",
    "tensions",
    "why",
    "angle",
    "what",
)

_FIELD_LABEL: Dict[str, str] = {
    "description": "描述",
    "interpretation": "综合",
    "content": "内容",
    "shared_ground": "共同点",
    "differences": "差异",
    "tensions": "张力",
    "what": "发现",
    "why": "为什么",
    "angle": "切入",
}


def _entry_fields(row: Dict[str, Any]) -> List[Dict[str, str]]:
    """条目 → 可展示的正文内容（有序、只取非空文本）。

    ⚠️ 这是**唯一**的字段抽取规则：A / B / C 共用，避免同一语义三套写法。
    只取分析内容，不取编号、状态、内部计数等元信息。
    """
    out: List[Dict[str, str]] = []
    for key in _FIELD_ORDER:
        value = row.get(key)
        if not isinstance(value, str):
            continue
        text = value.strip()
        if not text:
            continue
        out.append({"label": _FIELD_LABEL.get(key, key), "text": text})
    return out


def a_index(a_payload: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """A 的编号 → 条目（`A{n}` 议题 / `X{n}` 争议轴 / `P{n}` 形态 / `N{n}` 现象）。"""
    a2 = a_payload.get("a2") or {}
    out: Dict[str, Dict[str, Any]] = {}
    for prefix, key in (
        ("A", "topics"),
        ("X", "controversy_axes"),
        ("P", "discussion_patterns"),
        ("N", "notable_phenomena"),
    ):
        rows = [r for r in (a2.get(key) or []) if isinstance(r, dict)]
        for i, row in enumerate(rows, start=1):
            coords: Set[str] = set()
            for ref in row.get("evidence_refs") or []:
                note, idx = parse_coord(ref)
                if note and idx is not None:
                    coords.add(f"{note}#{idx}")
            for ref in row.get("counter_evidence_refs") or []:
                note, idx = parse_coord(ref)
                if note and idx is not None:
                    coords.add(f"{note}#{idx}")
            # ⚠️ `sides[].evidence_refs` **不计入** coords：
            #    `a_block` 只渲染立场文字与 note_ids，从不展示这些坐标 ⇒
            #    计入会让校验要求模型给出「它根本看不到」的坐标，
            #    产生无法避免的违规（真实运行已出现：X3 的坐标全部来自 sides，
            #    模型引用后被判「未随所引条目出现在输入中」）。
            out[f"{prefix}{i}"] = {
                "label": str(row.get("name") or row.get("axis") or row.get("pattern") or row.get("description") or ""),
                "coords": coords,
                "fields": _entry_fields(row),
            }
    return out


def b_index(b_payload: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """B 的编号 → 条目（`B{n}` = `final_insights` 的第 n 条）。"""
    resolved = _b_insight_coords(b_payload)
    out: Dict[str, Dict[str, Any]] = {}
    insights = [x for x in (b_payload.get("final_insights") or []) if isinstance(x, dict)]
    for i, ins in enumerate(insights, start=1):
        coords: Set[str] = set()
        for sid in ins.get("source_insight_ids") or []:
            coords.update(resolved.get(str(sid)) or set())
        if ins.get("insight_id"):
            coords.update(resolved.get(str(ins["insight_id"])) or set())
        out[f"B{i}"] = {
            "label": str(ins.get("title") or ""),
            "coords": coords,
            "fields": _entry_fields(ins),
        }
    return out


def allowed_c_evidence(
    a_payload: Dict[str, Any], b_payload: Dict[str, Any]
) -> Dict[str, Set[int]]:
    """C 可引用的坐标全集（按篇）：A 的条目坐标 ∪ B 的洞察回溯坐标。"""
    out: Dict[str, Set[int]] = {}
    for index in (a_index(a_payload), b_index(b_payload)):
        for item in index.values():
            for coord in item["coords"]:
                note, idx = parse_coord(coord)
                if note and idx is not None:
                    out.setdefault(note, set()).add(idx)
    return out


# ── 校验与派生计数 ────────────────────────────────────────────────────


def _derived_coords(
    derived: Dict[str, Any],
    index: Dict[str, Dict[str, Any]],
    where: str,
    violations: List[str],
) -> Set[str]:
    """把 `derived_from` 的编号反查成坐标集合，同时校验编号真实存在。"""
    coords: Set[str] = set()
    for key in ("a_topics", "a_axes", "a_patterns", "a_phenomena", "b_insights"):
        raw = derived.get(key)
        if raw is None:
            continue
        if not isinstance(raw, list):
            violations.append(f"{where}.derived_from.{key}: 不是数组")
            continue
        for ref in raw:
            ref = str(ref)
            item = index.get(ref)
            if item is None:
                violations.append(f"{where}.derived_from.{key}: 引用了不存在的编号 {ref!r}")
                continue
            coords.update(item["coords"])
    return coords


def validate_opportunities(
    result: Dict[str, Any],
    a_payload: Dict[str, Any],
    b_payload: Dict[str, Any],
) -> Tuple[List[str], List[str]]:
    """校验 C 的结构与证据，返回 `(violations, warnings)`。

    **violations（硬，只判事实与证据）**：`opportunities` 为空、`title`/`what`/`why` 缺失、
    `derived_from` 引用不存在的编号、证据坐标非法或不是 `derived_from` 坐标的子集、
    同一机会证据重复、疑似伪造统计数字。

    **warnings（软）**：单来源机会、`why` 与 A/B 原文高度相似（可能只是复述）。

    ⚠️ `title` 只校验「非空」，不校验措辞：它不是判据，是表达入口。
    """
    violations: List[str] = []
    warnings: List[str] = []

    merged_index: Dict[str, Dict[str, Any]] = {}
    merged_index.update(a_index(a_payload))
    merged_index.update(b_index(b_payload))

    opportunities = result.get("opportunities")
    if not isinstance(opportunities, list) or not opportunities:
        violations.append("opportunities 缺失或为空")
        opportunities = []

    for oi, opp in enumerate(opportunities, start=1):
        where = f"opportunities[{oi}]"
        if not isinstance(opp, dict):
            violations.append(f"{where}: 不是对象")
            continue
        for key in ("title", "what", "why"):
            value = opp.get(key)
            if not isinstance(value, str) or not value.strip():
                violations.append(f"{where}: {key} 缺失或为空")

        for key in ("title", "what", "why", "angle"):
            text = str(opp.get(key) or "")
            hit = _FAKE_STATS.search(text)
            if hit:
                violations.append(
                    f"{where}.{key}: 出现疑似统计断言 {hit.group(0)!r}（不得填写统计数字）"
                )

        derived = opp.get("derived_from")
        derived_coords: Set[str] = set()
        if derived is None:
            violations.append(f"{where}: derived_from 缺失")
        elif not isinstance(derived, dict):
            violations.append(f"{where}: derived_from 不是对象")
        else:
            derived_coords = _derived_coords(derived, merged_index, where, violations)
            if not any(
                derived.get(k)
                for k in ("a_topics", "a_axes", "a_patterns", "a_phenomena", "b_insights")
            ):
                violations.append(f"{where}: derived_from 没有引用任何条目")

        refs = opp.get("evidence_refs")
        if not isinstance(refs, list) or not refs:
            violations.append(f"{where}: evidence_refs 缺失或为空")
            refs = []
        seen: Set[str] = set()
        notes: Set[str] = set()
        for ref in refs:
            note, idx = parse_coord(ref)
            if not note or idx is None:
                violations.append(f"{where}.evidence_refs: 坐标格式非法 {ref!r}")
                continue
            coord = f"{note}#{idx}"
            if coord in seen:
                violations.append(f"{where}.evidence_refs: 坐标重复 {coord}")
                continue
            seen.add(coord)
            notes.add(note)
            if derived_coords and coord not in derived_coords:
                violations.append(
                    f"{where}.evidence_refs: {coord} 不是 derived_from 所引用条目的证据"
                )

        # ⚠️ 只提示，不判失败：单来源不等于错，但必须让人看见。
        if len(notes) <= 1 and notes:
            warnings.append(f"{where}: 只引用了 {len(notes)} 篇笔记的证据（单来源机会）")

        why = str(opp.get("why") or "")
        if why:
            corpus_text = [
                str(item.get("label") or "")
                for item in merged_index.values()
                if item.get("label")
            ]
            best = max(
                (SequenceMatcher(None, why, text).ratio() for text in corpus_text),
                default=0.0,
            )
            if best >= SINGLE_SOURCE_REPEAT_RATIO:
                warnings.append(
                    f"{where}: why 与 A/B 原文高度相似（{best:.2f} ≥ {SINGLE_SOURCE_REPEAT_RATIO}），"
                    "可能只是复述"
                )

    return violations, warnings


def attach_counts(opportunities: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """由程序写入 `evidence_count` / `note_count` / `concentration`（不采信模型）。"""
    out: List[Dict[str, Any]] = []
    for opp in opportunities:
        if not isinstance(opp, dict):
            continue
        row = dict(opp)
        refs = [r for r in (opp.get("evidence_refs") or []) if isinstance(r, str)]
        notes = {parse_coord(r)[0] for r in refs}
        notes.discard("")
        row["evidence_count"] = len(refs)
        row["note_count"] = len(notes)
        row["concentration"] = len(notes) == 1
        out.append(row)
    return out


def _violation_block(violations: Sequence[str]) -> str:
    """回灌「校验没通过」，要求只修这些具体问题。"""
    listed = "\n".join(f"- {v}" for v in violations)
    return (
        "\n\n---\n"
        "## 上一次输出未通过校验（必须修正）\n"
        f"共 {len(violations)} 项：\n"
        f"{listed}\n\n"
        "修正要求：\n"
        "- `derived_from` 里的编号**必须**是输入中出现过的编号"
        "（A 议题 / X 争议轴 / P 形态 / N 现象 / B 洞察），"
        "且键名要与编号前缀对应。\n"        "- `evidence_refs` 的坐标**必须逐字来自输入**：不得缩写 `note_id`，"
        "也不得引用 `derived_from` 未涉及条目的证据。\n"
        "- 不要写任何统计数字或百分比。\n"
        "保持原有语义与字段，不要省略字段。只输出 JSON，不要解释。"
    )


def _empty_block(
    a_payload: Dict[str, Any], b_payload: Dict[str, Any]
) -> str:
    """空机会时回灌：这批材料里哪些东西还没被用上。"""
    used_hint = []
    a2 = a_payload.get("a2") or {}
    if a2.get("topics"):
        used_hint.append(f"{len(a2['topics'])} 个议题")
    if a2.get("controversy_axes"):
        used_hint.append(f"{len(a2['controversy_axes'])} 条争议轴")
    if a2.get("notable_phenomena"):
        used_hint.append(f"{len(a2['notable_phenomena'])} 个特殊现象")
    b_count = len([x for x in (b_payload.get("final_insights") or []) if isinstance(x, dict)])
    if b_count:
        used_hint.append(f"{b_count} 条用户洞察")
    return (
        "\n\n---\n"
        "## 上一次没有产出任何机会（必须修正）\n"
        f"这批材料并非空白：{'、'.join(used_hint) or '（材料较少）'}。\n"
        "请重新审视：A 的讨论口径与 B 的用户处境之间，至少存在一处落差、补充或矛盾值得讲。\n"
        "至少输出一条机会。如果确实证据不足，请在 `why` 里如实说明依据有多弱，"
        "而不是留空。只输出 JSON，不要解释。"
    )


# ── 主流程 ───────────────────────────────────────────────────────────


def run_c(
    a_payload: Dict[str, Any],
    b_payload: Dict[str, Any],
    brief: Dict[str, Any],
    *,
    prompts: Dict[str, str],
    llm_factory,
    max_output_tokens: int = DEFAULT_C_MAX_OUTPUT_TOKENS,
    max_attempts: int = MAX_ATTEMPTS,
    checkpoint=None,
) -> Dict[str, Any]:
    """跑一次 C：一次调用 → 校验 → （必要时）回灌重试一次。

    空机会与语义违规都只重试一次，且**只在结果更好时采纳**，不盲目采信第二次。
    最终仍不合规则抛 :class:`CValidationError`（带违规项与原始响应）。
    """
    prompt = build_c_prompt(prompts[PROMPT_C], a_payload, b_payload, brief)
    _emit(
        checkpoint,
        stage="c",
        unit="opportunities",
        event="start",
        prompt_chars=len(prompt),
        max_output_tokens=int(max_output_tokens),
    )
    started = time.time()
    errors: List[Dict[str, Any]] = []
    try:
        result, finish, call_errors = _invoke_json(
            llm_factory,
            TEMP_C,
            prompt,
            max_tokens=max_output_tokens,
            max_attempts=max_attempts,
            require_complete=True,
        )
    except StageError as exc:
        # 截断 / 空正文 / JSON 不可解析：一律算 C 的失败，不伪装成功。
        _emit(
            checkpoint,
            stage="c",
            unit="opportunities",
            event="error",
            error=f"{type(exc).__name__}: {str(exc)[:300]}",
            seconds=round(time.time() - started, 1),
        )
        raise CValidationError(
            str(exc),
            violations=list(getattr(exc, "violations", None) or [str(exc)]),
            raw=str(getattr(exc, "raw", "") or ""),
            finish_reason=str(getattr(exc, "finish_reason", "") or ""),
        ) from exc
    errors.extend(call_errors)
    violations, warnings = validate_opportunities(result, a_payload, b_payload)

    if violations and max_attempts > 1:
        _emit(
            checkpoint,
            stage="c",
            unit="opportunities",
            event="retry",
            violations=len(violations),
        )
        retry_prompt = prompt + (
            _empty_block(a_payload, b_payload)
            if not (result.get("opportunities") or [])
            else _violation_block(violations)
        )
        try:
            retry_result, retry_finish, retry_errors = _invoke_json(
                llm_factory,
                TEMP_C,
                retry_prompt,
                max_tokens=max_output_tokens,
                max_attempts=1,
                require_complete=True,
            )
        except StageError as exc:
            # 重试本身失败（截断/不可解析）：保留第一次的结果与违规项，不吞掉原信息。
            errors.append({"type": type(exc).__name__, "error": str(exc)})
            retry_result = None
        if retry_result is not None:
            errors.extend(retry_errors)
            retry_violations, retry_warnings = validate_opportunities(
                retry_result, a_payload, b_payload
            )
            if len(retry_violations) <= len(violations):
                result, finish = retry_result, retry_finish
                violations, warnings = retry_violations, retry_warnings

    if violations:
        _emit(
            checkpoint,
            stage="c",
            unit="opportunities",
            event="error",
            violations=len(violations),
            seconds=round(time.time() - started, 1),
        )
        raise CValidationError(
            f"C 输出未通过校验（{len(violations)} 项）",
            violations=violations,
            raw=str(result)[:4000],
            finish_reason=finish,
        )

    opportunities = attach_counts(result.get("opportunities") or [])
    _emit(
        checkpoint,
        stage="c",
        unit="opportunities",
        event="ok",
        opportunities=len(opportunities),
        warnings=len(warnings),
        finish_reason=finish,
        seconds=round(time.time() - started, 1),
    )
    return {
        "summary": str(result.get("summary") or ""),
        "opportunities": opportunities,
        "warnings": warnings,
        "finish_reason": finish,
        "max_output_tokens": int(max_output_tokens),
        "retry_errors": [{k: v for k, v in e.items() if k != "raw"} for e in errors],
    }


__all__ = [
    "CValidationError",
    "DEFAULT_C_MAX_OUTPUT_TOKENS",
    "PROMPT_C",
    "TEMP_C",
    "a_block",
    "a_index",
    "allowed_c_evidence",
    "attach_counts",
    "b_block",
    "b_index",
    "build_c_prompt",
    "run_c",
    "validate_opportunities",
]
