"""
创作交接落盘：data/raw/creation_handoffs/{handoff_id}.json

evidence_refs 只存 run_id(s) / note_ids；全文从 research_runs result 或 NoteBundle 解析。
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from app.models.schemas import NoteItem, OpportunityCandidate
from app.services.note_bundle_store import extract_note_id, load_bundle
from app.services.research.material_limits import MAX_WRITING_MATERIALS
from app.services.research.run_store import atomic_write_json, load_result, load_run
from app.services.research.session_store import load_session, patch_session


def normalize_opportunity_snapshot(
    raw: Any,
    *,
    fallback_index: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """
    将机会 dict / OpportunityCandidate 规范为可落盘快照。
    缺少 title 或校验失败 → None（不得伪装成有效机会）。
    """
    if raw is None:
        return None
    if isinstance(raw, OpportunityCandidate):
        data = raw.model_dump(mode="json")
    elif isinstance(raw, dict):
        data = dict(raw)
    else:
        return None
    title = str(data.get("title") or "").strip()
    if not title:
        return None
    if fallback_index is not None and data.get("index") is None:
        data["index"] = fallback_index
    try:
        cand = OpportunityCandidate.model_validate(data)
    except Exception:
        return None
    return cand.model_dump(mode="json")


def resolve_selected_opportunity_for_handoff(
    session: Dict[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    组装 handoff.selected_opportunity：
    - 保留 preview_id / index / title 追溯
    - 优先使用已有 snapshot；否则尝试从 preview 落盘读取并固化
    - 返回 (selected_ref_dict, snapshot_status)
      snapshot_status: ok | missing | invalid
    """
    sel_raw = session.get("selected_opportunity")
    sel: Dict[str, Any] = dict(sel_raw) if isinstance(sel_raw, dict) else {}
    idx = sel.get("index")
    try:
        idx_int = int(idx) if idx is not None else None
    except (TypeError, ValueError):
        idx_int = None

    snap = normalize_opportunity_snapshot(
        sel.get("snapshot"), fallback_index=idx_int
    )
    if snap is None:
        preview_id = (sel.get("preview_id") or session.get("opportunity_preview_id") or "")
        preview_id = str(preview_id).strip() or None
        if preview_id is not None and idx_int is not None:
            try:
                from app.services.opportunity_preview_store import get_selected_opportunity

                live = get_selected_opportunity(preview_id, idx_int)
            except Exception:
                live = None
            snap = normalize_opportunity_snapshot(live, fallback_index=idx_int)
            if snap is not None:
                sel["preview_id"] = preview_id
                sel["index"] = idx_int

    if snap is not None:
        sel["snapshot"] = snap
        if not (sel.get("title") or "").strip():
            sel["title"] = snap.get("title")
        if sel.get("index") is None and snap.get("index") is not None:
            sel["index"] = snap.get("index")
        return sel, "ok"

    # 无完整快照：仍保留追溯字段，明确缺失
    if sel.get("snapshot") is not None:
        # 有字段但非法
        sel.pop("snapshot", None)
        status = "invalid"
    else:
        status = "missing"
    if not sel:
        return None, status
    return sel, status


# ── S7：研究发现快照 ────────────────────────────────────────────────────
#
# ⚠️ 与 `selected_opportunity` **并存、互不覆盖**：
#   · selected_opportunity        = 用户确认的**创作方向**（写什么角度）
#   · research_findings_snapshot  = 用户确认采用的**研究结论与证据依据**
#
# 只交接用户**明确接受**（status == "accepted"）的发现。
# 无 accepted ⇒ 不产生快照，handoff 正常创建。


def build_research_findings_snapshot(
    session: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """从 Session 构建用户选定的研究发现快照。

    ## 返回
    - `None` —— 无 accepted 发现（不产生快照）
    - `dict` —— 快照（含 `result_version` / `input_fingerprint` / `findings` /
      `selection_notes`）

    ## ⚠️ 拒绝语义（整单拒绝，不部分交接）
    | 情形 | 行为 |
    |---|---|
    | 无 selection / 无 accepted | 返回 None（正常创建 handoff） |
    | accepted 的 finding_id 不属于当前结果 | 抛 `unknown_finding_id` |
    | 结果 stale / unknown / 版本或指纹不匹配 | 抛 `result_version_conflict` |
    | **有 accepted 但研究结果缺失** | 抛 `result_version_conflict`（**不得静默丢弃**） |

    ## ⚠️ 成员校验**先行**
    必须**先**校验全部 accepted ID 属于当前结果，**再**组装快照。
    绝不允许「组装时跳过找不到的 ID」——
    否则用户接受了一个已消失的发现，系统会悄悄生成**空快照**并让 handoff 成功。

    ## ⚠️ 数据来源
    直接用 `session.research_topics.findings[]` 的原始结构，
    经 `ResearchFinding` 契约校验 ⇒ **结构上不可能丢字段**。
    """
    from app.models.schemas import ResearchFinding, ResearchFindingsSnapshot
    from app.services.research.research_read_service import (
        resolve_valid_selection,
        selection_notes_for,
    )

    accepted_ids, sel_status, sel_err = resolve_valid_selection(session)

    # ① 无 accepted ⇒ 不产生快照（**不抛错**，正常创建 handoff）
    if sel_status in ("no_selection", "no_accepted"):
        return None
    # ② 结果过期 / 版本不符 ⇒ 拒绝（不降级使用旧结果）
    if sel_status in ("stale", "version_mismatch"):
        raise ValueError(sel_err or "result_version_conflict")
    if sel_status == "unknown_result":
        # ⚠️ 有 accepted 选择但**无研究结果** ⇒ **不得静默丢弃**。
        #    `session_store` 契约允许 `research_topics: None`（显式清空），
        #    而用户选择与之物理分离、不会随之清空 ——
        #    若此处放行，用户明确接受的发现会被悄悄跳过，Handoff 却显示成功。
        #    ⇒ 复用现有 409 语义拒绝（前端可区分「刷新重选」）。
        if accepted_ids:
            raise ValueError("result_version_conflict")
        # 无 accepted ⇒ 本就无从交接「用户选中的发现」
        return None
    if not accepted_ids:
        return None

    topics = session.get("research_topics") or {}
    raw_findings = topics.get("findings") or []

    # ③ 成员校验**先行** —— 任一无效则**整单拒绝**
    valid_ids = {
        str(f.get("finding_id") or "").strip()
        for f in raw_findings
        if isinstance(f, dict)
    }
    missing = [fid for fid in accepted_ids if fid not in valid_ids]
    if missing:
        raise ValueError("unknown_finding_id")

    # ④ 校验通过后才组装（此时保证全部命中）
    snapshot = ResearchFindingsSnapshot(
        result_version=str(
            session.get("research_topics_result_version") or ""
        ).strip(),
        input_fingerprint=str(
            session.get("research_topics_input_fingerprint") or ""
        ).strip(),
        findings=[
            ResearchFinding.model_validate(raw)
            for raw in raw_findings
            if isinstance(raw, dict)
            and str(raw.get("finding_id") or "").strip() in accepted_ids
        ],
        selection_notes=selection_notes_for(session, accepted_ids),
    )
    return snapshot.model_dump(mode="json")


HANDOFFS_DIR = Path("data/raw/creation_handoffs")
_ID_RE = re.compile(r"^[a-fA-F0-9]{16,64}$")
_RUN_IDX_RE = re.compile(r"^([a-fA-F0-9]{16,64})#(\d+)$")


# ── S8 批次 4.5 · M2-a：写稿就绪门禁的**错误码** ────────────────────────
#
# ⚠️ 前端可区分这些码 ⇒ 用户能看到「为什么还不能写稿」。
# ⚠️ 与既有的 `no_creation_commitment` / `no_current_creation_commitment`
#    **不冲突**（不同语义、不同触发时机）。
_WRITE_READINESS_ERRORS = {
    "no_direction": "direction_not_selected",
    "no_deep_dive": "deep_dive_pending",
    "stale_direction": "deep_dive_stale_direction",
    "stale_task": "deep_dive_stale_task",
    "no_commitment": "no_creation_commitment",
    "unknown_task": "no_current_creation_commitment",
    "stale_commitment": "no_current_creation_commitment",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_handoff_id() -> str:
    return uuid.uuid4().hex


def is_valid_handoff_id(handoff_id: str) -> bool:
    return bool(handoff_id and _ID_RE.fullmatch(handoff_id))


def handoff_path(handoff_id: str) -> Path:
    return HANDOFFS_DIR / f"{handoff_id}.json"


def stable_item_id(
    item: Dict[str, Any],
    *,
    run_id: str = "",
    index: Optional[int] = None,
) -> str:
    """
    确定性材料 id：
    1) 显式 note_id / _note_id
    2) URL 抽出的 explore id
    3) {run_id}#{index}（无 URL 时的稳定回退；禁止静默借用其他 run）
    """
    for key in ("_note_id", "note_id"):
        v = str(item.get(key) or "").strip()
        if v:
            return v
    url = (item.get("url") or "").strip()
    if url:
        nid = extract_note_id(url, fallback="")
        if nid and nid not in ("", "unknown"):
            return nid
    if run_id and index is not None:
        return f"{run_id}#{int(index)}"
    return ""


def _dict_to_note_item(item: Dict[str, Any]) -> NoteItem:
    return NoteItem(
        title=str(item.get("title") or ""),
        content=str(item.get("content") or ""),
        likes=int(item.get("likes") or 0),
        favorites=int(item.get("favorites") or 0),
        comments=int(item.get("comments") or 0),
        tags=list(item.get("tags") or []),
        author=item.get("author"),
        publish_time=item.get("publish_time"),
        url=item.get("url"),
        content_type=item.get("content_type"),
        keyword_used=item.get("keyword_used"),
    )


def _bundle_to_note_item(bundle) -> NoteItem:
    meta = getattr(bundle, "meta_metrics", None)
    return NoteItem(
        title=bundle.title or "",
        content=bundle.raw_content or "",
        likes=int(getattr(meta, "likes", 0) or 0),
        favorites=int(getattr(meta, "collects", 0) or 0),
        comments=int(getattr(meta, "comments", 0) or 0),
        tags=[],
        author=bundle.author,
        publish_time=None,
        url=bundle.url,
        content_type=None,
        keyword_used=bundle.keyword_used,
    )


def build_refs_from_run_result(run_id: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Optional[str]]:
    """
    从 run result 构建 evidence_refs 与带 _note_id 标注的 item dict 列表。

    ## 材料集合口径（C 阶段裁定 · Q1/Q2/Q5）

    `material_refs.note_ids` **只从最终入选材料派生**，即 `run.result.items`。

    | 集合 | 语义 | 是否可作研究材料 |
    |---|---|---|
    | `run.result.items` | **最终入选**（采集流程接受了的） | ✅ 是 |
    | `run.progress.note_ids` | **抓取轨迹全集**（抓取过程中出现过的） | ❌ **否 —— 仅诊断** |

    ⚠️ **不得**把 `progress.note_ids` 提升为材料：
    轨迹里包含**被抓到但未通过最终筛选**的笔记（`body_analysis` 为空、正文不达标等），
    把它们交给综合器等于让「没被选中的材料」参与研究。

    ⚠️ **不得**在 `result.items` 为空时回退使用 `progress.note_ids` ——
    空入选集合必须**如实返回为空**（或报「无最终入选材料」），
    不能为了让流程继续运行而把抓取轨迹冒充入选结果。
    """
    result = load_result(run_id)
    if result is None:
        if load_run(run_id) is None:
            return {}, [], f"research run 不存在: {run_id}"
        return {}, [], f"research run 尚无 result: {run_id}"
    raw_items = list(result.get("items") or [])
    note_ids: List[str] = []
    annotated: List[Dict[str, Any]] = []
    for i, it in enumerate(raw_items):
        row = dict(it) if isinstance(it, dict) else {}
        sid = stable_item_id(row, run_id=run_id, index=i)
        if not sid:
            sid = f"{run_id}#{i}"
        row["_note_id"] = sid
        note_ids.append(sid)
        annotated.append(row)
    # ⚠️ `progress.note_ids` **不**并入 note_ids —— 它是抓取轨迹，不是入选材料。
    #    诊断用途请直接读 `run.progress.note_ids`（保持原样，不清理）。
    #
    #    合成 id（`{run_id}#{index}`，无 URL 时的回退）已在上方由
    #    `stable_item_id` 生成，其 `run_id` 关联规则保持原样。
    notes_meta = [
        {
            "note_id": nid,
            "crawl_phase": "exploratory",
            "selected_for_writing": False,
            "run_id": run_id,
        }
        for nid in note_ids
    ]
    refs = {
        "run_id": run_id,
        "run_ids": [run_id],
        "note_ids": note_ids,
        "notes": notes_meta,
    }
    return refs, annotated, None


def merge_material_refs(
    existing: Optional[Dict[str, Any]],
    new_refs: Dict[str, Any],
    *,
    crawl_phase: str = "exploratory",
) -> Dict[str, Any]:
    """合并多轮 run 引用；note_ids 去重保序；附带 notes 角色标记。"""
    old = existing or {}
    phase = crawl_phase if crawl_phase in ("exploratory", "targeted") else "exploratory"
    default_selected = phase == "targeted"
    run_ids: List[str] = []
    for rid in list(old.get("run_ids") or []) + list(new_refs.get("run_ids") or []):
        rid = (rid or "").strip()
        if rid and rid not in run_ids:
            run_ids.append(rid)
    primary = (new_refs.get("run_id") or old.get("run_id") or "").strip() or None
    if primary and primary not in run_ids:
        run_ids.append(primary)
    note_ids: List[str] = []
    for nid in list(old.get("note_ids") or []) + list(new_refs.get("note_ids") or []):
        nid = str(nid).strip()
        if nid and nid not in note_ids:
            note_ids.append(nid)

    by_id: Dict[str, Dict[str, Any]] = {}
    for n in list(old.get("notes") or []):
        if not isinstance(n, dict):
            continue
        nid = str(n.get("note_id") or "").strip()
        if nid:
            by_id[nid] = dict(n)
    for n in list(new_refs.get("notes") or []):
        if not isinstance(n, dict):
            continue
        nid = str(n.get("note_id") or "").strip()
        if not nid:
            continue
        meta = dict(n)
        meta["crawl_phase"] = meta.get("crawl_phase") or phase
        # ⚠️ A 方案（2026-11-26）：`selected_for_writing` 是**三态** ——
        #    `None`/缺失 = **未设置**（历史会话）；`False` = 主动取消；`True` = 明确选中。
        #    ⇒ `None` 与「键缺失」同等对待（都算未设置），
        #       否则历史会话会被误判成「用户主动取消」。
        if meta.get("selected_for_writing") is None:
            meta["selected_for_writing"] = default_selected
        # ⚠️ **阶段三修复**：**用户已表达的意图不被本轮默认值覆盖**。
        #
        #   缺陷：`by_id[nid] = meta` 是**无条件覆盖** ⇒
        #   同一篇笔记在下一轮采集里再次出现时，本轮的默认选中
        #   （定向轮 `selected_default=True`）会**抹掉用户上一轮的主动取消**。
        #   ⇒ 用户取消的素材被悄悄重新勾上（这正是历史会话里
        #      「选了 22 篇」的成因之一）。
        #
        #   ⚠️ **判据必须是「可证明」的** —— 不能只看 `False` 就认定是用户取消，
        #      因为 `False` 有**两种含义**：「用户主动取消」与「系统默认未选」。
        #      （系统路径：摸底轮 `selected_default=False`；
        #        用户路径：用户在素材栏取消勾选也是 `False`）
        #
        #   ⇒ 用**已有的 `crawl_phase` 字段**做可证明的判定（**不新增字段**）：
        #
        #   | 旧条目的 phase | 旧 flag | 判定 | 处置 |
        #   |---|---|---|---|
        #   | `targeted` | `False` | ✅ **可证明是用户取消**（系统对定向轮只写 `True`） | **保留 `False`** |
        #   | `exploratory` | `False` | ⚠️ 有歧义（系统默认 or 用户取消） | 沿用本轮默认（**不回归**） |
        #   | 任意 | `True` | 用户已明确选中 | 保留 `True`（**旧行为不变**） |
        #   | 任意 | `None`/缺失 | 从未标记过 | 沿用本轮默认 |
        #
        #   ⚠️ 「定向轮 + False ⇒ 用户取消」是**可证明**的，因为定向轮的系统写入路径
        #      **只会写 `True`**（`routes_local_site_crawler.sync-run-materials` 的
        #      `selected_default = phase == "targeted"` ⇒ 定向轮恒为 `True`）。
        prev = by_id.get(nid)
        if prev is not None:
            prev_flag = prev.get("selected_for_writing")
            prev_phase = str(prev.get("crawl_phase") or "").strip()
            if prev_flag is True:
                # 用户已明确选中 ⇒ 保留（**旧行为不变**）
                meta["selected_for_writing"] = True
            elif prev_flag is False and prev_phase == "targeted":
                # ✅ 可证明是用户在定向轮主动取消 ⇒ 保留取消
                meta["selected_for_writing"] = False
            # ⚠️ 其余情况（`False` + 摸底轮 / 未设置）⇒ 沿用本轮默认值
            #    （保持旧行为，避免把「系统默认未选」误判成「用户取消」）
        by_id[nid] = meta
    # 新 note_ids 若尚无 meta，按本轮 phase 补齐
    new_only = [
        str(x).strip()
        for x in (new_refs.get("note_ids") or [])
        if str(x).strip()
    ]
    for nid in new_only:
        if nid in by_id:
            continue
        by_id[nid] = {
            "note_id": nid,
            "crawl_phase": phase,
            "selected_for_writing": default_selected,
            "run_id": primary,
        }

    return {
        "run_id": primary,
        "run_ids": run_ids,
        "note_ids": note_ids,
        "notes": list(by_id.values()),
    }


def writing_note_ids_from_refs(material_refs: Optional[Dict[str, Any]]) -> List[str]:
    """证据包：有 notes 元数据时只取 selected_for_writing；无元数据才回退全量 note_ids。"""
    refs = material_refs or {}
    notes = [n for n in (refs.get("notes") or []) if isinstance(n, dict)]
    if notes:
        return [
            str(n.get("note_id") or "").strip()
            for n in notes
            if n.get("selected_for_writing") and str(n.get("note_id") or "").strip()
        ]
    return [str(x).strip() for x in (refs.get("note_ids") or []) if str(x).strip()]


def merge_selected_flags_into_refs(
    material_refs: Optional[Dict[str, Any]],
    selected_ids: List[str],
) -> Dict[str, Any]:
    """把「写稿选材集合」合并进研究材料集合的**标记**，**不**动研究集合本身。

    ## 为什么需要它（方案 A · S8_DEFECT_001）

    `create_handoff_from_session` 需要在 Session 上记录「本次交给 Writer 的材料」，
    但 Session 的 `material_refs` 语义是**研究材料集合**，
    而 Handoff 的 `evidence_refs` 语义是**写稿证据包**（只含用户选中的材料）。

    旧实现把 `evidence_refs` **整体写回** `material_refs`，
    导致研究材料集合被缩减成写稿素材（例如 20 篇 → 5 篇），
    研究输入指纹随之变化 → 研究结果变 `stale` → 后续 Handoff 报 409。

    ## 本函数保证

    | 字段 | 处理 |
    |---|---|
    | `note_ids` | **原样保留**（研究材料集合不变） |
    | `run_id` / `run_ids` | **原样保留** |
    | `notes` | 保留全部元信息，仅按 `selected_ids` 更新 `selected_for_writing` |

    `selected_ids` 中的条目若不在 `notes` 里，会补一条默认元信息
    （`selected_for_writing=True`），但**不会**因此改变 `note_ids`。

    ## 返回

    新的 refs 字典（**不**原地修改入参）。
    """
    refs = dict(material_refs or {})
    selected = {str(x).strip() for x in (selected_ids or []) if str(x).strip()}

    notes: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for n in (refs.get("notes") or []):
        if not isinstance(n, dict):
            continue
        meta = dict(n)
        nid = str(meta.get("note_id") or "").strip()
        if not nid:
            continue
        meta["selected_for_writing"] = nid in selected
        seen.add(nid)
        notes.append(meta)

    # 写稿素材里存在、但研究集合 notes 未收录的条目 → 补元信息（不补进 note_ids）
    for nid in sorted(selected - seen):
        notes.append(
            {
                "note_id": nid,
                "crawl_phase": "exploratory",
                "selected_for_writing": True,
                "run_id": refs.get("run_id"),
            }
        )

    refs["notes"] = notes
    # ⚠️ `note_ids` / `run_id` / `run_ids` **原样保留** —— 研究材料集合不变。
    return refs


def _load_run_items_indexed(run_id: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    result = load_result(run_id)
    if result is None:
        if load_run(run_id) is None:
            return [], f"research run 不存在: {run_id}"
        return [], f"research run 尚无 result: {run_id}"
    out: List[Dict[str, Any]] = []
    for i, it in enumerate(result.get("items") or []):
        row = dict(it) if isinstance(it, dict) else {}
        sid = stable_item_id(row, run_id=run_id, index=i)
        if not sid:
            sid = f"{run_id}#{i}"
        row["_note_id"] = sid
        row["_run_id"] = run_id
        row["_index"] = i
        out.append(row)
    return out, None


def resolve_evidence_items(
    evidence_refs: Optional[Dict[str, Any]],
) -> Tuple[List[NoteItem], Optional[str]]:
    """
    解析材料。失败返回 ([], error)；成功返回 (items, None)。
    禁止在引用失败时静默改用其他任务材料。
    """
    refs = evidence_refs or {}
    run_id = (refs.get("run_id") or "").strip() or None
    run_ids = [
        str(x).strip()
        for x in (refs.get("run_ids") or [])
        if str(x).strip()
    ]
    if run_id and run_id not in run_ids:
        run_ids = [run_id] + run_ids
    note_ids = [str(x).strip() for x in (refs.get("note_ids") or []) if str(x).strip()]

    if not run_ids and not note_ids:
        return [], "evidence_refs 为空：需要 run_id/run_ids 和/或 note_ids"

    # 仅 note_ids（无 run）：逐个 NoteBundle
    if not run_ids:
        items: List[NoteItem] = []
        for nid in note_ids:
            if _RUN_IDX_RE.match(nid):
                return [], (
                    f"合成 id {nid} 需要对应 run_id，不能仅凭 NoteBundle 解析"
                )
            bundle = load_bundle(nid)
            if bundle is None:
                return [], f"NoteBundle 不存在: {nid}"
            items.append(_bundle_to_note_item(bundle))
        return items, None

    # 装载指定 runs 的 items（只装列出的 run，不扫其他任务）
    pool: List[Dict[str, Any]] = []
    for rid in run_ids:
        rows, err = _load_run_items_indexed(rid)
        if err:
            return [], err
        pool.extend(rows)

    if not note_ids:
        if not pool:
            return [], f"run(s) {','.join(run_ids)} 的 result.items 为空"
        # 去重保序
        seen: set = set()
        out: List[NoteItem] = []
        for row in pool:
            sid = row.get("_note_id") or ""
            if sid in seen:
                continue
            seen.add(sid)
            out.append(_dict_to_note_item(row))
        return out, None

    wanted = set(note_ids)
    matched: List[NoteItem] = []
    seen_ids: set = set()

    # 先处理 run#index 合成 id（必须命中对应 run）
    for nid in note_ids:
        m = _RUN_IDX_RE.match(nid)
        if not m:
            continue
        rid, idx_s = m.group(1), m.group(2)
        if rid not in run_ids:
            return [], f"合成 id {nid} 指向的 run 不在 evidence_refs.run_ids 中"
        idx = int(idx_s)
        rows, err = _load_run_items_indexed(rid)
        if err:
            return [], err
        if idx < 0 or idx >= len(rows):
            return [], f"合成 id {nid} 下标越界（run 仅 {len(rows)} 条）"
        row = rows[idx]
        sid = row.get("_note_id") or nid
        if sid not in seen_ids:
            matched.append(_dict_to_note_item(row))
            seen_ids.add(sid)
        wanted.discard(nid)
        wanted.discard(sid)

    # 其余 id：在 pool 内按 stable id / url 抽出 id 匹配
    by_id = {row.get("_note_id"): row for row in pool}
    for nid in list(wanted):
        row = by_id.get(nid)
        if row is None:
            continue
        if nid not in seen_ids:
            matched.append(_dict_to_note_item(row))
            seen_ids.add(nid)
        wanted.discard(nid)

    # 仍缺：尝试 NoteBundle（仅非合成 id）
    still = sorted(wanted)
    for nid in list(still):
        if _RUN_IDX_RE.match(nid):
            continue
        bundle = load_bundle(nid)
        if bundle is None:
            continue
        matched.append(_bundle_to_note_item(bundle))
        seen_ids.add(nid)
        wanted.discard(nid)

    missing = sorted(wanted)
    if missing:
        return [], (
            "note_ids 无法从指定 run(s)（及 NoteBundle）解析: "
            + ", ".join(missing[:8])
        )
    if not matched:
        return [], "过滤 note_ids 后无材料"
    return matched, None


def create_handoff_from_session(
    session_id: str,
    *,
    constraints: str = "",
    open_questions: Optional[List[str]] = None,
    force_run_id: Optional[str] = None,
    allow_fictional_experience: Optional[bool] = None,
    creator_experience: Optional[str] = None,
) -> Dict[str, Any]:
    session = load_session(session_id)
    if session is None:
        raise FileNotFoundError(f"research session not found: {session_id}")

    brief = session.get("research_brief")
    if not brief:
        raise ValueError("会话尚无 research_brief，无法确认交接")

    # ⚠️ **S8 批次 4 · 出口③**：**后端权威**的「当前任务创作承诺」校验。
    #    ⚠️ 计划 §7.4：旧 `confirmed_title` / `confirmed_angle` /
    #        `selected_opportunity` 不得自动证明「本次已决定创作」。
    #    ⚠️ **必须在写盘之前**拒绝 ⇒ 不留半成品 Handoff、不误推 stage。
    #    ⚠️ 前端也有同样的提示，但**前端可绕过** ⇒ 这里才是权威闸门。
    from app.services.research import creation_commit as cc_mod

    _commit_ok, _commit_reason = cc_mod.resolve_creation_commit(session)
    if not _commit_ok:
        raise ValueError(
            "no_current_creation_commitment"
            if _commit_reason != "no_commitment"
            else "no_creation_commitment"
        )

    # ⚠️ **S8 批次 4.5 · M2-a**：**写稿就绪**门禁（出口③的权威闸门）。
    #
    # ⚠️ 与上面的「承诺归属」判定**分工明确**：
    #    - `resolve_creation_commit` ⇒ 「承诺是不是当前任务的」
    #    - `resolve_write_readiness` ⇒ 「现在能不能进 Writer」
    #
    # ⚠️ **为什么必须分开**：用户点完方向 ⇒ 承诺就成立 ⇒ 上面的判定会放行。
    #    但**第二轮定向研究还没做** ⇒ 此时进 Writer 等于绕过整个新流程。
    #    ⇒ 必须额外要求「针对该方向的第二轮研究已完成」。
    #
    # ⚠️ **不要求用户勾选 Findings**（总计划不变量：
    #    「确认发现 ≠ 决定以它为题写稿」）⇒ 本门禁**不**检查 findings 选择。
    _ready_ok, _ready_reason = cc_mod.resolve_write_readiness(session)
    if not _ready_ok:
        raise ValueError(_WRITE_READINESS_ERRORS.get(_ready_reason, "write_not_ready"))

    mat = dict(session.get("material_refs") or {})
    intent_pack = session.get("intent_pack")
    if isinstance(intent_pack, dict):
        kept = [
            str(x).strip()
            for x in (intent_pack.get("kept_sample_note_ids") or [])
            if str(x).strip()
        ]
        if kept:
            from app.services.research.material_chat_service import apply_kept_notes_to_refs

            mat = apply_kept_notes_to_refs(mat, kept)

    run_id = (force_run_id or session.get("active_run_id") or mat.get("run_id") or "").strip() or None
    run_ids = [str(x).strip() for x in (mat.get("run_ids") or []) if str(x).strip()]
    if run_id and run_id not in run_ids:
        run_ids.append(run_id)
    note_ids = writing_note_ids_from_refs(mat)
    notes_meta = [n for n in (mat.get("notes") or []) if isinstance(n, dict)]

    # ⚠️ A+B（GPT-6 批准）：**用户没有选择任何材料 ⇒ 直接拒绝创建 Handoff**。
    #   必须在分配 `handoff_id` / 写盘 / 推进 stage **之前**拒绝 ——
    #   否则会留下一个「状态错误」的 Handoff（evidence_resolve_ok=False）
    #   且 Session 被误标记为 `stage="confirmed"`。
    #
    #   ⚠️ 口径说明（**必须精确**，否则会误伤旧数据）：
    #   「用户取消全部勾选」= `notes` 存在，且**每一条都显式** `selected_for_writing=False`
    #   ⇒ `note_ids` 为空且 `notes_meta` 非空 ⇒ 在此拒绝。
    #
    #   ⚠️ 若 `notes` 存在但**缺少** `selected_for_writing` 字段（旧数据 / 手工构造），
    #      那**不是**「用户取消全部」—— 那属于「从未有过选材标记」，
    #      必须沿用既有行为（回退全量 note_ids），否则会误伤既有会话。
    #      （回归：`test_module2_auth_handoff.py::test_handoff_copies_auth_from_session`）
    #
    # ⚠️ A 方案（2026-11-26）：`selected_for_writing` 是**三态** ——
    #    `None` / 键缺失 = **未设置**（历史会话）；`False` = 主动取消；`True` = 明确选中。
    #    ⇒ 「未设置」与「键缺失」必须同等对待，
    #       否则历史会话会被误判成「用户主动取消全部」而交零篇材料。
    has_explicit_flag = any(
        n.get("selected_for_writing") is not None for n in notes_meta
    )
    all_explicitly_unselected = bool(notes_meta) and all(
        n.get("selected_for_writing") is False for n in notes_meta
    )
    if all_explicitly_unselected and not note_ids:
        raise ValueError("no_material_selected")
    # ⚠️ 有 notes 但**从未**标记过 ⇒ 按「未设置」处理，沿用既有回退路径
    #    （不拒绝），仅在**显式全 False** 时才拒绝。
    if notes_meta and not note_ids and not has_explicit_flag:
        note_ids = [
            str(n.get("note_id") or "").strip()
            for n in notes_meta
            if str(n.get("note_id") or "").strip()
        ]

    if run_id and not note_ids:
        if notes_meta:
            evidence_refs = {
                "run_id": run_id,
                "run_ids": run_ids,
                "note_ids": [],
                "notes": notes_meta,
            }
            items, err = [], "尚未选定写稿样本：请定向采集，或选用已选样本后再交接"
        else:
            refs_built, _, err_build = build_refs_from_run_result(run_id)
            if err_build:
                evidence_refs = {
                    "run_id": run_id,
                    "run_ids": run_ids,
                    "note_ids": [],
                    "notes": [],
                }
                items, err = [], err_build
            else:
                evidence_refs = merge_material_refs(
                    {"run_id": run_id, "run_ids": run_ids, "note_ids": [], "notes": []},
                    refs_built,
                    crawl_phase="targeted",
                )
                selected_ids = writing_note_ids_from_refs(evidence_refs)
                if not selected_ids:
                    selected_ids = [
                        str(x).strip()
                        for x in (refs_built.get("note_ids") or [])
                        if str(x).strip()
                    ]
                evidence_refs = {
                    **evidence_refs,
                    "note_ids": selected_ids,
                }
                items, err = resolve_evidence_items(evidence_refs)
    else:
        evidence_refs = {
            "run_id": run_id,
            "run_ids": run_ids,
            "note_ids": note_ids,
            "notes": list(mat.get("notes") or []),
        }
        items, err = resolve_evidence_items(evidence_refs)

    # ⚠️ 阶段三：**写稿交接层的最终数量拦截**（后端权威闸门）。
    #   前端素材栏已限 20（`MAX_WRITING_MATERIALS`），选材接口也已拦 ——
    #   但历史会话可能**已经**选了 >20 篇（实测：3 个会话，最大 22 篇），
    #   且 Writer 侧 `direct_insights_service.items_to_note_items(max_notes=20)`
    #   会**静默取前 20** ⇒ 用户以为交了 22 篇，实际只用了 20 篇。
    #   ⇒ 交接前必须拦下来，**明确告诉用户**，不静默截断。
    #
    #   ⚠️ 位置：在**所有** `evidence_refs` 分支算完之后、写盘之前 ——
    #      三个分支（正常 / notes 存在但无选中 / 从 run 结果重建）的口径才一致。
    #   ⚠️ **不写盘、不推进 stage** ⇒ 不留半成品 Handoff。
    delivered_count = len(evidence_refs.get("note_ids") or [])
    if delivered_count > MAX_WRITING_MATERIALS:
        raise ValueError("too_many_materials")

    hid = new_handoff_id()
    now = _utc_now()
    oq = (
        list(open_questions)
        if open_questions is not None
        else list(session.get("open_questions") or [])
    )
    selected_ref, snap_status = resolve_selected_opportunity_for_handoff(session)
    # S7：用户选定的**研究发现快照**（独立于 selected_opportunity）。
    # ⚠️ 校验失败时**先抛异常**，不写盘 ⇒ 不留半成品。
    research_snapshot = build_research_findings_snapshot(session)
    from app.services.writing_intent import format_intent_pack_block

    pack_dict = intent_pack if isinstance(intent_pack, dict) else None
    aligned = format_intent_pack_block(pack_dict)
    # 合并用户手填约束
    merged_constraints = (constraints or "").strip()
    if pack_dict and (pack_dict.get("writing_constraints") or "").strip():
        pc = str(pack_dict.get("writing_constraints") or "").strip()
        if pc and pc not in merged_constraints:
            merged_constraints = (merged_constraints + "\n" + pc).strip() if merged_constraints else pc

    from app.services.creator_experience_utils import coerce_allow_fictional_experience

    if allow_fictional_experience is None:
        allow_f = coerce_allow_fictional_experience(
            session.get("allow_fictional_experience"), default=True
        )
    else:
        allow_f = coerce_allow_fictional_experience(
            allow_fictional_experience, default=True
        )
    if creator_experience is None:
        creator_exp = str(session.get("creator_experience") or "").strip()
    else:
        creator_exp = str(creator_experience or "").strip()

    brief_dict = brief if isinstance(brief, dict) else {}
    brief_creation_goal = str(brief_dict.get("creation_goal") or "").strip()
    research_request = str(brief_dict.get("research_request") or "").strip()

    # P2-A：handoff.creation_goal = Brief 用户明确承诺（可空），不得用 IntentPack 标题/角度覆盖。
    # IntentPack 确认方向保留在 intent_pack / aligned_intent_context；写稿时再推断执行目标。
    creation_goal = brief_creation_goal

    record: Dict[str, Any] = {
        "handoff_id": hid,
        "research_session_id": session_id,
        "research_brief": brief,
        "selected_opportunity": selected_ref,
        "opportunity_snapshot_status": snap_status,
        # S7：用户选定的研究发现快照（独立于 selected_opportunity）。
        # ⚠️ 无 accepted 发现时为 None（键保留，旧 handoff 读取兼容）。
        "research_findings_snapshot": research_snapshot,
        "evidence_refs": evidence_refs,
        "intent_pack": pack_dict,
        "aligned_intent_context": aligned,
        "constraints": merged_constraints,
        # P2-A：用户明确承诺；空则空。IntentPack 方向见 intent_pack / inferred 线索。
        "creation_goal": creation_goal,
        "research_request": research_request,
        "writing_constraints": merged_constraints,
        "open_questions": oq,
        "confirmed_at": now,
        "evidence_resolve_ok": err is None and bool(items),
        "evidence_item_count": len(items) if err is None else 0,
        "evidence_resolve_error": err,
        "allow_fictional_experience": allow_f,
        "creator_experience": creator_exp,
    }
    atomic_write_json(handoff_path(hid), record)

    try:
        # ⚠️ 方案 A（S8_DEFECT_001）：**不得**把只含写稿素材的 `evidence_refs`
        #    整体写回 Session 的 `material_refs` ——
        #    `material_refs` 是**研究材料集合**，`evidence_refs` 是**写稿证据包**，
        #    语义不同。旧实现整体覆盖会把研究材料集合从 20 篇缩减成 5 篇，
        #    导致研究输入指纹变化 → 结果 stale → 再次建 Handoff 必然 409。
        #
        #    这里只把「写稿选材集合」合并成 notes 里的 selected_for_writing 标记，
        #    **保留**原有 note_ids / run_ids / run_id 与全部材料元信息。
        session_refs = dict(session.get("material_refs") or {})
        selected_for_session = list(evidence_refs.get("note_ids") or [])
        patched_refs = merge_selected_flags_into_refs(
            session_refs, selected_for_session
        )
        patch_session(
            session_id,
            {
                # ⚠️ A+B（GPT-6 批准）：**证据解析失败时不推进 `stage="confirmed"`**。
                #   失败态不得标记为成功 —— 否则 Session 被标记「已确认」但实际无材料可写。
                #   ⚠️ 「用户没选材料」的情况已在更早处直接拒绝（`no_material_selected`），
                #      走到这里的 `err` 只可能是「选了材料但解析失败」。
                **({} if err else {"stage": "confirmed"}),
                "material_refs": patched_refs,
                "allow_fictional_experience": allow_f,
                "creator_experience": creator_exp,
                "append_message": {
                    "role": "system",
                    "content": f"已创建创作交接 handoff_id={hid}"
                    + (f"；证据解析失败：{err}" if err else f"；材料 {len(items)} 条"),
                    "kind": "action",
                    "action": "confirm",
                    "ref_id": hid,
                    "at": now,
                },
            },
        )
    except Exception:
        pass

    return record


def load_handoff(handoff_id: str) -> Optional[Dict[str, Any]]:
    if not is_valid_handoff_id(handoff_id):
        return None
    path = handoff_path(handoff_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def resolve_handoff_materials(
    handoff_id: str,
) -> Tuple[Optional[Dict[str, Any]], List[NoteItem], Optional[str]]:
    rec = load_handoff(handoff_id)
    if rec is None:
        return None, [], "handoff not found"
    items, err = resolve_evidence_items(rec.get("evidence_refs") or {})
    return rec, items, err
