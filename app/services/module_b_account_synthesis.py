"""账号级综合（切片二）：内容结构综合 + 跨作品读者需求归纳。

这是「第二层：跨作品综合」与「第三层：账号整体认识」的实现。

两条独立链路
------------
A. `synthesize_content_directions()`：从各篇的**内容结构**归纳账号的内容方向。
   输入是结构化结果（主题/类型/叙事/表达），不是原始正文。

B. `synthesize_reader_needs()`：从各篇的**评论信号**归纳跨作品读者需求。
   输入是带证据编号的信号列表。

核心设计立场
------------
1. **评论条数 ≠ 普遍程度。**
   需求的普遍程度由 `work_coverage`（涉及作品数）度量，
   `support_count`（评论条数）单独保留并明确标注含义。
   单篇作品下 30 条同类评论不会成为「账号普遍需求」。

2. **表面相似 ≠ 同一需求。**
   是否合并由 LLM 判断，但**证据必须回指到具体作品的具体评论**，
   合并后每条需求仍携带全部支撑证据，可逐条核查。

3. **反例必须保留。**
   每个需求保留 `counter_evidence`；存在反对意见时置信度不得升高。

4. **孤立信号不得升格。**
   只出现在单篇作品的需求会被标记 `repeated_across_works=false`，
   并与「重复需求」分开存放，报告层不得混为一谈。

5. **不猜人口属性。**
   只分析评论表达出来的需求，不推断读者年龄/性别/职业/消费能力。
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field

from app.models.module_b_analysis import (
    CommentSignal,
    ContentDirection,
    EvidenceRef,
    ReaderNeed,
    SingleNoteCommentAnalysis,
)
from app.models.own_account import OwnWorkRecord
from app.services.module_b_evidence import locate_comment
from app.services.module_b_llm import build_llm

# 判定「跨作品重复需求」的最低作品数
MIN_WORK_COVERAGE = 2

# 方向综合的最低作品数（单篇不算方向）
MIN_DIRECTION_WORKS = 2

# 单个需求最多保留的支持证据条数
_MAX_SUPPORTS = 12
_MAX_COUNTERS = 8

# 方向最多保留的正文证据条数
_MAX_DIRECTION_EVIDENCE = 10


class _DirectionLLMOut(BaseModel):
    directions: List[Dict[str, Any]] = Field(default_factory=list)
    insufficient_reason: str = ""


class _NeedLLMOut(BaseModel):
    needs: List[Dict[str, Any]] = Field(default_factory=list)
    insufficient_reason: str = ""


def _load_prompt(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


def _invoke_chain(
    prompt_path: str, schema: Any, payload: Dict[str, Any]
) -> Any:
    """执行 prompt | llm | parser 链。

    抽成独立函数是为了让单元测试可以替换它，
    而不必伪造 LangChain 的 Runnable 内部结构。
    """
    parser = PydanticOutputParser(pydantic_object=schema)
    prompt = ChatPromptTemplate.from_template(_load_prompt(prompt_path))
    chain = prompt | build_llm(temperature=0.1) | parser
    return chain.invoke({**payload, "format_instructions": parser.get_format_instructions()})


# ─────────────────────────── 输入构造 ───────────────────────────


def _structures_block(singles: Sequence[SingleNoteCommentAnalysis]) -> str:
    """内容结构综合的输入：每篇的结构化归纳（不含原始正文全文）。"""
    parts: List[str] = []
    for s in singles:
        st = s.content_structure
        if st is None or not st.structure_valid:
            continue
        parts.append(
            f"### note_id={s.note_id}\n"
            f"标题：{s.title or ''}\n"
            f"主题：{st.topic}\n"
            f"细分主题：{st.subtopic}\n"
            f"内容类型：{st.content_type}"
            + (f"（{st.content_type_note}）" if st.content_type_note else "")
            + f"\n核心观点：{st.core_viewpoint}\n"
            f"切入方式：{st.opening_approach}\n"
            f"叙事结构：{st.narrative_structure}\n"
            f"表达方式：{st.expression_style}\n"
            f"主要素材：{st.materials_used}\n"
            f"结尾方式：{st.closing_approach}\n"
            f"不确定项：{'; '.join(st.uncertainties) if st.uncertainties else '无'}"
        )
    return "\n\n".join(parts)


def _signals_block(
    singles: Sequence[SingleNoteCommentAnalysis],
    *,
    direction_labels: Optional[Dict[str, str]] = None,
) -> str:
    """读者需求综合的输入：带证据编号的信号列表。

    `direction_labels`：note_id → 内容方向名。存在时按方向分组输出，
    让模型能区分「同一方向内的需求」与「跨方向的共同需求」。
    """
    parts: List[str] = []
    for s in singles:
        if not s.comment_signals:
            continue
        rows = []
        for i, sig in enumerate(s.comment_signals):
            sid = f"{s.note_id}#{i}"
            rows.append(
                f"[{sid}] {sig.signal_type}"
                f"（强度 {sig.signal_strength}）| {sig.excerpt}"
            )
        head = f"### note_id={s.note_id}"
        if direction_labels:
            label = direction_labels.get(s.note_id)
            if label:
                head += f"（内容方向：{label}）"
        parts.append(head + "\n- " + "\n- ".join(rows))
    return "\n\n".join(parts)


def _build_signal_index(
    singles: Sequence[SingleNoteCommentAnalysis],
) -> Dict[str, Dict[str, Any]]:
    """sig_id → {note_id, signal_type, excerpt, strength}"""
    index: Dict[str, Dict[str, Any]] = {}
    for s in singles:
        for i, sig in enumerate(s.comment_signals):
            sid = f"{s.note_id}#{i}"
            index[sid] = {
                "note_id": s.note_id,
                "signal_type": sig.signal_type,
                "excerpt": sig.excerpt,
                "signal_strength": sig.signal_strength,
            }
    return index


# ─────────────────── A. 内容结构跨作品综合 ───────────────────


def synthesize_content_directions(
    singles: Sequence[SingleNoteCommentAnalysis],
    works: Sequence[OwnWorkRecord],
) -> Tuple[List[ContentDirection], List[str]]:
    """从单篇内容结构归纳账号的内容方向。

    返回 (方向列表, 诊断信息)。
    """
    valid = [
        s
        for s in singles
        if s.content_structure is not None and s.content_structure.structure_valid
    ]
    if len(valid) < MIN_DIRECTION_WORKS:
        return [], [
            f"可用的内容结构仅 {len(valid)} 篇（需要≥{MIN_DIRECTION_WORKS}），"
            "无法归纳账号内容方向。"
        ]

    by_id = {w.note_id: w for w in works}
    out: _DirectionLLMOut = _invoke_chain(
        "app/prompts/module_b_content_direction_prompt.txt",
        _DirectionLLMOut,
        {"structures_block": _structures_block(valid)},
    )

    allowed = {s.note_id for s in valid}
    directions: List[ContentDirection] = []
    diagnostics: List[str] = []

    for row in out.directions or []:
        if not isinstance(row, dict):
            continue
        raw_ids = [str(x) for x in (row.get("note_ids") or []) if str(x).strip()]
        note_ids: List[str] = []
        for nid in raw_ids:
            if nid in allowed and nid not in note_ids:
                note_ids.append(nid)
        if not note_ids:
            diagnostics.append("direction_rejected:no_valid_note_ids")
            continue

        # 正文证据：必须落在该方向的 note_ids 内，且能在正文定位
        evidence: List[EvidenceRef] = []
        for raw_ev in row.get("body_evidence") or []:
            ref = _resolve_body_evidence(raw_ev, note_ids, by_id)
            if ref is not None:
                evidence.append(ref)
        if not evidence:
            diagnostics.append("direction_rejected:no_verified_body_evidence")
            continue

        directions.append(
            ContentDirection(
                direction_id="dir_" + uuid.uuid4().hex[:10],
                name=str(row.get("name") or row.get("topic") or "（未命名方向）"),
                topic=str(row.get("topic") or ""),
                subtopics=[
                    str(x) for x in (row.get("subtopics") or []) if str(x).strip()
                ],
                content_types=[
                    str(x) for x in (row.get("content_types") or []) if str(x).strip()
                ],
                note_ids=note_ids,
                work_count=len(note_ids),
                narrative_patterns=[
                    str(x)
                    for x in (row.get("narrative_patterns") or [])
                    if str(x).strip()
                ],
                expression_traits=[
                    str(x) for x in (row.get("expression_traits") or []) if str(x).strip()
                ],
                body_evidence=evidence[:_MAX_DIRECTION_EVIDENCE],
                uncertainties=[
                    str(x) for x in (row.get("uncertainties") or []) if str(x).strip()
                ],
                limitations=str(row.get("limitations") or ""),
            )
        )

    if not directions and (out.insufficient_reason or "").strip():
        diagnostics.append("insufficient:" + out.insufficient_reason.strip()[:200])
    return directions, diagnostics


def _resolve_body_evidence(
    raw: Any,
    note_ids: Sequence[str],
    by_id: Dict[str, OwnWorkRecord],
) -> Optional[EvidenceRef]:
    """把 LLM 给的正文片段解析成已核验的 EvidenceRef（只在方向内作品里找）。

    可定位来源有两个：**正文**与**标题**。
    方向综合的输入是「每篇的结构化归纳」，模型在归纳方向特征时
    经常引用标题（如「第三季度最喜欢的9本书」），而标题同样是作品的真实原文，
    属于合法证据。若只认正文，会把这些可核验的证据全部误判为无效。
    """
    if isinstance(raw, dict):
        nid = str(raw.get("note_id") or "").strip()
        # 兼容 LLM 使用的不同字段名（excerpt / text / quote）
        excerpt = str(
            raw.get("excerpt") or raw.get("text") or raw.get("quote") or ""
        ).strip()
    elif isinstance(raw, str):
        nid = ""
        excerpt = raw.strip()
    else:
        return None
    if not excerpt or len(excerpt) < 2:
        return None

    candidates = [nid] if nid else list(note_ids)
    for cid in candidates:
        if cid not in note_ids or cid not in by_id:
            continue
        work = by_id[cid]
        body = (work.content or "").strip()
        title = (work.title or "").strip()
        body_ok = work.body_status == "success" and bool(body)
        # 优先正文
        if body_ok and excerpt in body:
            return EvidenceRef(
                note_id=cid,
                kind="body",
                comment_id=None,
                excerpt=excerpt[:220],
                source="opencli_note",
                verified=True,
            )
        # 其次标题（标题也是作品的真实原文）
        if title and excerpt in title:
            return EvidenceRef(
                note_id=cid,
                kind="body",
                comment_id=None,
                excerpt=excerpt[:220],
                source="opencli_note_title",
                verified=True,
            )
    return None


def _direction_maps(
    directions: Sequence[ContentDirection],
) -> Tuple[Dict[str, str], Dict[str, str], Dict[str, str]]:
    """构造方向映射。

    返回 (note_id → direction_id, direction_id → 方向名, note_id → 方向名)。
    同一作品若被多个方向引用，取第一个（方向综合阶段已保证 note_id 归属唯一）。
    """
    note_to_dir: Dict[str, str] = {}
    dir_to_name: Dict[str, str] = {}
    for d in directions:
        did = d.direction_id or d.name
        if not did:
            continue
        dir_to_name.setdefault(did, d.name or did)
        for nid in d.note_ids or []:
            note_to_dir.setdefault(nid, did)
    note_labels = {nid: dir_to_name.get(did, did) for nid, did in note_to_dir.items()}
    return note_to_dir, dir_to_name, note_labels


def _resolve_need_directions(
    note_ids: Sequence[str],
    note_to_dir: Dict[str, str],
    dir_to_name: Dict[str, str],
) -> Tuple[List[str], List[str]]:
    """按证据作品的目录归属判定需求的方向层级。

    - 证据全部落在 1 个方向 → 方向级需求（direction）
    - 证据跨 ≥2 个方向 → 跨方向共同需求（cross_direction）
    - 没有任何方向信息 → unassigned（不假装有方向归属）
    """
    dir_ids: List[str] = []
    for nid in note_ids:
        did = note_to_dir.get(nid)
        if did and did not in dir_ids:
            dir_ids.append(did)
    names = [dir_to_name.get(did, did) for did in dir_ids]
    return dir_ids, names


def _need_level(direction_ids: Sequence[str]) -> str:
    """方向层级判定（程序判定，不采信 LLM 自述）。"""
    if not direction_ids:
        return "unassigned"
    if len(direction_ids) >= 2:
        return "cross_direction"
    return "direction"


# ─────────────────── B. 跨作品读者需求综合 ───────────────────


def synthesize_reader_needs(
    singles: Sequence[SingleNoteCommentAnalysis],
    works: Sequence[OwnWorkRecord],
    *,
    signal_types: Optional[Sequence[str]] = None,
    directions: Optional[Sequence[ContentDirection]] = None,
) -> Tuple[List[ReaderNeed], List[str]]:
    """归纳读者需求。

    `signal_types` 限定关注的信号类别（例如只要 question/unmet_need/
    content_request）；None 表示全部类别。

    `directions` 已归纳出的内容方向。用于给每条需求打上方向归属，
    让模型能区分「同一方向内的需求」与「跨方向的共同需求」，
    也让程序能独立校验方向归属（不采信 LLM 自述）。

    返回 (需求列表, 诊断信息)。
    """
    wanted = set(signal_types) if signal_types else None
    usable: List[SingleNoteCommentAnalysis] = []
    for s in singles:
        keep = [
            sig
            for sig in s.comment_signals
            if wanted is None or sig.signal_type in wanted
        ]
        if keep:
            usable.append(
                SingleNoteCommentAnalysis(
                    note_id=s.note_id,
                    title=s.title,
                    comment_signals=keep,
                )
            )
    if not usable:
        return [], ["no_signals_available"]

    signal_index = _build_signal_index(usable)
    by_id = {w.note_id: w for w in works}
    direction_map, direction_names, note_labels = _direction_maps(directions or [])

    out: _NeedLLMOut = _invoke_chain(
        "app/prompts/module_b_reader_need_prompt.txt",
        _NeedLLMOut,
        {"signals_block": _signals_block(usable, direction_labels=note_labels)},
    )

    needs: List[ReaderNeed] = []
    diagnostics: List[str] = []
    seen_desc: Set[str] = set()

    for row in out.needs or []:
        if not isinstance(row, dict):
            continue
        desc = str(row.get("description") or row.get("need") or "").strip()
        if not desc:
            diagnostics.append("need_rejected:empty_description")
            continue
        key = desc.strip().lower()
        if key in seen_desc:
            diagnostics.append("need_rejected:duplicate_description")
            continue
        seen_desc.add(key)

        raw_sigs = row.get("signal_ids") or row.get("supporting_signal_ids") or []
        supports: List[EvidenceRef] = []
        counter_refs: List[EvidenceRef] = []
        used_note_ids: List[str] = []
        signal_type = str(row.get("signal_type") or "").strip()

        for sid in raw_sigs:
            sid = str(sid).strip()
            meta = signal_index.get(sid)
            if meta is None:
                continue
            ref = _resolve_signal_evidence(meta, by_id)
            if ref is None:
                continue
            supports.append(ref)
            if meta["note_id"] not in used_note_ids:
                used_note_ids.append(meta["note_id"])
            if not signal_type:
                signal_type = meta["signal_type"]

        for sid in row.get("counter_signal_ids") or []:
            sid = str(sid).strip()
            meta = signal_index.get(sid)
            if meta is None:
                continue
            ref = _resolve_signal_evidence(meta, by_id)
            if ref is not None:
                counter_refs.append(ref)

        if not supports:
            diagnostics.append("need_rejected:no_verified_support")
            continue

        work_coverage = len(used_note_ids)
        repeated = work_coverage >= MIN_WORK_COVERAGE
        confidence, confidence_reason = _need_confidence(
            work_coverage=work_coverage,
            support_count=len(supports),
            has_counter=bool(counter_refs),
        )

        # --- 方向归属：由证据的作品归属程序判定，不采信 LLM 自述 ---
        dir_ids, dir_names = _resolve_need_directions(used_note_ids, direction_map, direction_names)

        needs.append(
            ReaderNeed(
                need_id="need_" + uuid.uuid4().hex[:10],
                description=desc,
                topic=str(row.get("topic") or ""),
                signal_type=signal_type or "question",
                supporting_evidence=supports[:_MAX_SUPPORTS],
                support_count=len(supports),
                work_coverage=work_coverage,
                supporting_note_ids=used_note_ids,
                repeated_across_works=repeated,
                level=_need_level(dir_ids),
                direction_ids=dir_ids,
                direction_names=dir_names,
                counter_evidence=counter_refs[:_MAX_COUNTERS],
                has_counter_evidence=bool(counter_refs),
                confidence=confidence,  # type: ignore[arg-type]
                confidence_reason=confidence_reason,
                scope=str(row.get("scope") or ""),
                limitations=str(row.get("limitations") or ""),
            )
        )

    if not needs and (out.insufficient_reason or "").strip():
        diagnostics.append("insufficient:" + out.insufficient_reason.strip()[:200])
    return needs, diagnostics


def synthesize_reader_needs_layered(
    singles: Sequence[SingleNoteCommentAnalysis],
    works: Sequence[OwnWorkRecord],
    directions: Sequence[ContentDirection],
    *,
    signal_types: Optional[Sequence[str]] = None,
) -> Tuple[List[ReaderNeed], List[ReaderNeed], List[str]]:
    """方向分层的需求综合：先方向内，再跨方向。

    产品立场（垂直账号 Agent）：
    一个账号内部存在多个内容方向（剧情分析 / 战力分析 / 角色解读）。
    不同方向的读者需求**不能混为一谈**，但**也不能互相排除**：

    - 方向级需求：只在某个方向内反复出现，是该方向读者的真实需求，
      应当保留并标注归属方向。
    - 跨方向共同需求：证据跨 ≥2 个方向，才是账号层面的共同规律。

    返回 (方向级需求, 跨方向共同需求, 诊断信息)。
    """
    diagnostics: List[str] = []
    if not directions:
        # 没有方向信息 → 退回全局归纳，需求标记 unassigned
        needs, diag = synthesize_reader_needs(
            singles, works, signal_types=signal_types
        )
        diagnostics.extend(diag)
        diagnostics.append("no_directions: 未归纳出内容方向，需求无方向归属")
        return [], needs, diagnostics

    note_to_dir, dir_to_name, note_labels = _direction_maps(directions)
    by_id = {w.note_id: w for w in works}

    # --- 第一层：每个方向内部单独归纳 ---
    direction_needs: List[ReaderNeed] = []
    for d in directions:
        did = d.direction_id or d.name
        if not did:
            continue
        group = [s for s in singles if note_to_dir.get(s.note_id) == did]
        if not group:
            continue
        needs, diag = synthesize_reader_needs(
            group, works, signal_types=signal_types, directions=[d]
        )
        for n in needs:
            # 方向内归纳出的需求一律标为方向级
            n.level = "direction"
            n.direction_ids = [did]
            n.direction_names = [d.name or did]
        direction_needs.extend(needs)
        diagnostics.extend(f"direction[{d.name or did}]:{x}" for x in diag)

    # --- 第二层：跨方向共同需求 ---
    # 只在**每个方向都至少有作品提供信号**的前提下尝试跨方向归纳，
    # 否则跨方向结论会被单方向样本误导。
    usable_dirs = [
        d
        for d in directions
        if any(
            note_to_dir.get(s.note_id) in (d.direction_id or d.name,)
            for s in singles
            if s.comment_signals
        )
    ]
    cross_needs: List[ReaderNeed] = []
    if len(usable_dirs) >= 2:
        cross, diag = synthesize_reader_needs(
            [s for s in singles if s.comment_signals],
            works,
            signal_types=signal_types,
            directions=list(directions),
        )
        for n in cross:
            # 只有证据真的跨 ≥2 个方向才是跨方向共同需求
            if n.level == "cross_direction":
                cross_needs.append(n)
            else:
                # 单方向需求在全局归纳里重复出现 → 归入方向级
                direction_needs.append(n)
        diagnostics.extend(f"cross_direction:{x}" for x in diag)
    else:
        diagnostics.append(
            f"cross_direction_skipped: 仅 {len(usable_dirs)} 个方向有评论信号，"
            "不产出跨方向共同需求"
        )

    # 去重：**跨方向与方向级一起去重**，同描述只保留层级更高的那条
    # （跨方向 > 方向级 > 未归属），避免同一条需求在两个分区重复出现。
    merged, dropped = _dedupe_needs(direction_needs + cross_needs)
    diagnostics.extend(f"dedup_dropped:{x}" for x in dropped)
    final_dir = [n for n in merged if n.level != "cross_direction"]
    final_cross = [n for n in merged if n.level == "cross_direction"]

    return final_dir, final_cross, diagnostics


def _dedupe_needs(
    needs: Sequence[ReaderNeed],
) -> Tuple[List[ReaderNeed], List[str]]:
    """同描述的需求只保留一条（优先保留跨方向层级更高的）。"""
    order = {"cross_direction": 0, "direction": 1, "unassigned": 2}
    best: Dict[str, ReaderNeed] = {}
    dropped: List[str] = []
    for n in needs:
        key = n.description.strip().lower()
        if not key:
            continue
        cur = best.get(key)
        if cur is None:
            best[key] = n
            continue
        if order.get(n.level, 3) < order.get(cur.level, 3):
            best[key] = n
            dropped.append(n.description)
        else:
            dropped.append(cur.description)
    return list(best.values()), dropped


def _resolve_signal_evidence(
    meta: Dict[str, Any],
    by_id: Dict[str, OwnWorkRecord],
) -> Optional[EvidenceRef]:
    """把信号引用解析成已核验的评论证据（回到原文定位）。"""
    nid = meta["note_id"]
    excerpt = meta["excerpt"]
    work = by_id.get(nid)
    if work is None or not excerpt:
        return None
    hit = locate_comment(work, comment_id=None, excerpt=excerpt)
    if hit is None:
        # 摘录被截断过，尝试前缀定位
        for cut in (120, 80, 40, 20):
            if len(excerpt) > cut:
                hit = locate_comment(work, comment_id=None, excerpt=excerpt[:cut])
                if hit is not None:
                    break
    if hit is None:
        return None
    return EvidenceRef(
        note_id=nid,
        kind="comment",
        comment_id=hit.comment_id,
        excerpt=(hit.text or "")[:180],
        source="opencli_comments",
        verified=True,
    )


def _need_confidence(
    *,
    work_coverage: int,
    support_count: int,
    has_counter: bool,
) -> Tuple[str, str]:
    """诚实置信：作品覆盖度是主因，评论条数只是佐证。

    - 只有 1 篇作品 → low（单篇信号不能包装成账号规律）
    - 有反例 → low
    - 跨 ≥3 篇且证据充足 → medium（不到 high：未做独立复核）
    """
    if work_coverage <= 1:
        return (
            "low",
            f"仅出现在 1 篇作品（{support_count} 条评论）："
            "属于孤立信号，不代表账号普遍需求。",
        )
    if has_counter:
        return (
            "low",
            f"跨 {work_coverage} 篇作品、{support_count} 条证据，但存在已核验反例；"
            "仅作有限观察。",
        )
    if work_coverage >= 3 and support_count >= 3:
        return (
            "medium",
            f"跨 {work_coverage} 篇作品、{support_count} 条已核验证据；"
            "未经更多样本复核，不作 high。",
        )
    return (
        "low",
        f"跨 {work_coverage} 篇作品、{support_count} 条已核验证据；"
        "证据量偏少，仅作有限观察。",
    )


def split_needs_by_repetition(
    needs: Sequence[ReaderNeed],
) -> Tuple[List[ReaderNeed], List[ReaderNeed]]:
    """拆分为「跨作品重复需求」与「孤立信号」两组。

    报告层不得把这两组混为一谈。
    """
    repeated = [n for n in needs if n.repeated_across_works]
    isolated = [n for n in needs if not n.repeated_across_works]
    return repeated, isolated


__all__ = [
    "MIN_DIRECTION_WORKS",
    "MIN_WORK_COVERAGE",
    "split_needs_by_repetition",
    "synthesize_content_directions",
    "synthesize_reader_needs",
    "synthesize_reader_needs_layered",
]
