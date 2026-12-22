"""整理层报告的**读取端**：把 `report_layer.json` 组装成可渲染的视图数据。

## 定位

只读。**不生成报告、不调用模型、不写任何文件。**

数据来源（**全部限于同一个 `run_id` 目录**）：

    data/raw/research_runs/{run_id}/
        report_layer.json    主报告（必需）
        request.json         研究简报（概览用，缺失即隐藏）
        status.json          本次运行状态（概览用，缺失即隐藏）
        a_layer.json         A 层成果（来源标签 + 语料底数）
        b_layer.json         B 层成果（来源标签）
        c_layer.json         C 层成果（来源标签）

## ⚠️ 不 fallback

某个文件缺失 ⇒ 该部分显示为「无」，**绝不**去别的 run 目录或实验目录找相似数据。
否则会出现「报告与研究范围不匹配」而不自知。

## 三层信息必须分开

| 层 | 字段 | 含义 |
|---|---|---|
| 研究发现 | `sections[].themes[].body` | 看到了什么 |
| 来源材料 | `source_refs` → `merged_index` | 综合了哪些分析条目 |
| 原始证据 | `evidence_refs` | 原始评论坐标（**主题级**，不与来源逐条对应） |
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.services.research.insight_report_stages import (
    _STATE_HINT,
    _STATE_TEXT,
    merged_index,
)
from app.services.research.insight_report_store import (
    load_report_layer,
    report_layer_path,
)
from app.services.research.run_store import run_dir

#: 编号前缀 → 用户可读类别（与 `_SOURCE_KEYS` 的编号空间一致）。
#: ⚠️ 按**前缀**取，不按 `source_refs` 的 `a/b/c` 键取：
#: `a` 组里同时包含 A/X/P/N 四种材料。
REF_KIND_LABEL: Dict[str, str] = {
    "A": "整体讨论",
    "X": "争议轴",
    "P": "讨论形态",
    "N": "特殊现象",
    "B": "用户洞察",
    "C": "创作机会",
}

#: `source_refs` 的分组键 → 分组标题（外层结构）。
SOURCE_GROUP_LABEL: Dict[str, str] = {
    "a": "整体讨论",
    "b": "用户洞察",
    "c": "创作机会",
}


#: run 级状态文案（`status.json.status`）。⚠️ 与 `layer_states` 是两件事。
RUN_STATUS_LABEL: Dict[str, str] = {
    "queued": "排队中",
    "running": "进行中",
    "succeeded": "已完成",
    "partial": "部分完成",
    "failed": "失败",
    "interrupted": "已中断",
}

_EVIDENCE_MISSING_REASON = "该证据坐标在本次语料中已找不到原文"


def session_run_ids(session: Dict[str, Any]) -> List[str]:
    """本 Session 关联的全部 run id（去重、保序）。

    口径与 `research_read_service._session_run_ids` 一致：
    `material_refs.run_ids` ∪ `material_refs.run_id` ∪ `session.run_ids`。
    """
    refs = session.get("material_refs") if isinstance(session.get("material_refs"), dict) else {}
    ordered: List[str] = []
    seen = set()

    def _push(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            ordered.append(text)

    for raw in refs.get("run_ids") or []:
        _push(raw)
    _push(refs.get("run_id"))
    for raw in session.get("run_ids") or []:
        _push(raw)
    return ordered


def report_run_id_of(session: Dict[str, Any]) -> str:
    """报告归属的 run id（`report_run_id`）。

    ⚠️ 这是**唯一**的报告定位依据：报告一旦生成就固定归属该 run，
    之后不再依赖「扫描目录」或「猜最新 run」。
    """
    return str((session or {}).get("report_run_id") or "").strip()


def latest_run_id(session: Dict[str, Any]) -> str:
    """本 Session 的 run id（**只选一个**，不跨 run 找报告）。

    优先 `report_run_id`（报告已生成 ⇒ 归属固定）；
    否则优先 `active_run_id`，再退回最后一个关联 run。
    """
    reported = report_run_id_of(session)
    if reported:
        return reported
    ordered = session_run_ids(session)
    active = str(session.get("active_run_id") or "").strip()
    if active:
        return active
    return ordered[-1] if ordered else ""


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    """读一个 JSON 对象；缺失或损坏 ⇒ `None`（调用方按「无」处理）。"""
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _kind_of(ref: str) -> str:
    """编号 → 前缀（`A7` → `A`，`B19` → `B`）。"""
    head = str(ref or "").strip()[:1].upper()
    return head if head in REF_KIND_LABEL else ""


def _ref_items(
    refs: Any,
    index: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """`source_refs` 的一组编号 → `[{ref, kind, kind_label, label, fields}]`。

    `label` 取 `merged_index` 的条目标题，`fields` 取该条目的真实分析内容；
    索引里没有 ⇒ 两者都留空（**不猜、不臆造**）。
    """
    out: List[Dict[str, Any]] = []
    for raw in refs or []:
        ref = str(raw or "").strip()
        if not ref:
            continue
        kind = _kind_of(ref)
        entry = index.get(ref) or {}
        out.append(
            {
                "ref": ref,
                "kind": kind,
                "kind_label": REF_KIND_LABEL.get(kind, ""),
                "label": str(entry.get("label") or ""),
                # ⚠️ 原样转发已保存的分析内容，不由前端按标题补写。
                "fields": [
                    {"label": str(f.get("label") or ""), "text": str(f.get("text") or "")}
                    for f in (entry.get("fields") or [])
                    if isinstance(f, dict) and str(f.get("text") or "").strip()
                ],
            }
        )
    return out


def _source_groups(
    source_refs: Any,
    index: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """外层按 a/b/c 分组，组内保留各自前缀（A/X/P/N/B/C）。空组不返回。"""
    if not isinstance(source_refs, dict):
        return []
    groups: List[Dict[str, Any]] = []
    for key in ("a", "b", "c"):
        items = _ref_items(source_refs.get(key), index)
        if not items:
            continue
        groups.append(
            {"key": key, "label": SOURCE_GROUP_LABEL.get(key, key), "items": items}
        )
    return groups


def _paragraphs(body: str) -> List[str]:
    """正文分段：**只按空行**切。

    ⚠️ 不按句号、字数或固定段数切 —— 当前正文本就是完整的一段论述。
    """
    text = str(body or "").replace("\r\n", "\n").strip()
    if not text:
        return []
    parts = [p.strip() for p in text.split("\n\n")]
    return [p for p in parts if p]


def _evidence_items(
    evidence: List[str],
    notes: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """把证据坐标解析成可展示的条目（笔记标题 + 评论原文）。

    ⚠️ 只做「定位」，不重新分析：坐标 `note_id#序号` 的序号就是该篇评论数组下标，
    与 `insight_corpus` 的位置索引口径一致。解析不到就如实标记，绝不猜。
    """
    items: List[Dict[str, Any]] = []
    for coord in evidence:
        note_id, _, raw_index = coord.partition("#")
        note = notes.get(note_id)
        comments = list(getattr(note, "comments", None) or [])
        entry: Dict[str, Any] = {
            "locator": coord,
            "note_id": note_id,
            "note_title": str(getattr(note, "title", "") or ""),
            # 原笔记地址：仅用于让读者跳回来源，不取正文、不重新采集。
            "note_url": str(getattr(note, "url", "") or ""),
            "available": False,
            "text": "",
        }
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            index = -1
        if note is not None and 0 <= index < len(comments):
            entry["available"] = True
            entry["text"] = str(comments[index])
        items.append(entry)
    return items


def _note_comments(root: Path) -> Dict[str, Any]:
    """本次 run 的评论语料（`note_id` → 笔记）。

    ⚠️ **复用** :func:`load_insight_corpus`：证据坐标的序号是语料里的位置索引，
    用同一套解析才能保证口径一致。语料缺失 ⇒ 返回空字典，报告本身照常返回。
    """
    from app.services.research.insight_corpus import load_insight_corpus

    try:
        corpus = load_insight_corpus(root.name, runs_dir=root.parent, min_comments=0)
    except (FileNotFoundError, ValueError, TypeError):
        return {}
    return {note.note_id: note for note in corpus.notes}


def _layer_state_rows(states: Any) -> List[Dict[str, str]]:
    """`layer_states` → 展示行。⚠️ 只含 a/b/c，整理层不另造状态。"""
    if not isinstance(states, dict):
        return []
    rows: List[Dict[str, str]] = []
    for key in ("a", "b", "c"):
        state = str(states.get(key) or "not_run")
        rows.append(
            {
                "key": key,
                "label": _STATE_TEXT.get(key, key),
                "state": state,
                "state_label": _STATE_HINT.get(state, state),
            }
        )
    return rows


def _overview(
    run_id: str,
    root: Path,
    report: Dict[str, Any],
) -> Dict[str, Any]:
    """研究概览：从**同一 run** 的其它文件补齐，缺哪个就少哪个。"""
    brief = (((_read_json(root / "request.json") or {}).get("research_brief")) or {})
    status = _read_json(root / "status.json") or {}
    a_layer = _read_json(root / "a_layer.json") or {}
    coverage = a_layer.get("coverage") if isinstance(a_layer.get("coverage"), dict) else {}

    # ⚠️ 主数字用「实际进入分析」的语料，不是召回 / 采集入选。
    corpus: Dict[str, int] = {}
    for key in ("notes", "comments"):
        if coverage.get(key) is not None:
            corpus[key] = int(coverage.get(key) or 0)

    # 采集过程数字：折叠显示，不与语料并列。
    progress = status.get("progress") if isinstance(status.get("progress"), dict) else {}
    collection: Dict[str, int] = {}
    for key, src in (("recalled", progress.get("recalled")), ("accepted_notes", status.get("count"))):
        if src is not None:
            collection[key] = int(src or 0)
    for key in ("dropped_notes", "dropped_comments"):
        if coverage.get(key) is not None:
            collection[key] = int(coverage.get(key) or 0)

    run_status = str(status.get("status") or "")
    return {
        "run_id": run_id,
        "subject": str(brief.get("subject") or ""),
        "task_goal": str(brief.get("task_goal") or ""),
        "content_angle": str(brief.get("content_angle") or ""),
        "search_keywords": [str(x) for x in (brief.get("search_keywords") or []) if str(x).strip()],
        "corpus": corpus,
        "collection": collection,
        "run_status": run_status,
        "run_status_label": RUN_STATUS_LABEL.get(run_status, run_status),
        "run_message": str(status.get("research_message") or ""),
        "finished_at": str(status.get("finished_at") or ""),
        "saved_at": str(report.get("saved_at") or ""),
    }


def build_report_view(run_id: str) -> Dict[str, Any]:
    """读取并组装一份可渲染的报告视图。

    ⚠️ 只读 `data/raw/research_runs/{run_id}/`；`report_layer.json` 缺失时抛
    :class:`FileNotFoundError`（调用方显示「暂无报告」，**不要** fallback）。
    """
    root = run_dir(run_id)
    report = load_report_layer(run_id)  # 缺失 ⇒ FileNotFoundError

    # 来源标签索引：缺层就少标签，但报告本身照常返回。
    index: Dict[str, Dict[str, Any]] = {}
    from app.services.research.insight_a_layer_store import load_a_layer
    from app.services.research.insight_b_layer_store import load_b_layer
    from app.services.research.insight_c_layer_store import load_c_layer

    try:
        index = merged_index(
            load_a_layer(run_id), load_b_layer(run_id), load_c_layer(run_id)
        )
    except (FileNotFoundError, ValueError):
        # 某一层缺失或损坏 ⇒ 只是没有标签，报告本身照常返回。
        index = {}

    sections: List[Dict[str, Any]] = []
    notes = _note_comments(root)
    for si, section in enumerate(report.get("sections") or [], start=1):
        if not isinstance(section, dict):
            continue
        themes: List[Dict[str, Any]] = []
        for theme in section.get("themes") or []:
            if not isinstance(theme, dict):
                continue
            evidence = [str(e) for e in (theme.get("evidence_refs") or []) if str(e).strip()]
            items = _evidence_items(evidence, notes)
            resolvable = any(it["available"] for it in items)
            themes.append(
                {
                    "title": str(theme.get("title") or ""),
                    "paragraphs": _paragraphs(theme.get("body")),
                    "source_groups": _source_groups(theme.get("source_refs"), index),
                    "evidence_count": len(evidence),
                    # 能定位到原文就开放入口；否则如实说明原因，不显示假入口。
                    "evidence_available": resolvable,
                    "evidence_reason": "" if resolvable else _EVIDENCE_MISSING_REASON,
                    "evidence_items": items,
                }
            )
        sections.append(
            {
                "index": si,
                "title": str(section.get("title") or ""),
                "lead": str(section.get("lead") or ""),
                "themes": themes,
            }
        )

    return {
        "available": True,
        "run_id": str(report.get("run_id") or run_id),
        "opening": str(report.get("opening") or ""),
        "summary": str(report.get("summary") or ""),
        "creator_advice": [str(x) for x in (report.get("creator_advice") or []) if str(x).strip()],
        "overview": _overview(run_id, root, report),
        "sections": sections,
        "boundary": {
            "limitations": [str(x) for x in (report.get("limitations") or [])],
            "open_questions": [str(x) for x in (report.get("open_questions") or [])],
            "warnings": [str(x) for x in (report.get("warnings") or [])],
            "layer_states": _layer_state_rows(report.get("layer_states")),
        },
    }


def unavailable(reason: str, run_id: str = "") -> Dict[str, Any]:
    """「暂无报告」的明确状态（前端据此显示提示，**不**显示空壳）。"""
    return {"available": False, "reason": reason, "run_id": run_id}


def existing_report_run_id(session: Dict[str, Any]) -> str:
    """本 Session **已生成的新报告**所在 run id；没有则返回空串。

    ⚠️ 这是「一个会话只生成一份新报告」守卫的**唯一判据**：
    以 `report_layer.json` 是否真实存在为准，**不**看旧字段
    `exploration_report`（旧机制的容器，不参与新机制的判断）。

    顺序：
    1. `report_run_id`（报告生成时固定归属）且其报告文件存在 ⇒ 用它；
    2. 否则在本 Session 关联的 run 里（新的优先）找第一个有报告的 run
       ⇒ 一次性的归属补全（历史数据没有 `report_run_id`）。
    """
    reported = report_run_id_of(session)
    if reported and report_layer_path(reported).is_file():
        return reported
    for rid in reversed(session_run_ids(session)):
        if report_layer_path(rid).is_file():
            return rid
    return ""


def resolve_run_id(session: Dict[str, Any], run_id: str = "") -> str:
    """把外部传入的 `run_id` 解析成**本 Session 的** run id。

    - 空 ⇒ 按 :func:`latest_run_id` 取。
    - 非空 ⇒ 必须属于本 Session（`material_refs` / `run_ids` / `report_run_id`），
      否则抛 :class:`ValueError`（**不**允许读别的会话的 run）。
    """
    wanted = str(run_id or "").strip()
    if not wanted:
        return latest_run_id(session)
    owned = set(session_run_ids(session))
    reported = report_run_id_of(session)
    if reported:
        owned.add(reported)
    if wanted not in owned:
        raise ValueError("run_not_in_session")
    return wanted


def session_report_context(session: Dict[str, Any]) -> Dict[str, Any]:
    """聊天上下文用的**唯一**新报告读取入口。

    返回 ``{"run_id": str, "report": dict | None, "reason": str}``：

    - 有归属且报告可读 ⇒ ``report`` 为 ``report_layer.json`` 的内容，``reason`` 为空。
    - 否则 ``report=None``，``reason`` 说明原因（供状态块如实声明「没有报告」）。

    ⚠️ **绝不 fallback 到旧 ``exploration_report``**：旧容器不参与本函数的任何判断。
    ⚠️ ``report_run_id`` 已固定归属时，只认那一份报告；该 run 的报告缺失或损坏
    ⇒ 明确返回原因，**不**去别的 run 找相似数据（否则会出现「报告与研究范围不匹配」）。
    """
    sess = session or {}
    rid = existing_report_run_id(sess)
    bound = report_run_id_of(sess)
    if bound and rid != bound:
        return {
            "run_id": bound,
            "report": None,
            "reason": "归属于本会话的报告文件缺失或无法读取",
        }
    if not rid:
        return {"run_id": "", "report": None, "reason": "本次会话还没有生成研究报告"}
    try:
        report = load_report_layer(rid)
    except FileNotFoundError:
        return {"run_id": rid, "report": None, "reason": "本次研究还没有生成报告"}
    except ValueError:
        return {"run_id": rid, "report": None, "reason": "报告文件无法解析"}
    return {"run_id": rid, "report": report, "reason": ""}


def build_report_view_for_session(
    session: Dict[str, Any],
    run_id: str = "",
) -> Dict[str, Any]:
    """按 Session 取新报告视图。

    ⚠️ 报告缺失时返回 :func:`unavailable`，而不是去别处找数据。
    """
    try:
        rid = resolve_run_id(session, run_id)
    except ValueError:
        return unavailable("该研究任务不属于本会话")
    if not rid:
        return unavailable("本次会话还没有可用的研究任务")
    try:
        view = build_report_view(rid)
    except FileNotFoundError:
        return unavailable("本次研究还没有生成报告", rid)
    except ValueError:
        return unavailable("报告文件无法解析", rid)
    view["session_id"] = str((session or {}).get("research_session_id") or "")
    return view


__all__ = [
    "REF_KIND_LABEL",
    "SOURCE_GROUP_LABEL",
    "RUN_STATUS_LABEL",
    "build_report_view",
    "build_report_view_for_session",
    "existing_report_run_id",
    "latest_run_id",
    "report_run_id_of",
    "resolve_run_id",
    "session_report_context",
    "session_run_ids",
    "unavailable",
]
