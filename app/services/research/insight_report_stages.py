"""整理层：把 A / B / C 三份最终成果整理成一份可读的研究报告。

## 定位

| 层 | 回答的问题 |
|---|---|
| A | 大家在讨论什么、争什么、以什么方式讨论 |
| B | 参与讨论的人处在什么处境、经历什么、在意什么 |
| C | 这些发现里，什么值得创作者去表达 |
| **整理层** | **这三份成果合起来说明了什么，怎么讲给创作者听** |

整理层**不是**第四层分析：它不产生新结论，也不重做 C 的机会分析。
它只做四件事：理解、归纳、保留差异、重新组织。

## 输入白名单（只取最终成果）

| 层 | 取 | 不取 |
|---|---|---|
| A | `a2`（最终综合） | A1 按篇画像、分批台账、重试记录 |
| B | `final_insights` | 各阶段中间归纳、逐批原文 |
| C | `opportunities` | 校验告警明细、内部计数 |

组装由程序完成（:func:`build_report_prompt`），**不**把整个文件丢给模型。

## 程序负责的事（不由模型决定）

- 可引用编号（`A1` / `X1` / `P1` / `N1` / `B1` / `C1`）：模型只能引用这些编号，程序负责反查。
- `source_refs` 的编号必须真实存在于输入，且必须与编号前缀对应。
- `evidence_refs` 的坐标必须落在所引用条目的证据并集内。
- 各层运行状态（`ok` / `empty` / `failed` / `not_run`）：由程序判定，不由模型描述。
- 输出是否完整：`finish_reason` 非正常结束 ⇒ 视为失败。

## 不做的事

- 不改 A/B/C 的任何逻辑、Prompt 或判据。
- 不写 `session.exploration_report`（旧报告容器的迁移另行处理）。
"""

from __future__ import annotations

import copy
import json
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.services.research.insight_a_stages import (
    _emit,
    _invoke_json,
    parse_coord,
)
from app.services.research.insight_b_stages import OK_FINISH, StageError, brief_fields
from app.services.research.insight_c_stages import (
    _entry_fields,
    a_block,
    a_index,
    b_block,
    b_index,
)

PROMPT_REPORT = "insight_report_prompt.txt"

#: 整理层的采样温度。与 A/B/C 一致：整理不是创作，不需要发散。
TEMP_REPORT = 0.2

#: 单次调用的默认输出 token 上限（由 `settings.insight_report_max_output_tokens` 覆盖）。
DEFAULT_REPORT_MAX_OUTPUT_TOKENS = 32000
MAX_ATTEMPTS = 2

#: `source_refs` 允许的键 → 该键下合法的编号前缀。
_SOURCE_KEYS: Dict[str, Tuple[str, ...]] = {
    "a": ("A", "X", "P", "N"),
    "b": ("B",),
    "c": ("C",),
}

#: 各层状态的取值（**由程序判定**）。
STATE_OK = "ok"  # 有有效成果
STATE_EMPTY = "empty"  # 跑完了，但没有有效内容
STATE_FAILED = "failed"  # 跑了但失败
STATE_NOT_RUN = "not_run"  # 没有这份成果


class ReportValidationError(StageError):
    """整理层输出违反结构或来源约束（带违规项与原始响应，供追溯）。"""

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


# ── 各层状态：程序判定，三态可分 ──────────────────────────────────────


def layer_states(
    a_payload: Optional[Dict[str, Any]],
    b_payload: Optional[Dict[str, Any]],
    c_payload: Optional[Dict[str, Any]],
) -> Dict[str, str]:
    """各层状态的**唯一判定**（`ok` / `empty` / `failed` / `not_run`）。

    ⚠️ **必须区分**「失败」与「跑完但没有内容」：
    - `failed` ⇒ 这一层没能交付，报告里要如实说「未能完成」；
    - `empty` ⇒ 这一层跑完了，本次确实没有形成内容，不能说成「失败」。

    ## 判据来自各层**真实的交付语义**（已核对源码，不靠字段名猜测）

    | 层 | 完成标记 | 成果 | 说明 |
    |---|---|---|---|
    | A | `ok` | `a2` | `ok` 仅在 A2 成功时为真（`run_a_stages`）；A2 失败时 `a2=None` 且写 `a2_error`，**A1 仍保留** |
    | B | `summary.ok` | `final_insights` | `status` 是**逐条洞察**的状态，不是整层标记；B 只在三阶段跑完后才落盘 |
    | C | `ok` / `error` | `opportunities` | C 只在成功时落盘；失败时 `_run_c_layer` 直接返回而不写文件 |

    ⇒ **失败以各层自己的完成标记为准，内容只用于区分 `ok` 与 `empty`**。
    ⚠️ A 是唯一会「带着部分成果失败」的层（A1 成功、A2 失败）⇒ 有 `a2` 才算交付。
    """
    out: Dict[str, str] = {}

    # A：`ok` 是 A2 的完成标记；A2 失败时即使 A1 有成果也不算交付。
    if a_payload is None:
        out["a"] = STATE_NOT_RUN
    elif a_payload.get("ok") is False or str(a_payload.get("a2_error") or "").strip():
        out["a"] = STATE_FAILED
    elif a_payload.get("a2"):
        out["a"] = STATE_OK
    else:
        out["a"] = STATE_EMPTY

    # B：整层完成标记在 `summary.ok`（`status` 是逐条洞察的状态）。
    if b_payload is None:
        out["b"] = STATE_NOT_RUN
    elif isinstance(b_payload.get("summary"), dict) and b_payload["summary"].get("ok") is False:
        out["b"] = STATE_FAILED
    elif [x for x in (b_payload.get("final_insights") or []) if isinstance(x, dict)]:
        out["b"] = STATE_OK
    else:
        out["b"] = STATE_EMPTY

    # C：`ok` / `error` 是整层标记；失败时不落盘，但读取端仍要能识别。
    if c_payload is None:
        out["c"] = STATE_NOT_RUN
    elif c_payload.get("ok") is False or str(c_payload.get("error") or "").strip():
        out["c"] = STATE_FAILED
    elif [x for x in (c_payload.get("opportunities") or []) if isinstance(x, dict)]:
        out["c"] = STATE_OK
    else:
        out["c"] = STATE_EMPTY

    return out


_STATE_TEXT = {
    "a": "整体讨论",
    "b": "用户洞察",
    "c": "创作机会",
}

_STATE_HINT = {
    STATE_OK: "已完成",
    STATE_EMPTY: "已运行，本次没有形成内容",
    STATE_FAILED: "运行失败，本次没有可用成果",
    STATE_NOT_RUN: "未运行",
}


def status_block(states: Dict[str, str]) -> str:
    """把状态渲染成 Prompt 里的一段（**程序生成**，不让模型猜）。"""
    lines: List[str] = []
    for key in ("a", "b", "c"):
        state = states.get(key) or STATE_NOT_RUN
        lines.append(f"- {_STATE_TEXT[key]}：{_STATE_HINT.get(state, state)}")
    if any(s in (STATE_FAILED, STATE_EMPTY, STATE_NOT_RUN) for s in states.values()):
        lines.append(
            "   ⚠️ 缺失或为空的那一层，请在报告里**如实说明**，"
            "不要写成「没有相关发现」（那是另一件事）。"
        )
    return "\n".join(lines)


# ── 输入渲染：编号只在本次 Prompt 内有效 ─────────────────────────────


def c_block(c_payload: Dict[str, Any]) -> str:
    """把 C 的 `opportunities` 渲染成带编号的文本块。"""
    opps = [x for x in (c_payload.get("opportunities") or []) if isinstance(x, dict)]
    lines: List[str] = []
    for i, opp in enumerate(opps, start=1):
        lines.append(f"C{i} | {opp.get('title') or ''}")
        for key, label in (("what", "发现"), ("why", "为什么"), ("angle", "切入")):
            text = str(opp.get(key) or "").strip()
            if text:
                lines.append(f"    {label}：{text}")
    if not lines:
        lines.append("（本批没有形成创作机会）")
    return "\n".join(lines)


def c_index(c_payload: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """C 的编号 → 条目（`C{n}` = `opportunities` 的第 n 条）。"""
    out: Dict[str, Dict[str, Any]] = {}
    opps = [x for x in (c_payload.get("opportunities") or []) if isinstance(x, dict)]
    for i, opp in enumerate(opps, start=1):
        coords = set()
        for ref in opp.get("evidence_refs") or []:
            note, idx = parse_coord(ref)
            if note and idx is not None:
                coords.add(f"{note}#{idx}")
        out[f"C{i}"] = {
            "label": str(opp.get("title") or ""),
            "coords": coords,
            "fields": _entry_fields(opp),
        }
    return out


def merged_index(
    a_payload: Dict[str, Any],
    b_payload: Dict[str, Any],
    c_payload: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """全部可引用编号 → 条目（A/X/P/N、B、C 共用一套编号空间）。"""
    out: Dict[str, Dict[str, Any]] = {}
    out.update(a_index(a_payload))
    out.update(b_index(b_payload))
    out.update(c_index(c_payload))
    return out


def build_report_prompt(
    template: str,
    a_payload: Dict[str, Any],
    b_payload: Dict[str, Any],
    c_payload: Dict[str, Any],
    brief: Dict[str, Any],
) -> str:
    """整理层的完整 Prompt。占位符与 A/B/C 一致，另加三层文本块与状态块。"""
    b = brief_fields(brief)
    states = layer_states(a_payload, b_payload, c_payload)
    return template.format(
        subject=b["subject"],
        task_goal=b["task_goal"],
        content_angle=b["content_angle"],
        a_block=a_block(a_payload),
        b_block=b_block(b_payload),
        c_block=c_block(c_payload),
        status_block=status_block(states),
    )


# ── 校验 ────────────────────────────────────────────────────────────

#: 证据坐标的匹配式。`note_id` 是定长十六进制串，用前后断言避免截到更长的串。
_COORD_RE = r"(?<![0-9a-f])[0-9a-f]{24}#\d+"

#: 文本块里条目行的起始形式（`A1 | ...`、`B12 | ...`、`C2 | ...`）。
_ITEM_LINE_RE = r"^([AXPNBC]\d+) \|"


def _item_span_coords(text: str) -> Dict[str, set]:
    """文本块里**每个条目自己的区段内**出现过的坐标。

    ⚠️ 这是 H1 的关键：坐标出现在整份 Prompt 的**别处**，不代表模型知道它属于哪个条目
    （例如 B31 的坐标可能通过某个 A 条目被展示，但 B31 自己的区段里一个都没有）。
    因此必须按条目区段统计，不能取全局集合。
    """
    spans: Dict[str, set] = {}
    current: Optional[str] = None
    for line in str(text or "").splitlines():
        m = re.match(_ITEM_LINE_RE, line)
        if m:
            current = m.group(1)
            spans.setdefault(current, set())
            continue
        if current is None:
            continue
        spans[current].update(re.findall(_COORD_RE, line))
    return spans


def visible_by_item(
    a_payload: Dict[str, Any],
    b_payload: Dict[str, Any],
    c_payload: Dict[str, Any],
) -> Dict[str, set]:
    """条目编号 → 该条目在 Prompt 中**随之展示**的坐标集合。

    判据来自实际渲染出的文本（`a_block` / `b_block` / `c_block`），
    并与索引里的坐标取交集：区段里出现、但不属于该条目的坐标不算数。
    """
    index = merged_index(a_payload, b_payload, c_payload)
    spans: Dict[str, set] = {}
    for text in (a_block(a_payload), b_block(b_payload), c_block(c_payload)):
        spans.update(_item_span_coords(text))
    return {
        key: (item["coords"] & spans.get(key, set()))
        for key, item in index.items()
    }


def _check_source_refs(
    refs: Any,
    index: Dict[str, Dict[str, Any]],
    where: str,
    violations: List[str],
) -> Tuple[set, set]:
    """校验 `source_refs`，返回 `(被引用条目集合, 这些条目的证据坐标并集)`。"""
    items: set = set()
    coords: set = set()
    if refs is None:
        violations.append(f"{where}: source_refs 缺失")
        return items, coords
    if not isinstance(refs, dict):
        violations.append(f"{where}: source_refs 不是对象")
        return items, coords

    for key, raw in refs.items():
        if key not in _SOURCE_KEYS:
            violations.append(f"{where}.source_refs: 未知的键 {key!r}（只允许 a / b / c）")
            continue
        if raw is None:
            continue
        if not isinstance(raw, list):
            violations.append(f"{where}.source_refs.{key}: 不是数组")
            continue
        for ref in raw:
            ref = str(ref)
            item = index.get(ref)
            if item is None:
                violations.append(f"{where}.source_refs.{key}: 引用了不存在的编号 {ref!r}")
                continue
            if not ref.startswith(_SOURCE_KEYS[key]):
                allowed = " / ".join(f"{p}{{n}}" for p in _SOURCE_KEYS[key])
                violations.append(
                    f"{where}.source_refs.{key}: 编号 {ref!r} 不属于该键（应形如 {allowed}）"
                )
                continue
            items.add(ref)
            coords.update(item["coords"])

    if not items:
        violations.append(f"{where}.source_refs: 没有引用任何条目")
    return items, coords


def _check_evidence(
    refs: Any,
    allowed_coords: set,
    where: str,
    violations: List[str],
    visible_coords: Optional[set] = None,
) -> None:
    """校验 `evidence_refs`（坐标格式、重复、是否属于所引用条目、是否模型可见）。

    `visible_coords` 是本主题引用条目在 Prompt 中**实际展示**过的坐标并集（H1）：

    - 非空 ⇒ 必须给出至少一条证据（模型拿得到坐标却不给，视为证据链断裂）；
    - 为空 ⇒ 不判失败（只引用 B/C 时模型看不到坐标，不能要求它提供）。

    给出的每条坐标还必须落在 `visible_coords` 内：坐标真实存在不代表模型看见过。
    """
    require = bool(visible_coords)
    if refs is None:
        if require:
            violations.append(f"{where}.evidence_refs: 缺失（所引条目提供了可见证据坐标）")
        return
    if not isinstance(refs, list):
        violations.append(f"{where}.evidence_refs: 不是数组")
        return
    seen: set = set()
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
        if allowed_coords and coord not in allowed_coords:
            violations.append(
                f"{where}.evidence_refs: {coord} 不是 source_refs 所引用条目的证据"
            )
        elif require and coord not in visible_coords:
            violations.append(
                f"{where}.evidence_refs: {coord} 未随所引条目出现在输入中（模型不可见）"
            )
    if require and not seen:
        violations.append(f"{where}.evidence_refs: 为空（所引条目提供了可见证据坐标）")


#: 组织层文字的字段 → 长度上限（字）。超长只给 warning，不判失败。
_NARRATIVE_LIMITS = {"opening": 120, "lead": 160, "advice": 240}

#: 组织层文字里不允许出现的内容：条目编号与证据坐标。
_ITEM_REF_RE = re.compile(r"(?<![A-Za-z0-9])([AXPNBC]\d+)(?![0-9])")
_COORD_IN_TEXT_RE = re.compile(_COORD_RE)


def _check_narrative(
    text: Any,
    field: str,
    where: str,
    warnings: List[str],
) -> None:
    """组织层文字（opening / lead / closing）的轻量检查。

    ⚠️ 只检查可程序判断的部分：不得含条目编号或证据坐标，长度上限。
    **不判断**语义质量（是否重复、是否写成因果），那需要人工看真实报告。
    """
    value = str(text or "").strip()
    if not value:
        return
    if _ITEM_REF_RE.search(value):
        warnings.append(f"{where}.{field}: 含条目编号，应改成自然说法")
    if _COORD_IN_TEXT_RE.search(value):
        warnings.append(f"{where}.{field}: 含证据坐标，应改成自然说法")
    limit = _NARRATIVE_LIMITS[field]
    if len(value) > limit:
        warnings.append(f"{where}.{field}: 长度为 {len(value)} 字，超过建议上限 {limit}")


def validate_report(
    result: Dict[str, Any],
    a_payload: Dict[str, Any],
    b_payload: Dict[str, Any],
    c_payload: Dict[str, Any],
) -> Tuple[List[str], List[str]]:
    """校验整理层的结构与来源，返回 `(violations, warnings)`。

    **violations（硬，只判结构与来源）**：`sections` 为空、小节没有主题、
    `title` / `body` 缺失、`source_refs` 引用了不存在的编号或键前缀不符、
    证据坐标非法或不属于所引用条目、
    **H1：主题引用的条目在输入中提供了可见坐标时，必须给出可见的证据坐标**。

    **warnings（软）**：主题只引用了单一层、主题标题重复、有整组条目从未被引用。

    ⚠️ **不判定语义质量**：写得够不够好、够不够深刻，程序不做判断。
    """
    violations: List[str] = []
    warnings: List[str] = []

    index = merged_index(a_payload, b_payload, c_payload)
    visible = visible_by_item(a_payload, b_payload, c_payload)

    # 组织层文字：可选，只做轻量检查。
    _check_narrative(result.get("opening"), "opening", "report", warnings)
    advice = result.get("creator_advice")
    if isinstance(advice, list):
        if len([x for x in advice if str(x or "").strip()]) > 4:
            warnings.append("creator_advice: 超过 4 条，应挑最有意义的")
        for ai, item in enumerate(advice):
            _check_narrative(item, "advice", f"creator_advice[{ai}]", warnings)

    sections = result.get("sections")
    if not isinstance(sections, list) or not sections:
        violations.append("sections 缺失或为空")
        sections = []

    seen_titles: Dict[str, int] = {}
    cited: List[str] = []

    for si, section in enumerate(sections, start=1):
        where = f"sections[{si}]"
        if not isinstance(section, dict):
            violations.append(f"{where}: 不是对象")
            continue
        if not str(section.get("title") or "").strip():
            violations.append(f"{where}: title 缺失或为空")
        _check_narrative(section.get("lead"), "lead", where, warnings)

        themes = section.get("themes")
        if not isinstance(themes, list) or not themes:
            violations.append(f"{where}: themes 缺失或为空")
            continue

        for ti, theme in enumerate(themes, start=1):
            twhere = f"{where}.themes[{ti}]"
            if not isinstance(theme, dict):
                violations.append(f"{twhere}: 不是对象")
                continue
            for key in ("title", "body"):
                if not str(theme.get(key) or "").strip():
                    violations.append(f"{twhere}: {key} 缺失或为空")

            title = str(theme.get("title") or "").strip()
            if title:
                if title in seen_titles:
                    warnings.append(
                        f"{twhere}: 标题 {title!r} 与 {seen_titles[title]} 重复"
                    )
                else:
                    seen_titles[title] = twhere

            items, coords = _check_source_refs(
                theme.get("source_refs"), index, twhere, violations
            )
            cited.extend(items)
            visible_coords = set().union(*[visible.get(i, set()) for i in items]) if items else set()
            _check_evidence(
                theme.get("evidence_refs"),
                coords,
                twhere,
                violations,
                visible_coords=visible_coords,
            )

            layers = {ref[0] for ref in items}
            if len(layers) == 1 and layers:
                warnings.append(f"{twhere}: 只引用了单一层的条目（跨层整理可再考虑）")

    warnings.extend(_coverage_warnings(index, cited))
    return violations, warnings


#: 未覆盖提示里每组的编号前缀 → 组名（与 `merged_index` 的编号一致）。
_UNCOVERED_GROUPS: Tuple[Tuple[str, str], ...] = (
    ("A", "A 议题"),
    ("X", "A 争议轴"),
    ("P", "A 讨论形态"),
    ("N", "A 特殊现象"),
    ("B", "B 洞察"),
    ("C", "C 创作机会"),
)


def _coverage_warnings(
    index: Dict[str, Dict[str, Any]],
    cited: Sequence[str],
) -> List[str]:
    """列出**从未被任何主题引用**的条目。

    只提示，不算违规：报告不必逐条覆盖输入。
    它存在的理由是：C 是创作视角的取舍，不是材料重要性的筛选器；
    当大量 A/B 条目落在 C 的框架之外又全部未被引用时，
    需要能一眼看出来，而不是只能靠人工比对。
    """
    used = set(cited)
    out: List[str] = []
    for prefix, label in _UNCOVERED_GROUPS:
        keys = [k for k in index if k.startswith(prefix) and k[len(prefix):].isdigit()]
        if not keys:
            continue
        missing = [k for k in keys if k not in used]
        if not missing:
            continue
        shown = "、".join(missing[:12])
        more = f" 等 {len(missing)} 条" if len(missing) > 12 else ""
        out.append(f"未被任何主题引用：{label} {len(missing)}/{len(keys)}（{shown}{more}）")
    return out


def quality_metrics(
    result: Dict[str, Any],
    a_payload: Dict[str, Any],
    b_payload: Dict[str, Any],
    c_payload: Dict[str, Any],
) -> Dict[str, Any]:
    """报告的质量指标，**只记录、不判定**。

    ⚠️ 这些数字目前不参与交付判定，也不触发重试。它们的作用是让人能看出
    「一份通过了校验的报告到底发生了什么」，而不是只能靠人工逐份比对。

    数据全部来自已有的索引与主题字段，不额外调用模型。
    """
    index = merged_index(a_payload, b_payload, c_payload)
    themes = [
        t
        for s in (result.get("sections") or [])
        if isinstance(s, dict)
        for t in (s.get("themes") or [])
        if isinstance(t, dict)
    ]
    cited: List[str] = []
    theme_items: List[set] = []
    ev_total = 0
    ev_distinct: set = set()
    themes_with_evidence = 0
    for theme in themes:
        items = {
            str(ref)
            for refs in (theme.get("source_refs") or {}).values()
            for ref in (refs or [])
        }
        theme_items.append(items)
        cited.extend(sorted(items))
        evidence = [str(e) for e in (theme.get("evidence_refs") or []) if str(e).strip()]
        if evidence:
            themes_with_evidence += 1
        ev_total += len(evidence)
        ev_distinct.update(evidence)

    used = set(cited)
    coverage = {}
    for prefix, _label in _UNCOVERED_GROUPS:
        keys = [k for k in index if k.startswith(prefix) and k[len(prefix):].isdigit()]
        if keys:
            coverage[prefix] = {"cited": len([k for k in keys if k in used]), "total": len(keys)}

    # 主题两两之间引用集合的重合度（交集 / 较小集合）。n ≤ 数十，直接两两比较。
    overlap_40 = overlap_60 = 0
    for i in range(len(theme_items)):
        for j in range(i + 1, len(theme_items)):
            left, right = theme_items[i], theme_items[j]
            if not left or not right:
                continue
            ratio = len(left & right) / min(len(left), len(right))
            if ratio >= 0.4:
                overlap_40 += 1
            if ratio >= 0.6:
                overlap_60 += 1

    counts: Dict[str, int] = {}
    for ref in cited:
        counts[ref] = counts.get(ref, 0) + 1

    pure_n = sum(
        1 for items in theme_items if items and all(i.startswith("N") for i in items)
    )

    return {
        "theme_count": len(themes),
        "distinct_cited": len(used),
        "input_items": len(index),
        "coverage_by_layer": coverage,
        "themes_with_evidence": themes_with_evidence,
        "evidence_total": ev_total,
        "evidence_distinct": len(ev_distinct),
        "overlap_pairs_40": overlap_40,
        "overlap_pairs_60": overlap_60,
        "pure_n_themes": pure_n,
        "items_cited_more_than_once": len([k for k, v in counts.items() if v > 1]),
    }


# ── 主流程 ─────────────────────────────────────────────────────────


def _violation_block(violations: Sequence[str]) -> str:
    """回灌「校验没通过」，要求只修这些具体问题。"""
    listed = "\n".join(f"- {v}" for v in violations)
    return (
        "\n\n---\n"
        "## 上一次输出未通过校验（必须修正）\n"
        f"共 {len(violations)} 项：\n"
        f"{listed}\n\n"
        "修正要求：\n"
        "- `source_refs` 里的编号**必须**是输入中出现过的编号，且键与编号前缀对应"
        "（`a` 用 A/X/P/N，`b` 用 B，`c` 用 C）。\n"
        "- `evidence_refs` 的坐标**必须逐字来自输入**，且必须属于 `source_refs` 引用的条目。\n"
        "- 每个小节至少一个主题，每个主题都要有 `title` 和 `body`。\n"
        "保持原有语义与字段，不要省略字段。只输出 JSON，不要解释。"
    )


def _patch_block(
    result: Dict[str, Any],
    targets: Dict[str, List[str]],
    hints: Dict[str, Dict[str, List[str]]],
) -> str:
    """回灌「原报告 + 违规位置 + 该主题可用的证据坐标」，要求只返回需要改的主题。

    与 :func:`_violation_block` 的区别：这里把**上一次的输出**也给模型，
    所以它是在原文上定点修改，而不是重新写一篇。
    """
    lines: List[str] = []
    for where, vs in targets.items():
        lines.append(f"- {where}")
        for v in vs:
            lines.append(f"    {v}")
        hint = hints.get(where) or {}
        if hint.get("allowed"):
            lines.append(f"    所引条目的证据坐标（可从中选）：{'、'.join(hint['allowed'])}")
        if hint.get("visible"):
            lines.append(f"    其中在输入里实际展示过的：{'、'.join(hint['visible'])}")
    original = json.dumps(result, ensure_ascii=False, indent=2)
    return (
        "\n\n---\n"
        "## 上一次输出未通过校验（只需定点修正）\n"
        "上一次的完整输出如下：\n"
        "```json\n"
        f"{original}\n"
        "```\n\n"
        "需要修正的主题：\n"
        + "\n".join(lines)
        + "\n\n"
        "修正要求：\n"
        "- **优先**只输出需要修改的主题，格式为 `{\"sections[<i>].themes[<j>]\": {\"字段\": 新值}}`（i、j 从 1 开始）。\n"
        "- 只允许修改 `evidence_refs` 与 `source_refs` 这两个字段。\n"
        "- `evidence_refs` 的坐标必须逐字来自上面列出的坐标，且必须属于该主题 `source_refs` 引用的条目。\n"
        "- 不要为了通过校验而随意增加来源：只有当材料确实属于该主题时才补 `source_refs`。\n"
        "- 如果定点修改不足以修正，就输出**完整**的报告 JSON（保持原有语义与字段，不要省略条目）。\n"
        "只输出 JSON，不要解释。"
    )


def _theme_targets(violations: Sequence[str]) -> Dict[str, List[str]]:
    """把可定位到主题的违规按主题归并；不可定位的违规不进入定点修补。"""
    out: Dict[str, List[str]] = {}
    for v in violations:
        m = re.match(r"(sections\[\d+\]\.themes\[\d+\])\.(\w+)", v)
        if not m:
            continue
        out.setdefault(m.group(1), []).append(v)
    return out


def _theme_hints(
    result: Dict[str, Any],
    targets: Sequence[str],
    index: Dict[str, Dict[str, Any]],
    visible: Dict[str, set],
) -> Dict[str, Dict[str, List[str]]]:
    """为每个待修主题算出「所引条目的证据坐标」与「其中可见的坐标」。"""
    hints: Dict[str, Dict[str, List[str]]] = {}
    for where in targets:
        m = re.match(r"sections\[(\d+)\]\.themes\[(\d+)\]", where)
        if not m:
            continue
        try:
            theme = result["sections"][int(m.group(1)) - 1]["themes"][int(m.group(2)) - 1]
        except (KeyError, IndexError, TypeError):
            continue
        items = {
            str(ref)
            for refs in (theme.get("source_refs") or {}).values()
            for ref in (refs or [])
        } if isinstance(theme.get("source_refs"), dict) else set()
        allowed = set().union(*[index.get(i, {}).get("coords", set()) for i in items]) if items else set()
        seen = set().union(*[visible.get(i, set()) for i in items]) if items else set()
        hints[where] = {
            "allowed": sorted(allowed & seen) or sorted(allowed),
            "visible": sorted(seen),
        }
    return hints


#: 定点修补允许修改的字段。
_PATCHABLE_FIELDS = ("evidence_refs", "source_refs")


def _apply_theme_patches(
    result: Dict[str, Any],
    patches: Any,
    targets: Sequence[str],
) -> Optional[Dict[str, Any]]:
    """把模型返回的主题补丁合并回原报告；越权或格式不对时返回 ``None``。

    只允许改 `targets` 里列出的主题，且只允许改 :data:`_PATCHABLE_FIELDS`。
    """
    if not isinstance(patches, dict) or not patches:
        return None
    allowed = set(targets)
    merged = copy.deepcopy(result)
    for where, fields in patches.items():
        if where not in allowed or not isinstance(fields, dict):
            return None
        m = re.match(r"sections\[(\d+)\]\.themes\[(\d+)\]", str(where))
        if not m:
            return None
        try:
            theme = merged["sections"][int(m.group(1)) - 1]["themes"][int(m.group(2)) - 1]
        except (KeyError, IndexError, TypeError):
            return None
        if not isinstance(theme, dict):
            return None
        for key, value in fields.items():
            if key not in _PATCHABLE_FIELDS:
                return None
            theme[key] = value
    # 越权保护：除被授权的位置外，其余内容必须与原文完全一致。
    for si, section in enumerate(result.get("sections") or [], start=1):
        for ti, theme in enumerate(section.get("themes") or [], start=1):
            where = f"sections[{si}].themes[{ti}]"
            if where in allowed:
                continue
            if theme != merged["sections"][si - 1]["themes"][ti - 1]:
                return None
    return merged


def run_report(
    a_payload: Dict[str, Any],
    b_payload: Dict[str, Any],
    c_payload: Dict[str, Any],
    brief: Dict[str, Any],
    *,
    prompts: Dict[str, str],
    llm_factory,
    max_output_tokens: int = DEFAULT_REPORT_MAX_OUTPUT_TOKENS,
    max_attempts: int = MAX_ATTEMPTS,
    checkpoint=None,
) -> Dict[str, Any]:
    """跑一次整理层：一次调用 → 校验 → （必要时）回灌重试一次。

    重试结果**只在违规更少时采纳**，不盲目采信第二次。
    最终仍不合规则抛 :class:`ReportValidationError`（带违规项与原始响应）。
    """
    prompt = build_report_prompt(prompts[PROMPT_REPORT], a_payload, b_payload, c_payload, brief)
    states = layer_states(a_payload, b_payload, c_payload)
    _emit(
        checkpoint,
        stage="report",
        unit="sections",
        event="start",
        prompt_chars=len(prompt),
        max_output_tokens=int(max_output_tokens),
        layer_states=states,
    )
    started = time.time()
    errors: List[Dict[str, Any]] = []
    try:
        result, finish, call_errors = _invoke_json(
            llm_factory,
            TEMP_REPORT,
            prompt,
            max_tokens=max_output_tokens,
            max_attempts=max_attempts,
            require_complete=True,
        )
    except StageError as exc:
        _emit(
            checkpoint,
            stage="report",
            unit="sections",
            event="error",
            error=f"{type(exc).__name__}: {str(exc)[:300]}",
            seconds=round(time.time() - started, 1),
        )
        raise ReportValidationError(
            str(exc),
            violations=list(getattr(exc, "violations", None) or [str(exc)]),
            raw=str(getattr(exc, "raw", "") or ""),
            finish_reason=str(getattr(exc, "finish_reason", "") or ""),
        ) from exc
    errors.extend(call_errors)

    violations, warnings = validate_report(result, a_payload, b_payload, c_payload)

    # 定点修补：只处理能定位到具体主题的违规，避免为一两处问题重写整篇。
    # 修补最多一次；越权、无法解析或违规未减少时都不采纳，退回下面的整篇重试。
    targets = _theme_targets(violations)
    if targets:
        _emit(
            checkpoint,
            stage="report",
            unit="sections",
            event="retry",
            violations=len(violations),
            patch_themes=len(targets),
        )
        index = merged_index(a_payload, b_payload, c_payload)
        visible = visible_by_item(a_payload, b_payload, c_payload)
        patch_prompt = prompt + _patch_block(result, targets, _theme_hints(result, targets, index, visible))
        try:
            patches, patch_finish, patch_errors = _invoke_json(
                llm_factory,
                TEMP_REPORT,
                patch_prompt,
                max_tokens=max_output_tokens,
                max_attempts=1,
                require_complete=True,
            )
        except StageError as exc:
            errors.append({"type": type(exc).__name__, "error": str(exc)})
            patches = None
        if patches is not None:
            errors.extend(patch_errors)
            # 先按「主题补丁」理解；不是补丁格式时，把它当作整篇报告看待。
            patched = _apply_theme_patches(result, patches, list(targets)) or patches
            patched_violations, patched_warnings = validate_report(
                patched, a_payload, b_payload, c_payload
            )
            if patch_finish in OK_FINISH and len(patched_violations) < len(violations):
                result, finish = patched, patch_finish
                violations, warnings = patched_violations, patched_warnings

    # 定点修补已经用掉重试机会：不奏效就保留原报告，不再整篇重写。
    # 只有完全不可定位的违规（没有 targets）才走下面的整篇重试。
    if violations and max_attempts > 1 and not targets:
        _emit(
            checkpoint,
            stage="report",
            unit="sections",
            event="retry",
            violations=len(violations),
        )
        retry_prompt = prompt + _violation_block(violations)
        try:
            retry_result, retry_finish, retry_errors = _invoke_json(
                llm_factory,
                TEMP_REPORT,
                retry_prompt,
                max_tokens=max_output_tokens,
                max_attempts=1,
                require_complete=True,
            )
        except StageError as exc:
            # 重试本身失败：保留第一次的结果与违规项，不吞掉原信息。
            errors.append({"type": type(exc).__name__, "error": str(exc)})
            retry_result = None
        if retry_result is not None:
            errors.extend(retry_errors)
            retry_violations, retry_warnings = validate_report(
                retry_result, a_payload, b_payload, c_payload
            )
            # ⚠️ 只有违规**真正减少**才替换原结果：
            #    违规数相等时，重试可能是「同样多的问题、更差的内容」。
            #    替换前还要求重试结果正常结束，不依赖 require_complete 的隐含保证。
            if retry_finish in OK_FINISH and len(retry_violations) < len(violations):
                result, finish = retry_result, retry_finish
                violations, warnings = retry_violations, retry_warnings

    if violations:
        _emit(
            checkpoint,
            stage="report",
            unit="sections",
            event="error",
            violations=len(violations),
            seconds=round(time.time() - started, 1),
        )
        raise ReportValidationError(
            f"整理层输出未通过校验（{len(violations)} 项）",
            violations=violations,
            raw=str(result)[:4000],
            finish_reason=finish,
        )

    sections = [s for s in (result.get("sections") or []) if isinstance(s, dict)]
    theme_count = sum(len([t for t in (s.get("themes") or []) if isinstance(t, dict)]) for s in sections)
    _emit(
        checkpoint,
        stage="report",
        unit="sections",
        event="ok",
        sections=len(sections),
        themes=theme_count,
        warnings=len(warnings),
        finish_reason=finish,
        seconds=round(time.time() - started, 1),
    )
    return {
        "opening": str(result.get("opening") or ""),
        "summary": str(result.get("summary") or ""),
        "sections": sections,
        "creator_advice": [
            str(x) for x in (result.get("creator_advice") or []) if str(x).strip()
        ],
        "open_questions": [
            str(x) for x in (result.get("open_questions") or []) if str(x).strip()
        ],
        "limitations": [str(x) for x in (result.get("limitations") or []) if str(x).strip()],
        "warnings": warnings,
        "quality_metrics": quality_metrics(result, a_payload, b_payload, c_payload),
        "layer_states": states,
        "finish_reason": finish,
        "max_output_tokens": int(max_output_tokens),
        "retry_errors": [{k: v for k, v in e.items() if k != "raw"} for e in errors],
    }


__all__ = [
    "DEFAULT_REPORT_MAX_OUTPUT_TOKENS",
    "PROMPT_REPORT",
    "ReportValidationError",
    "STATE_EMPTY",
    "STATE_FAILED",
    "STATE_NOT_RUN",
    "STATE_OK",
    "TEMP_REPORT",
    "build_report_prompt",
    "c_block",
    "c_index",
    "layer_states",
    "merged_index",
    "quality_metrics",
    "run_report",
    "status_block",
    "validate_report",
    "visible_by_item",
]
