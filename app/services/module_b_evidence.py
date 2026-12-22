"""跨作品 / 候选证据核验：只接受能在 Dataset 原文中定位的真实正文或评论。"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from app.models.module_b_analysis import CommentSignal, EvidenceRef
from app.models.own_account import OwnCommentRecord, OwnWorkRecord


def normalize_text(text: str) -> str:
    s = (text or "").replace("\u3000", " ").replace("\xa0", " ")
    s = re.sub(r"\s+", "", s)
    return s.strip().lower()


def works_by_id(works: Sequence[OwnWorkRecord]) -> Dict[str, OwnWorkRecord]:
    return {w.note_id: w for w in works if w.note_id}


def filter_valid_note_ids(
    note_ids: Iterable[str], allowed: Set[str]
) -> Tuple[List[str], List[str]]:
    ok: List[str] = []
    bad: List[str] = []
    seen: Set[str] = set()
    for raw in note_ids:
        nid = str(raw or "").strip()
        if not nid or nid in seen:
            continue
        seen.add(nid)
        if nid in allowed:
            ok.append(nid)
        else:
            bad.append(nid)
    return ok, bad


def _comment_matches_id(c: OwnCommentRecord, comment_id: str) -> bool:
    cid = (c.comment_id or "").strip()
    return bool(cid) and cid == comment_id.strip()


def _excerpt_in_text(excerpt: str, full: str) -> bool:
    ne = normalize_text(excerpt)
    nf = normalize_text(full)
    # 中文短评常见 2–3 字；过短（1）仍拒绝
    if len(ne) < 2 or not nf:
        return False
    return ne in nf


def locate_comment(
    work: OwnWorkRecord,
    *,
    comment_id: Optional[str],
    excerpt: str,
) -> Optional[OwnCommentRecord]:
    comments = [
        c
        for c in (work.comments or [])
        if c.attribution_ok and (c.text or "").strip()
    ]
    if comment_id:
        for c in comments:
            if _comment_matches_id(c, comment_id):
                if excerpt and not _excerpt_in_text(excerpt, c.text or ""):
                    # id 命中但摘录对不上：拒绝（防错配）
                    return None
                return c
        return None
    if not excerpt:
        return None
    hits = [c for c in comments if _excerpt_in_text(excerpt, c.text or "")]
    if len(hits) == 1:
        return hits[0]
    return None  # 0 或多义


def locate_excerpt_across_works(
    excerpt: str, works: Sequence[OwnWorkRecord]
) -> Optional[Tuple[str, str, Optional[str], str]]:
    """无 noteId 时跨作品唯一定位。返回 (note_id, kind, comment_id, canon_excerpt)。

    多命中或零命中 → None（禁止默认第一篇）。
    """
    if not excerpt or len(normalize_text(excerpt)) < 2:
        return None
    hits: List[Tuple[str, str, Optional[str], str]] = []
    for w in works:
        body = (w.content or "").strip()
        if w.body_status == "success" and body and _excerpt_in_text(excerpt, body):
            canon = _canon_body_excerpt(body, excerpt)
            if canon:
                hits.append((w.note_id, "body", None, canon))
        for c in w.comments or []:
            if not c.attribution_ok or not (c.text or "").strip():
                continue
            if _excerpt_in_text(excerpt, c.text):
                hits.append(
                    (w.note_id, "comment", c.comment_id, (c.text or "")[:180])
                )
    # 去重同 note+kind+comment
    uniq = []
    seen = set()
    for h in hits:
        key = (h[0], h[1], h[2] or "", normalize_text(h[3])[:40])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(h)
    if len(uniq) == 1:
        return uniq[0]
    return None


def _canon_body_excerpt(body: str, excerpt: str) -> Optional[str]:
    """返回原文中可定位的实际片段；无法可靠还原时返回 None（禁止用正文开头冒充）。"""
    body = body or ""
    excerpt = (excerpt or "").strip()
    if not body or not excerpt:
        return None
    # 原文直接子串（最常见）
    if excerpt in body:
        return excerpt if len(excerpt) <= 220 else excerpt[:220]
    # 空白归一化匹配后，映射回原文起止下标
    ne = normalize_text(excerpt)
    if len(ne) < 2:
        return None
    orig_index_for_norm: List[int] = []
    norm_chars: List[str] = []
    for i, ch in enumerate(body):
        if ch in ("\u3000", "\xa0") or ch.isspace():
            continue
        norm_chars.append(ch.lower())
        orig_index_for_norm.append(i)
    nb = "".join(norm_chars)
    idx = nb.find(ne)
    if idx < 0 or idx >= len(orig_index_for_norm):
        return None
    end_norm = idx + len(ne) - 1
    if end_norm >= len(orig_index_for_norm):
        return None
    start_orig = orig_index_for_norm[idx]
    end_orig = orig_index_for_norm[end_norm] + 1
    slice_ = body[start_orig:end_orig]
    if not slice_ or ne not in normalize_text(slice_):
        return None
    if len(slice_) > 220:
        # 截断时仍须保留匹配内容：从匹配起点起取 220
        slice_ = body[start_orig : start_orig + 220]
        if ne not in normalize_text(slice_):
            return None
    return slice_


def verify_raw_evidence(
    raw: Any,
    *,
    works: Sequence[OwnWorkRecord],
    allowed_note_ids: Set[str],
    default_note_ids: Optional[Sequence[str]] = None,
) -> Tuple[Optional[EvidenceRef], Optional[str]]:
    """核验单条 LLM/结构证据。失败返回 (None, reason)。

    禁止：把缺失 noteId 的字符串摘录默认挂到 default_note_ids[0]。
    """
    by = works_by_id(works)
    note_id = ""
    kind_hint = ""
    comment_id = None
    excerpt = ""
    # STAGE18C B 方案：模型生成的证据标识。透传保留，核验规则不读它。
    evidence_id: Optional[str] = None

    if isinstance(raw, EvidenceRef):
        note_id = (raw.note_id or "").strip()
        kind_hint = raw.kind or ""
        comment_id = raw.comment_id
        excerpt = (raw.excerpt or "").strip()
        evidence_id = (raw.evidence_id or "").strip() or None
        if "SYNTHETIC" in (raw.source or "").upper():
            return None, "synthetic_source"
    elif isinstance(raw, dict):
        note_id = str(raw.get("note_id") or raw.get("noteId") or "").strip()
        kind_hint = str(raw.get("kind") or raw.get("type") or "").strip().lower()
        comment_id = raw.get("comment_id") or raw.get("commentId")
        if comment_id is not None:
            comment_id = str(comment_id).strip() or None
        excerpt = str(raw.get("excerpt") or raw.get("text") or "").strip()
        evidence_id = str(raw.get("evidence_id") or "").strip() or None
        src = str(raw.get("source") or "")
        if "SYNTHETIC" in src.upper():
            return None, "synthetic_source"
    elif isinstance(raw, str):
        excerpt = raw.strip()
        note_id = ""
    else:
        return None, "invalid_raw"

    if not excerpt and not comment_id:
        return None, "empty_excerpt"

    # 无 noteId：仅当跨作品唯一定位成功才接受
    if not note_id:
        located = locate_excerpt_across_works(excerpt, works)
        if located is None:
            return None, "unlocated_or_ambiguous_excerpt"
        note_id, kind, comment_id, canon = located
        if note_id not in allowed_note_ids:
            return None, "note_id_not_in_sample"
        source = "opencli_note" if kind == "body" else "opencli_comments"
        return (
            EvidenceRef(
                note_id=note_id,
                kind=kind,  # type: ignore[arg-type]
                comment_id=comment_id,
                excerpt=canon[:180],
                source=source,
                verified=True,
                evidence_id=evidence_id,
            ),
            None,
        )

    if note_id not in allowed_note_ids or note_id not in by:
        return None, "note_id_not_in_sample"

    work = by[note_id]

    # 按提示 kind 优先；找不到则尝试另一种并修正来源（允许修正，禁止伪造）
    tried_body = False
    tried_comment = False

    def as_body() -> Optional[EvidenceRef]:
        nonlocal tried_body
        tried_body = True
        body = (work.content or "").strip()
        if work.body_status != "success" or not body:
            return None
        if not excerpt:
            return None
        if not _excerpt_in_text(excerpt, body):
            return None
        canon = _canon_body_excerpt(body, excerpt)
        if not canon:
            return None
        return EvidenceRef(
            note_id=note_id,
            kind="body",
            comment_id=None,
            excerpt=canon[:220],
            source="opencli_note",
            verified=True,
            evidence_id=evidence_id,
        )

    def as_comment() -> Optional[EvidenceRef]:
        nonlocal tried_comment
        tried_comment = True
        c = locate_comment(work, comment_id=comment_id, excerpt=excerpt)
        if c is None:
            return None
        return EvidenceRef(
            note_id=note_id,
            kind="comment",
            comment_id=c.comment_id,
            excerpt=(c.text or "")[:180],
            source="opencli_comments",
            verified=True,
            evidence_id=evidence_id,
        )

    prefer_body = kind_hint in ("body", "正文", "content")
    prefer_comment = kind_hint in ("comment", "评论", "comments", "")

    if prefer_body:
        hit = as_body()
        if hit:
            return hit, None
        hit = as_comment()
        if hit:
            return hit, None  # 修正：标成评论
        return None, "body_excerpt_not_found"
    if prefer_comment or kind_hint == "":
        hit = as_comment()
        if hit:
            return hit, None
        hit = as_body()
        if hit:
            return hit, None  # 修正：标成正文
        return None, "comment_excerpt_not_found"

    # 未知 kind：两边都试
    hit = as_comment() or as_body()
    if hit:
        return hit, None
    return None, "excerpt_not_found"


def verify_evidence_list(
    raws: Sequence[Any],
    *,
    works: Sequence[OwnWorkRecord],
    allowed_note_ids: Set[str],
) -> Tuple[List[EvidenceRef], List[str]]:
    ok: List[EvidenceRef] = []
    rejects: List[str] = []
    seen: Set[str] = set()
    for raw in raws or []:
        ref, reason = verify_raw_evidence(
            raw, works=works, allowed_note_ids=allowed_note_ids
        )
        if ref is None:
            rejects.append(reason or "rejected")
            continue
        key = f"{ref.note_id}|{ref.kind}|{ref.comment_id or ''}|{normalize_text(ref.excerpt)[:60]}"
        if key in seen:
            continue
        seen.add(key)
        ok.append(ref)
    return ok, rejects


# --- STAGE18C B 方案：claims ↔ evidence 的**结构覆盖**校验 ---

#: 结构覆盖失败的 6 类原因（可追踪）
CLAIM_COVERAGE_REASONS = (
    "NO_CLAIMS_PROVIDED",
    "NO_EVIDENCE_FOR_CLAIM",
    "DANGLING_EVIDENCE_REF",
    "UNVERIFIED_EVIDENCE_REF",
    "POLARITY_COVERAGE_GAP",
    "EVIDENCE_SIDE_MISMATCH",
)


def verify_claim_coverage(
    claims: Sequence[Any],
    *,
    supporting_evidence: Sequence[EvidenceRef],
    counter_evidence: Sequence[EvidenceRef],
    allow_empty_claims: bool = False,
) -> Tuple[bool, List[str]]:
    """校验「原子子主张 ↔ 证据引用」的**结构覆盖**。

    ## 这个函数做什么 / 不做什么

    **做**：纯机械的结构检查，5 条规则，全部确定性可判定。

    **不做**：**任何语义蕴含判断**。本函数**不能**判断某条引用的证据内容
    是否**真的证明**了对应子主张。结构完整 ≠ 论断正确。

    ## 已知能力边界（不可伪装成完整性验证）

    `polarity` 由**模型自报**。本函数能检查**已声明**的 positive/negative
    双向立场是否各自有已验证证据，**但不能发现模型漏报了另一种立场** ——
    若模型只生成 negative claim 而漏掉本应存在的 positive claim，
    仅凭现有结构无法知道它漏了。

    ## 空 claims 的处理（重要）

    `allow_empty_claims=False`（默认）时，**空 claims 视为失败**，
    记 `NO_CLAIMS_PROVIDED`。

    理由：空 claims 会让**整个结构覆盖检查被绕过** —— 如果模型不生成 claims，
    那么「引用是否有效」「子主张是否被证据覆盖」全部无从检查，
    观察就会以「passed」的形式**绕过**结构覆盖闸门。
    这与「不新增规则评分层」的初衷相反：结构层一旦可被静默绕过，就失去意义。

    `allow_empty_claims=True` 仅为**向后兼容旧数据**而设：
    历史记录（STAGE18 及更早）没有 claims 字段，若不豁免则全部旧记录会被
    标记为失败。该豁免**只适用于旧记录读取路径**，
    **新生成的响应一律走 `allow_empty_claims=False`**。

    ## 规则

    0. claims 非空（`allow_empty_claims=False` 时）→ 否则 `NO_CLAIMS_PROVIDED`
    1. 每个 claim 至少 1 个 `evidence_refs` → 否则 `NO_EVIDENCE_FOR_CLAIM`
    2. 每个引用必须在**本观察**的证据集合（supporting + counter）中存在
       → 否则 `DANGLING_EVIDENCE_REF`
    3. 被引用证据必须 `verified=True` → 否则 `UNVERIFIED_EVIDENCE_REF`
    4. 若声明了 positive 与 negative 两种 polarity，两侧各自至少 1 条已验证证据
       → 否则 `POLARITY_COVERAGE_GAP`
    5. 引用 counter 侧证据的 claim，其引用必须能在 counter 集合中解析
       （侧别错配检查）→ 否则 `EVIDENCE_SIDE_MISMATCH`

    ## 返回

    `(passed, notes)` —— `notes` 是原因常量的**可追踪列表**（`原因:细节`）。
    校验失败**不会**丢弃观察，只返回原因供调用方记录。
    """

    notes: List[str] = []
    claim_list = list(claims or [])

    # 规则 0（前置）：证据 id 必须非空且唯一 —— 否则引用无法建立
    sup_ids: Set[str] = set()
    ctr_ids: Set[str] = set()
    dup_ids: Set[str] = set()
    missing_id = 0
    for ref in supporting_evidence or []:
        eid = (getattr(ref, "evidence_id", None) or "").strip()
        if not eid:
            missing_id += 1
            continue
        if eid in sup_ids:
            dup_ids.add(eid)
        sup_ids.add(eid)
    for ref in counter_evidence or []:
        eid = (getattr(ref, "evidence_id", None) or "").strip()
        if not eid:
            missing_id += 1
            continue
        if eid in ctr_ids:
            dup_ids.add(eid)
        ctr_ids.add(eid)
    all_ids = sup_ids | ctr_ids

    if not claim_list:
        if not allow_empty_claims:
            # 空 claims 会绕过整个结构覆盖闸门 → 明确记为失败
            notes.append("NO_CLAIMS_PROVIDED:claims_empty")
            return False, notes
        # 仅旧数据兼容路径：豁免，不做结构判定
        return True, []

    # 前置问题先记录（不影响后续规则判定）
    if missing_id:
        notes.append(f"DANGLING_EVIDENCE_REF:missing_evidence_id×{missing_id}")
    for eid in sorted(dup_ids):
        notes.append(f"EVIDENCE_SIDE_MISMATCH:duplicate_evidence_id:{eid}")

    # 规则 1 + 2 + 3 + 5
    polarity_seen: Set[str] = set()
    polarity_has_verified: Dict[str, bool] = {}

    for idx, claim in enumerate(claim_list):
        text = str(getattr(claim, "text", "") or "").strip()
        polarity = str(getattr(claim, "polarity", "neutral") or "neutral").strip()
        raw_refs = getattr(claim, "evidence_refs", None) or []
        refs = [str(x or "").strip() for x in raw_refs if str(x or "").strip()]

        # polarity 是 claim 的**立场**，与证据在哪一侧无关。
        # 必须在引用检查之前登记，否则「已声明但无有效证据」的一侧会被漏记。
        is_stance_side = polarity in ("positive", "negative")
        if is_stance_side:
            polarity_seen.add(polarity)

        # 规则 1
        if not refs:
            notes.append(f"NO_EVIDENCE_FOR_CLAIM:claim[{idx}]{text[:40]}")
            continue

        has_verified = False
        for eid in refs:
            # 规则 2
            if eid not in all_ids:
                notes.append(f"DANGLING_EVIDENCE_REF:claim[{idx}]{eid}")
                continue
            # 规则 5：侧别可识别性（引用必须落在某一侧；两侧重复 id 视为错配）
            in_sup = eid in sup_ids
            in_ctr = eid in ctr_ids
            if in_sup and in_ctr:
                notes.append(f"EVIDENCE_SIDE_MISMATCH:claim[{idx}]{eid}")
                continue
            ref = None
            for candidate in list(supporting_evidence or []) + list(counter_evidence or []):
                if (getattr(candidate, "evidence_id", None) or "").strip() == eid:
                    ref = candidate
                    break
            # 规则 3
            if ref is None or not getattr(ref, "verified", False):
                notes.append(f"UNVERIFIED_EVIDENCE_REF:claim[{idx}]{eid}")
                continue
            has_verified = True

        if is_stance_side and has_verified:
            polarity_has_verified[polarity] = True

    # 规则 4：已声明的双向立场必须各自有已验证证据
    if "positive" in polarity_seen and "negative" in polarity_seen:
        for side in ("positive", "negative"):
            if not polarity_has_verified.get(side, False):
                notes.append(f"POLARITY_COVERAGE_GAP:{side}")

    passed = not notes
    return passed, notes


def verify_content_structure_evidence(
    raw_evidence: Sequence[Any],
    *,
    work: OwnWorkRecord,
    allowed_note_ids: Set[str],
) -> Tuple[List[EvidenceRef], List[str]]:
    """核验作品内容结构分析引用的正文证据。

    内容结构结论必须能落到**本篇正文**上：
    - 证据 kind 必须是 body；
    - note_id 必须是本篇；
    - 摘录必须能在正文中定位（唯一）。

    返回 (已核验证据, 拒收原因)。
    """
    ok: List[EvidenceRef] = []
    rejects: List[str] = []
    if work.note_id not in allowed_note_ids:
        return [], ["note_id_not_in_sample"]
    for raw in raw_evidence or []:
        if isinstance(raw, EvidenceRef):
            raw = raw.model_dump()
        if not isinstance(raw, dict):
            rejects.append("invalid_raw")
            continue
        # LLM 可能用 excerpt / text / quote 等不同字段名承载原文片段。
        # 这里做字段名归一，而不是要求模型严格遵守某个名字——
        # 字段名不统一不该导致**证据内容被丢弃**。
        excerpt = str(
            raw.get("excerpt") or raw.get("text") or raw.get("quote") or ""
        ).strip()
        kind_hint = str(raw.get("kind") or raw.get("type") or "body").strip()
        comment_id = raw.get("comment_id") or raw.get("commentId")
        ref, reason = verify_raw_evidence(
            {
                "note_id": str(raw.get("note_id") or work.note_id),
                "kind": kind_hint,
                "comment_id": comment_id,
                "excerpt": excerpt,
            },
            works=[work],
            allowed_note_ids=allowed_note_ids,
        )
        if ref is None:
            rejects.append(reason or "rejected")
            continue
        if ref.kind != "body":
            rejects.append("not_body_evidence")
            continue
        if ref.note_id != work.note_id:
            rejects.append("note_id_mismatch")
            continue
        ok.append(ref)
    return ok, rejects


def verify_comment_signals(
    raw_signals: Sequence[Any],
    *,
    work: OwnWorkRecord,
    allowed_note_ids: Set[str],
) -> Tuple[List[CommentSignal], List[str]]:
    """核验评论信号分类：每条必须绑定本篇真实评论原文。

    返回 (已核验信号, 拒收原因)。
    """
    ok: List[CommentSignal] = []
    rejects: List[str] = []
    if work.note_id not in allowed_note_ids:
        return [], ["note_id_not_in_sample"]
    for raw in raw_signals or []:
        if isinstance(raw, CommentSignal):
            excerpt = (raw.excerpt or "").strip()
            comment_id = raw.comment_id
            signal_type = raw.signal_type
            strength = raw.signal_strength
        elif isinstance(raw, dict):
            excerpt = str(
                raw.get("excerpt") or raw.get("text") or raw.get("comment") or ""
            ).strip()
            comment_id = raw.get("comment_id") or raw.get("commentId")
            signal_type = str(raw.get("signal_type") or raw.get("type") or "")
            strength = str(raw.get("signal_strength") or raw.get("strength") or "")
        else:
            rejects.append("invalid_raw")
            continue

        if not excerpt:
            rejects.append("empty_excerpt")
            continue
        if signal_type not in (
            "agreement",
            "question",
            "unmet_need",
            "objection",
            "correction",
            "content_request",
            "low_value",
        ):
            rejects.append("invalid_signal_type")
            continue
        if strength not in ("weak", "medium", "strong"):
            strength = "weak"

        ref, reason = verify_raw_evidence(
            {
                "note_id": work.note_id,
                "kind": "comment",
                "comment_id": comment_id,
                "excerpt": excerpt,
            },
            works=[work],
            allowed_note_ids=allowed_note_ids,
        )
        if ref is None:
            rejects.append(reason or "rejected")
            continue
        ok.append(
            CommentSignal(
                signal_type=signal_type,  # type: ignore[arg-type]
                excerpt=ref.excerpt,
                note_id=work.note_id,
                comment_id=ref.comment_id,
                signal_strength=strength,  # type: ignore[arg-type]
                verified=True,
            )
        )
    return ok, rejects
