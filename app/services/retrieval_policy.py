"""CreatorReferenceProfile → RetrievalPolicy，并合并进检索词 / 排序。

优先级：用户明确需求 > ResearchBrief 约束 > 可选参考偏好。
评论为 0 时不把 discussion_signals 当成读者偏好。
"""

from __future__ import annotations

import re
from typing import Any, List, Optional, Sequence

from app.models.schemas import (
    CreatorReferenceProfile,
    ResearchBrief,
    RetrievalPolicy,
    SearchCrawlRequest,
)

_MAX_EXPANSIONS = {"high": 6, "medium": 4, "low": 2, "unknown": 0}

# 材料形式词：从 Brief/策略文本中抽取，不是某个垂类品牌词。
_FORM_HINTS = (
    "清单",
    "汇总",
    "新发行",
    "新专辑",
    "新专",
    "名单",
    "周更",
    "栏目",
    "专辑推荐",
    "发行整理",
)
# 常见「领域标签命中但形式不符」的体裁；有正文/标题证据才用。
_FORM_MISMATCH_HINTS = (
    "插画",
    "绘画",
    "贺图",
    "官图",
    "服设",
    "漫展",
    "活动预告",
    "活动预览",
    "宣群",
    "同人图",
    "头像",
)


def _clean_terms(items: Optional[Sequence[Any]], *, limit: int = 16) -> List[str]:
    out: List[str] = []
    seen = set()
    for raw in items or []:
        t = str(raw or "").strip()
        if len(t) < 2:
            continue
        key = t.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
        if len(out) >= limit:
            break
    return out


def _term_overlap(user_terms: Sequence[str], policy_terms: Sequence[str]) -> bool:
    """用完整词/子串判断同向，避免长句滑窗误匹配。"""
    users = [str(t).strip() for t in user_terms if str(t).strip()]
    pols = [str(t).strip() for t in policy_terms if str(t).strip()]
    for u in users:
        uc = u.casefold()
        if len(uc) < 2:
            continue
        for p in pols:
            pc = p.casefold()
            if len(pc) < 2:
                continue
            if uc in pc or pc in uc:
                return True
            if (
                len(uc) >= 2
                and len(pc) >= 2
                and uc[:2] == pc[:2]
                and "\u4e00" <= u[0] <= "\u9fff"
            ):
                return True
    return False


def policy_from_profile(profile: CreatorReferenceProfile) -> RetrievalPolicy:
    coll = profile.collection
    comments_ok = int(coll.comments_ok or 0)
    rp = profile.retrieval_preferences
    lenses = list(profile.research_lens or [])
    preferred = [x.lens for x in lenses if x.priority == "default_primary" and (x.lens or "").strip()]
    secondary = [x.lens for x in lenses if x.priority == "default_secondary" and (x.lens or "").strip()]
    avoided = [x.lens for x in lenses if x.priority == "default_avoid" and (x.lens or "").strip()]
    expansions = _clean_terms(list(rp.keyword_expansions or []) + list(profile.recurring_topics or []))
    materials = _clean_terms(list(rp.preferred_materials or []) + list(profile.content_types or []))
    # 评论为 0：禁止把讨论信号写成「读者偏好」扩词，也不把投稿/评论材料当真实读者趋势
    notes = []
    if comments_ok <= 0:
        notes.append("comments_ok=0，未使用 discussion_signals 作为检索偏好")
        expansions = [t for t in expansions if not re.search(r"读者|评论|讨论趋势", t)]
        materials = [t for t in materials if not re.search(r"读者|评论|讨论趋势", t)]
    conf = profile.overall_confidence if profile.overall_confidence in ("unknown", "low", "medium", "high") else "unknown"
    allow_exp = conf in ("medium", "high", "low")
    allow_rank = conf in ("medium", "high", "low")
    if conf == "unknown":
        notes.append("置信 unknown，不扩展检索词、不施加排序偏置")
        allow_exp = False
        allow_rank = False
    return RetrievalPolicy(
        profile_id=profile.profile_id,
        profile_version=int(profile.version or 0),
        confidence=conf,  # type: ignore[arg-type]
        source_sample_count=len(profile.samples or []),
        source_body_ok=int(coll.body_ok or 0),
        source_comments_ok=comments_ok,
        preferred_lenses=preferred,
        secondary_lenses=secondary,
        avoided_lenses=avoided,
        query_expansions=expansions,
        preferred_material_types=materials,
        ranking_signals=_clean_terms(list(rp.ranking_signals or []) + preferred),
        downrank_rules=_clean_terms(
            list(rp.demote_when or []) + list(rp.hard_excludes or []) + avoided
        ),
        allow_query_expansion=allow_exp,
        allow_ranking_bias=allow_rank,
        notes="; ".join(notes),
    )


def resolve_policy(request: Optional[SearchCrawlRequest]) -> Optional[RetrievalPolicy]:
    if request is None:
        return None
    pid = (getattr(request, "creator_reference_profile_id", None) or "").strip()
    if not pid:
        return None
    try:
        from app.services.creator_reference_store import load_profile

        rec = load_profile(pid, version=getattr(request, "creator_reference_version", None))
    except Exception:
        return None
    if rec is None or rec.status not in ("confirmed", "draft"):
        return None
    return policy_from_profile(rec)


def brief_compatible_with_policy(brief: Optional[ResearchBrief], policy: RetrievalPolicy) -> bool:
    """参考卡领域与本次 Brief 是否同向。不同向则不加扩词、不加排序偏置。"""
    if brief is None:
        return False
    user_terms = list(brief.search_keywords or []) + list(brief.aliases or []) + list(
        brief.relevance_terms or []
    )
    for extra in (brief.subject, brief.domain, brief.task_goal):
        if extra:
            user_terms.append(str(extra))
    pol_terms = list(policy.query_expansions or []) + list(
        policy.preferred_material_types or []
    )
    # 视角长句不参与兼容判断，避免「避免/读者」等泛词误匹配
    return _term_overlap(user_terms, pol_terms)


def _hints_in_blob(blob: str, hints: Sequence[str]) -> List[str]:
    text = blob or ""
    out: List[str] = []
    for h in hints:
        if h and h in text and h not in out:
            out.append(h)
    return out


def form_cues_for(brief: Optional[ResearchBrief], policy: Optional[RetrievalPolicy]) -> List[str]:
    parts: List[str] = []
    if brief is not None:
        parts.extend(
            [
                str(brief.task_goal or ""),
                str(brief.subject or ""),
                " ".join(brief.search_keywords or []),
            ]
        )
    if policy is not None:
        parts.extend(policy.preferred_material_types or [])
        parts.extend(policy.preferred_lenses or [])
        parts.extend(policy.ranking_signals or [])
    return _hints_in_blob(" ".join(parts), _FORM_HINTS)


def domain_seeds_for(brief: ResearchBrief, policy: RetrievalPolicy) -> List[str]:
    """只用与 Brief 同向、且短到能当搜索词的领域锚，不用宽泛独立标签去占预算。"""
    user_terms = list(brief.search_keywords or []) + list(brief.aliases or []) + list(
        brief.relevance_terms or []
    )
    for extra in (brief.subject, brief.domain, brief.task_goal):
        if extra:
            user_terms.append(str(extra))
    lens_blob = " ".join(
        list(policy.preferred_lenses or [])
        + list(policy.secondary_lenses or [])
        + list(policy.preferred_material_types or [])
    )
    seeds: List[str] = []
    for e in policy.query_expansions or []:
        t = str(e or "").strip()
        if len(t) < 2 or len(t) > 16:
            continue
        if t in _FORM_HINTS:
            continue
        aligned = _term_overlap([t], user_terms) or (t in lens_blob)
        if not aligned:
            continue
        if any(t.casefold() == s.casefold() for s in seeds):
            continue
        seeds.append(t)
        if len(seeds) >= 3:
            break
    return seeds


def _strip_subject_tokens(term: str, subject_tokens: Sequence[str]) -> str:
    """去掉主体/别名后剩下的修饰部分（用于严格同源判定）。"""
    t = " ".join(str(term or "").split())
    if not t:
        return ""
    for tok in sorted((str(s).strip() for s in subject_tokens if str(s).strip()), key=len, reverse=True):
        if not tok:
            continue
        # 整词或子串剥离（大小写不敏感）
        pattern = re.compile(re.escape(tok), re.IGNORECASE)
        t = pattern.sub(" ", t)
    return " ".join(t.split()).casefold()


def _same_intent_strict(a: str, b: str, subject_tokens: Sequence[str]) -> bool:
    """
    严格同源：去掉主体词后剩余修饰部分完全一致才判同源。
    不再用 _term_overlap 的「前 2 字相同」规则（避免「鹿乃 推荐」vs「鹿乃 入坑」误折叠）。
    """
    if a.casefold() == b.casefold():
        return True
    ra = _strip_subject_tokens(a, subject_tokens)
    rb = _strip_subject_tokens(b, subject_tokens)
    if not ra or not rb:
        # 剥光后只剩主体 → 视为「主体检索」同源
        return (not ra and not rb)
    return ra == rb


def _overlap_strength(
    term: str,
    anchors: Sequence[str],
    *,
    subject_tokens: Sequence[str] = (),
) -> int:
    """排序权重（非布尔覆盖判定）：修饰部分与锚点的命中强度。

    主体词命中不计分（否则所有「鹿乃/hanser xxx」同分，打乱词序后选取集漂移）。
    """
    tc = (term or "").casefold()
    if len(tc) < 2:
        return 0
    modifier = _strip_subject_tokens(term, subject_tokens)
    score = 0
    for a in anchors:
        ac = str(a or "").strip().casefold()
        if len(ac) < 2:
            continue
        if modifier and len(modifier) >= 2 and modifier in ac:
            score += 4
            continue
        if ac in tc or tc in ac:
            score += 2
            continue
        for piece in re.split(r"[\s,/|、与和的]+", ac):
            piece = piece.strip()
            if len(piece) < 2:
                continue
            # 主体词命中不计分
            if any(piece == str(s).casefold() for s in subject_tokens if str(s).strip()):
                continue
            if piece in tc or (modifier and piece in modifier):
                score += 2
    return score


def select_brief_keywords_by_coverage(
    brief: ResearchBrief,
    *,
    max_queries: int,
) -> tuple[List[str], List[str]]:
    """
    M10a：覆盖度驱动的 Brief 词选取（Prompt 主导，代码只做精确去重 + 严格同源折叠 + 权重排序）。

    返回 (kept, dropped)。不把 _term_overlap 当作「已覆盖」的布尔判定。
    """
    from math import ceil

    cap = max(1, int(max_queries))
    # Step 1: 全量精确去重，不截断
    all_terms = _clean_terms(brief.search_keywords, limit=max(len(brief.search_keywords or []), 1) or 1)
    if not all_terms:
        return [], []
    if len(all_terms) <= cap:
        return all_terms, []

    subject_tokens = _clean_terms(
        [brief.subject or ""]
        + list(brief.aliases or [])
        + ([str(brief.subject).split()[0]] if brief.subject else []),
        limit=32,
    )

    # Step 2: 严格同源折叠
    groups: List[List[str]] = []
    for term in all_terms:
        placed = False
        for g in groups:
            if _same_intent_strict(term, g[0], subject_tokens):
                g.append(term)
                placed = True
                break
        if not placed:
            groups.append([term])

    # Step 3: 组内按与 creation_goal / research_request 的 overlap 强度排序（权重，非布尔）
    anchors = [
        str(brief.creation_goal or "").strip(),
        str(brief.research_request or "").strip(),
        str(brief.task_goal or "").strip(),
        str(brief.content_angle or "").strip(),
    ]
    anchors = [a for a in anchors if a]
    # 辅助：relevance_terms 也作弱权重
    anchors.extend(list(brief.relevance_terms or [])[:8])

    def _term_key(t: str):
        # 并列时用词面排序，保证打乱原序后选取集稳定（M10a-1）
        return (-_overlap_strength(t, anchors, subject_tokens=subject_tokens), t.casefold())

    ranked_groups: List[List[str]] = []
    for g in groups:
        ranked_groups.append(sorted(g, key=_term_key))

    # 组间按代表词强度排序；并列用词面，避免依赖原序
    ranked_groups.sort(key=lambda g: _term_key(g[0]))

    n_groups = len(ranked_groups)
    per_group = max(1, ceil(cap / n_groups)) if n_groups else cap

    kept: List[str] = []
    for g in ranked_groups:
        for t in g[:per_group]:
            if len(kept) >= cap:
                break
            if t not in kept:
                kept.append(t)
        if len(kept) >= cap:
            break

    # Step 4: 仍不足则按强度/词面补足（不依赖原序）
    if len(kept) < cap:
        for t in sorted(all_terms, key=_term_key):
            if t not in kept:
                kept.append(t)
            if len(kept) >= cap:
                break

    kept_set = set(kept)
    dropped = [t for t in all_terms if t not in kept_set]
    return kept, dropped


def merge_search_keywords(
    brief: ResearchBrief,
    policy: Optional[RetrievalPolicy],
    *,
    max_queries: Optional[int] = None,
    dropped_out: Optional[List[str]] = None,
) -> List[str]:
    """Brief 检索词在前；有卡时追加「领域锚 + 材料形式」完整查询，不追加裸领域词。

    M10a：Brief 侧按覆盖度选取（非纯原序截断）；dropped 可通过 dropped_out 取回。
    """
    cap_total = max(1, int(max_queries or 12))
    base, dropped = select_brief_keywords_by_coverage(brief, max_queries=cap_total)
    if dropped_out is not None:
        dropped_out.clear()
        dropped_out.extend(dropped)
    if policy is None or not policy.allow_query_expansion:
        return base
    if not brief_compatible_with_policy(brief, policy):
        return base
    excl = {t.casefold() for t in (brief.exclude_terms or []) if str(t).strip()}
    extra_budget = min(
        max(0, cap_total - len(base)),
        _MAX_EXPANSIONS.get(policy.confidence, 0),
    )
    if extra_budget <= 0:
        return base
    forms = form_cues_for(brief, policy)
    seeds = domain_seeds_for(brief, policy)
    extra: List[str] = []

    def _push(q: str) -> bool:
        q = " ".join(str(q or "").split())
        if len(q) < 2:
            return len(extra) >= extra_budget
        if any(x and x in q.casefold() for x in excl):
            return len(extra) >= extra_budget
        if any(q.casefold() == b.casefold() for b in base + extra):
            return False
        extra.append(q)
        return len(extra) >= extra_budget

    for seed in seeds:
        if not forms:
            break
        for form in forms[:2]:
            if form in seed:
                if _push(seed):
                    return base + extra
                continue
            if _push(f"{seed} {form}"):
                return base + extra
    if len(extra) < extra_budget and forms:
        brief_anchor = (base[0] if base else "").split()[0] if base else ""
        if brief_anchor:
            for form in forms[:extra_budget]:
                if _push(f"{brief_anchor} {form}"):
                    return base + extra
    return base + extra


def _match_pieces(terms: Sequence[str]) -> List[str]:
    """保留完整词条；仅按显式分隔符切开复合标签，避免 2 字滑窗误伤长正文。"""
    pieces: List[str] = []
    seen = set()
    for t in terms or []:
        raw = str(t or "").strip()
        if not raw:
            continue
        parts = [raw] + [p.strip() for p in re.split(r"[/|,，、]+", raw) if p.strip()]
        for p in parts:
            if p == raw:
                if len(p) < 2:
                    continue
            elif len(p) < 3:
                continue
            key = p.casefold()
            if key in seen:
                continue
            seen.add(key)
            pieces.append(p)
    return pieces


def _text_hits(text: str, terms: Sequence[str]) -> int:
    blob = (text or "").casefold()
    n = 0
    for t in _match_pieces(terms):
        if t.casefold() in blob:
            n += 1
    return n


def _policy_signals(title: str, content: str, policy: RetrievalPolicy) -> dict:
    text = f"{title or ''} {content or ''}"
    forms = form_cues_for(None, policy)
    form_hits = _text_hits(text, forms + list(policy.preferred_material_types or [])[:4])
    down = _text_hits(text, list(policy.downrank_rules or []) + list(policy.avoided_lenses or []))
    mismatch = _text_hits(text, _FORM_MISMATCH_HINTS) + down
    domain = _text_hits(text, list(policy.query_expansions or [])[:8])
    if form_hits == 0 and domain > 0:
        mismatch += 1
    return {
        "form_hits": form_hits,
        "mismatch": mismatch,
        "domain_hits": domain,
    }


def prerank_policy_delta(title: str, policy: Optional[RetrievalPolicy]) -> tuple[float, str]:
    if policy is None or not policy.allow_ranking_bias:
        return 0.0, ""
    sig = _policy_signals(title or "", "", policy)
    delta = 1.35 * min(sig["form_hits"], 3) - 1.2 * min(sig["mismatch"], 3) + 0.12 * min(
        sig["domain_hits"], 1
    )
    if policy.confidence == "low":
        delta *= 0.5
    reason = ""
    if sig["form_hits"]:
        reason = "材料形式命中"
    if sig["mismatch"]:
        reason = (reason + ";" if reason else "") + "形式不符降权"
    return round(delta, 4), reason


def deeprank_policy_delta(title: str, content: str, policy: Optional[RetrievalPolicy]) -> float:
    if policy is None or not policy.allow_ranking_bias:
        return 0.0
    sig = _policy_signals(title or "", content or "", policy)
    delta = 16.0 * min(sig["form_hits"], 4) - 14.0 * min(sig["mismatch"], 4) + 3.0 * min(
        sig["domain_hits"], 1
    )
    if policy.confidence == "low":
        delta *= 0.5
    return max(-48.0, min(48.0, delta))


def combine_deeprank_with_policy(base_score: float, policy_delta: float, max_base: float) -> float:
    """有策略时用组内相对互动分 + 视角命中，避免点赞量级淹没研究视角。"""
    import math

    denom = math.log1p(max(max_base, 0.0))
    rel = math.log1p(max(base_score, 0.0)) / denom if denom > 0 else 0.0
    return rel + (policy_delta / 48.0) * 1.4
