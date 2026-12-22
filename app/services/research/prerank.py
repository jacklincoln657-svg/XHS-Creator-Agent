"""PreRank：仅使用列表阶段实际字段，选出值得 DeepFetch 的候选。"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from math import floor
from typing import Any, Dict, List, Optional, Set, Tuple

from app.services.research.models import CandidateCard


def _within_one_year(date_str: Optional[str]) -> bool:
    if not date_str:
        return True  # 未知日期不在 PreRank 阶段否决
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            dt = datetime.strptime(date_str.strip(), fmt)
            return dt >= datetime.now() - timedelta(days=365)
        except ValueError:
            continue
    return True


def _card_keywords(card: CandidateCard) -> List[str]:
    kws = [str(k).strip() for k in (card.keywords or []) if str(k).strip()]
    if kws:
        return kws
    kw = str(card.keyword or "").strip()
    return [kw] if kw else []


def _score_cards(
    cards: List[CandidateCard],
    topic_words: Optional[List[str]] = None,
    retrieval_policy: Optional[object] = None,
) -> List[CandidateCard]:
    """打分并排序（不截断）；副作用：写入 prerank_score / prerank_reason。"""
    topic_words = topic_words or []
    usable = [c for c in cards if c.url and not c.is_video]
    if not usable:
        return []

    likes_present = [c.list_likes for c in usable if c.list_likes is not None]
    max_likes = max(likes_present) if likes_present else None

    author_counts: Counter = Counter()
    scored: List[CandidateCard] = []

    for card in usable:
        score = 1.0
        reasons = []

        if not _within_one_year(card.card_date):
            score -= 0.8
            reasons.append("可能超一年")
        elif card.card_date:
            score += 0.3
            reasons.append("有日期")

        if card.list_likes is not None and max_likes and max_likes > 0:
            rel = card.list_likes / max_likes
            score += 1.2 * rel
            reasons.append(f"列表赞相对={rel:.2f}")
        else:
            reasons.append("无列表互动字段")

        if card.title:
            score += 0.2
            if topic_words and any(w in card.title for w in topic_words):
                score += 0.8
                reasons.append("标题含话题词")
            if retrieval_policy is not None:
                from app.services.retrieval_policy import prerank_policy_delta

                delta, why = prerank_policy_delta(card.title, retrieval_policy)  # type: ignore[arg-type]
                if delta:
                    score += delta
                    if why:
                        reasons.append(why)

        if card.author:
            author_counts[card.author] += 1
            if author_counts[card.author] > 1:
                score -= 0.35 * (author_counts[card.author] - 1)
                reasons.append("同作者重复")

        card.prerank_score = round(score, 4)
        card.prerank_reason = ";".join(reasons)
        scored.append(card)

    scored.sort(key=lambda c: c.prerank_score, reverse=True)
    return scored


def _can_pick_author(card: CandidateCard, author_picked: Counter, *, soft: bool = False) -> bool:
    if not card.author:
        return True
    limit = 2
    if soft:
        return True
    return author_picked[card.author] < limit


def _allocate_two_stage(
    scored: List[CandidateCard],
    top_k: int,
) -> Tuple[List[CandidateCard], Dict[str, int]]:
    """
    两阶段名额分配（M10b v1.5）：
    1) 每个有去重候选的 query 先拿 1 个名额（桶内最高分）
    2) 剩余名额按全局 PreRank 排名补齐，单 query 不超过 floor(top_k*0.5)
       （仅当有效 query 数 ≥ 2 时启用防满）
    作者多样性：同作者最多 2；不足时放宽补齐。
    返回 (selected, phase_stats) 其中 phase_stats 含 phase1/phase2 计数。
    """
    if top_k <= 0 or not scored:
        return [], {"phase1": 0, "phase2": 0}

    by_query: Dict[str, List[CandidateCard]] = defaultdict(list)
    for card in scored:
        for kw in _card_keywords(card):
            by_query[kw].append(card)

    # Step 1: 过滤空桶（理论上不会，但防御）
    active_queries = [q for q, cards in by_query.items() if cards]
    if not active_queries:
        # 无 keywords 信息时退回纯全局排名
        return _select_global_with_author_cap(scored, top_k), {"phase1": 0, "phase2": 0}

    selected: List[CandidateCard] = []
    selected_urls: Set[str] = set()
    author_picked: Counter = Counter()
    # 统计「实际获得名额」归属：一篇只计一个 query（选中时的主归属）
    deep_owner: Dict[str, str] = {}  # url -> owning query

    per_query_count: Counter = Counter()
    multi_query = len(active_queries) >= 2
    cap_per_query = floor(top_k * 0.5) if multi_query else top_k

    def _try_add(card: CandidateCard, owner: str, *, soft_author: bool = False) -> bool:
        if card.url in selected_urls:
            return False
        if len(selected) >= top_k:
            return False
        if multi_query and per_query_count[owner] >= cap_per_query:
            return False
        if not _can_pick_author(card, author_picked, soft=soft_author):
            return False
        selected.append(card)
        selected_urls.add(card.url)
        deep_owner[card.url] = owner
        per_query_count[owner] += 1
        if card.author:
            author_picked[card.author] += 1
        return True

    # Step 2: 机会阶段 —— 每有候选的 query 至少 1 篇
    phase1 = 0
    for q in active_queries:
        if len(selected) >= top_k:
            break
        bucket = sorted(by_query[q], key=lambda c: c.prerank_score, reverse=True)
        for card in bucket:
            if _try_add(card, q):
                phase1 += 1
                break

    # Step 3+4: 排名阶段 + 防满
    phase2 = 0
    for card in scored:
        if len(selected) >= top_k:
            break
        if card.url in selected_urls:
            continue
        # 归属：优先选尚未超 cap、且属于该卡的 query 中当前名额最少者
        owners = _card_keywords(card) or ["(unknown)"]
        owners = [o for o in owners if o in active_queries] or owners
        # 跳过会使某 query 超 50% 的候选（多 query 时）
        eligible = [o for o in owners if (not multi_query) or per_query_count[o] < cap_per_query]
        if not eligible:
            continue
        owner = min(eligible, key=lambda o: (per_query_count[o], owners.index(o) if o in owners else 99))
        if _try_add(card, owner):
            phase2 += 1

    # 作者多样性裁剪过狠时，用分数补齐（放宽作者限制；防满仍保留）
    if len(selected) < top_k:
        for card in scored:
            if len(selected) >= top_k:
                break
            if card.url in selected_urls:
                continue
            owners = _card_keywords(card) or ["(unknown)"]
            owners = [o for o in owners if o in active_queries] or owners
            eligible = [o for o in owners if (not multi_query) or per_query_count[o] < cap_per_query]
            if not eligible:
                continue
            owner = min(eligible, key=lambda o: (per_query_count[o], 0))
            if _try_add(card, owner, soft_author=True):
                phase2 += 1

    # 把归属写进 reason，便于诊断（不改变分数）
    for card in selected:
        owner = deep_owner.get(card.url, "")
        if owner and "deep_owner=" not in (card.prerank_reason or ""):
            card.prerank_reason = (
                f"{card.prerank_reason};deep_owner={owner}" if card.prerank_reason else f"deep_owner={owner}"
            )

    return selected, {"phase1": phase1, "phase2": phase2, "deep_owner": deep_owner}


def _select_global_with_author_cap(scored: List[CandidateCard], top_k: int) -> List[CandidateCard]:
    selected: List[CandidateCard] = []
    author_picked: Counter = Counter()
    for card in scored:
        if len(selected) >= top_k:
            break
        if card.author and author_picked[card.author] >= 2:
            continue
        selected.append(card)
        if card.author:
            author_picked[card.author] += 1
    if len(selected) < top_k:
        selected_urls = {c.url for c in selected}
        for card in scored:
            if card.url not in selected_urls:
                selected.append(card)
                if len(selected) >= top_k:
                    break
    return selected


def build_keyword_coverage(
    all_cards: List[CandidateCard],
    selected: List[CandidateCard],
    *,
    executed_queries: Optional[List[str]] = None,
    deep_owner: Optional[Dict[str, str]] = None,
) -> Dict[str, dict]:
    """
    诊断字段：每个查询的 recalled / deduped / deep_read / shared_with。
    deep_read 按「实际获得名额归属」计，合计 == len(selected)。
    """
    queries = list(executed_queries or [])
    if not queries:
        seen = set()
        for c in all_cards:
            for kw in _card_keywords(c):
                if kw not in seen:
                    seen.add(kw)
                    queries.append(kw)

    # recalled：召回次数（按 keyword 首源计；若只有 keywords 列表则每个来源各计一次）
    recalled: Counter = Counter()
    deduped_urls: Dict[str, Set[str]] = defaultdict(set)
    for card in all_cards:
        kws = _card_keywords(card)
        for kw in kws:
            recalled[kw] += 1
            deduped_urls[kw].add(card.url)

    owner_map = deep_owner or {}
    if not owner_map:
        # 回退：用 selected 卡的 keyword（首源）作为归属
        for card in selected:
            owner_map[card.url] = (card.keyword or (_card_keywords(card) or [""])[0])

    deep_read: Counter = Counter()
    for card in selected:
        owner = owner_map.get(card.url) or card.keyword or ""
        if owner:
            deep_read[owner] += 1

    out: Dict[str, dict] = {}
    for kw in queries:
        shared = sorted(
            other
            for other in queries
            if other != kw and deduped_urls[kw] & deduped_urls[other]
        )
        out[kw] = {
            "recalled": int(recalled.get(kw, 0)),
            "deduped": len(deduped_urls.get(kw, set())),
            "deep_read": int(deep_read.get(kw, 0)),
            "shared_with": shared,
        }
    return out


def serialize_prerank_selected(selected: List[CandidateCard]) -> List[dict]:
    """O1：把实际 PreRank 入选卡序列化为观测行（不重算分）。"""
    rows: List[dict] = []
    for card in selected:
        rows.append(
            {
                "url": card.url or "",
                "score": float(card.prerank_score),
                "reason": card.prerank_reason or "",
                "keyword": card.keyword or "",
            }
        )
    return rows


def select_candidates_platform_order(
    cards: List[CandidateCard],
    *,
    limit: int,
    max_pool: int = 100,
    exclude_video: bool = True,
) -> List[CandidateCard]:
    """
    按召回池既有顺序截取深采/正文候选（平台返回序，非评分重排）。

    - 保持 CandidatePool 插入序（通常=各查询首次出现的列表序合并去重后的顺序）
    - 排除无 URL / 可选排除视频
    - 总数不超过 min(limit, max_pool)
    - 不计算点赞/标题/日期/作者分
    """
    if limit <= 0:
        return []
    cap = min(int(limit), int(max_pool))
    out: List[CandidateCard] = []
    seen: Set[str] = set()
    for card in cards:
        if len(out) >= cap:
            break
        url = (card.url or "").strip()
        if not url or url in seen:
            continue
        if exclude_video and bool(card.is_video):
            continue
        seen.add(url)
        out.append(card)
    return out


def _source_position_index(card: CandidateCard) -> Dict[str, int]:
    """该候选在各查询内的位置：{query: list_ord}。

    list_ord 缺失时按该查询内首次出现顺序补位（保证队列有序可比较）。
    """
    out: Dict[str, int] = {}
    for p in card.source_positions or []:
        if not isinstance(p, dict):
            continue
        q = str(p.get("query") or "").strip()
        if not q:
            continue
        raw = p.get("list_ord")
        try:
            pos = int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            pos = 0
        if pos <= 0:
            pos = 0  # 0 表示未知位置，排序时按查询内出现顺序兜底
        if q not in out or (out[q] == 0 and pos > 0):
            out[q] = pos
    if not out:
        # 无 source_positions 的候选：归入其 keyword 队列
        kw = str(card.keyword or "").strip()
        if kw:
            out[kw] = 0
    return out


def select_candidates_round_robin(
    cards: List[CandidateCard],
    *,
    limit: int,
    max_pool: int = 100,
    exclude_video: bool = True,
    queries: Optional[List[str]] = None,
) -> List[CandidateCard]:
    """
    按查询轮流分配深采/正文候选（Round-robin），保证多查询召回公平占位。

    规则：
    - 每个查询按其自身 list_ord 建立队列（平台原序）
    - 固定查询顺序，每轮每查询取一篇；某查询耗尽后其余继续
    - 同一 URL 全局只输出一次；被前一轮取走的候选在后续查询队列中跳过
    - 跳过重复 / 无 URL / 视频等无效候选，后续候选仍可补位
    - 总数不超过 min(limit, max_pool)
    - 不改变 CandidatePool 行为，不修改候选自身字段（source_positions 完整保留）

    queries：可选的固定查询顺序（通常为实际执行过的搜索词列表）。
              为 None 时按候选中首次出现的查询顺序。
    """
    if limit <= 0:
        return []
    cap = min(int(limit), int(max_pool))

    # 1) 建立 query -> 候选队列（按该 query 自身 list_ord 排序）
    queues: Dict[str, List[CandidateCard]] = defaultdict(list)
    query_order: List[str] = []
    fallback: List[CandidateCard] = []

    usable: List[CandidateCard] = []
    for card in cards:
        url = (card.url or "").strip()
        if not url:
            continue
        if exclude_video and bool(card.is_video):
            continue
        usable.append(card)

    for card in usable:
        pos_map = _source_position_index(card)
        if not pos_map:
            fallback.append(card)
            continue
        for q in pos_map:
            if q not in query_order:
                query_order.append(q)
            queues[q].append(card)

    # 2) 显式 queries 顺序优先（未出现的查询忽略）
    if queries:
        wanted = [str(q).strip() for q in queries if str(q).strip()]
        ordered = [q for q in wanted if q in queues]
        for q in query_order:
            if q not in ordered:
                ordered.append(q)
        query_order = ordered

    # 3) 队列内部按 list_ord 升序；位置未知(0)的按池内出现顺序靠后
    pool_index = {id(c): i for i, c in enumerate(usable)}
    for q in queues:
        queues[q].sort(
            key=lambda c: (
                _source_position_index(c).get(q, 0) or (10**9),
                pool_index.get(id(c), 10**9),
            )
        )

    # 4) 轮流取
    out: List[CandidateCard] = []
    seen: Set[str] = set()
    max_rounds = max((len(v) for v in queues.values()), default=0)
    for round_i in range(max_rounds):
        if len(out) >= cap:
            break
        for q in query_order:
            if len(out) >= cap:
                break
            queue = queues.get(q) or []
            if round_i >= len(queue):
                continue  # 该查询已耗尽
            card = queue[round_i]
            url = (card.url or "").strip()
            if not url or url in seen:
                continue  # 重复 / 已被别的查询先取走 → 继续本队列后续
            seen.add(url)
            out.append(card)

    # 5) 无来源记录的候选兜底追加
    if len(out) < cap:
        for card in fallback:
            if len(out) >= cap:
                break
            url = (card.url or "").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            out.append(card)

    return out


def build_round_robin_allocation(
    cards: List[CandidateCard],
    ranked: List[CandidateCard],
    *,
    executed_queries: Optional[List[str]] = None,
    limit: int = 0,
) -> Dict[str, Any]:
    """Round-robin 名额分配观测（阶段三生产接线）。

    记录每个查询：
    - ``recall_count``：该查询在召回池中命中的候选数（按 URL 去重后）
    - ``pool_first_count``：该查询作为「首次入池」来源的候选数
    - ``selected_count``：该查询实际获得的正文采集名额数
    - ``selected_urls`` / ``selected_list_ords``：具体入选的候选与该查询内的位置
    - ``shared_urls``：被多个查询共同命中的候选（去重证据）

    显式执行的查询若名额为 0，会在 ``zero_quota_queries`` 中列出（公平性告警）。
    """
    queries: List[str] = []
    for q in executed_queries or []:
        q = str(q).strip()
        if q and q not in queries:
            queries.append(q)

    # 召回池中每个查询命中的候选（按 URL 去重）
    recall_by_query: Dict[str, List[str]] = defaultdict(list)
    first_by_query: Dict[str, int] = defaultdict(int)
    shared: List[str] = []
    seen_global: Set[str] = set()
    for card in cards:
        url = (card.url or "").strip()
        if not url:
            continue
        pos_map = _source_position_index(card)
        hit_queries = [q for q in pos_map if q]
        for q in hit_queries:
            if q not in queries:
                queries.append(q)
            recall_by_query[q].append(url)
        if len(hit_queries) > 1:
            shared.append(url)
        if url not in seen_global:
            seen_global.add(url)
            if card.keyword:
                first_by_query[str(card.keyword).strip()] += 1

    # 入选候选按查询归属分配名额（多查询命中时归给所有命中查询）
    selected_by_query: Dict[str, List[dict]] = defaultdict(list)
    for card in ranked:
        url = (card.url or "").strip()
        pos_map = _source_position_index(card)
        entry = {
            "url": url,
            "list_ord": card.list_ord,
            "source_positions": list(card.source_positions or []),
        }
        hit = [q for q in pos_map if q]
        for q in hit:
            selected_by_query[q].append(entry)

    per_query: List[dict] = []
    for q in queries:
        recall_urls = list(dict.fromkeys(recall_by_query.get(q) or []))
        sel = selected_by_query.get(q) or []
        per_query.append(
            {
                "query": q,
                "recall_count": len(recall_urls),
                "pool_first_count": int(first_by_query.get(q, 0)),
                "selected_count": len(sel),
                "selected_list_ords": [e["list_ord"] for e in sel],
                "selected_urls": [e["url"] for e in sel],
            }
        )

    zero_quota = [
        p["query"]
        for p in per_query
        if p["recall_count"] > 0 and p["selected_count"] == 0
    ]

    return {
        "mode": "round_robin",
        "limit": int(limit),
        "total_selected": len(ranked),
        "total_recall": len(seen_global),
        "query_order": list(queries),
        "per_query": per_query,
        "zero_quota_queries": zero_quota,
        "shared_recall_count": len(set(shared)),
        "shared_recall_urls": sorted(set(shared))[:20],
    }


def serialize_recall_pool(cards: List[CandidateCard]) -> List[dict]:
    """漏斗观测：召回全池列表字段（不打分、不筛选）。"""
    rows: List[dict] = []
    for card in cards:
        kws = _card_keywords(card)
        rows.append(
            {
                "url": card.url or "",
                "title": (card.title or "")[:120],
                "list_likes": card.list_likes,
                "author": card.author or "",
                "keyword": card.keyword or "",
                "keywords": kws,
                "is_video": bool(card.is_video),
                "card_date": card.card_date or "",
                "list_ord": card.list_ord,
                "source_positions": list(card.source_positions or []),
            }
        )
    return rows


def serialize_prerank_decisions(
    pool_cards: List[CandidateCard],
    scored: List[CandidateCard],
    selected: List[CandidateCard],
) -> List[dict]:
    """
    漏斗观测：对召回池每张卡标记 PreRank 去留（不改选取结果）。
    - selected=True：进入深采名额
    - selected=False 且有 score：打过分但未入选
    - selected=False 且 skip_reason：未进入打分（视频/无 URL）
    """
    selected_urls = {c.url for c in selected if c.url}
    scored_by_url = {c.url: c for c in scored if c.url}
    rows: List[dict] = []
    seen: Set[str] = set()
    for card in pool_cards:
        url = card.url or ""
        if not url or url in seen:
            continue
        seen.add(url)
        if url in selected_urls:
            src = scored_by_url.get(url, card)
            rows.append(
                {
                    "url": url,
                    "title": (src.title or card.title or "")[:120],
                    "list_likes": src.list_likes
                    if src.list_likes is not None
                    else card.list_likes,
                    "keyword": src.keyword or card.keyword or "",
                    "score": float(src.prerank_score),
                    "reason": src.prerank_reason or "",
                    "selected": True,
                    "skip_reason": "",
                }
            )
            continue
        if url in scored_by_url:
            src = scored_by_url[url]
            rows.append(
                {
                    "url": url,
                    "title": (src.title or "")[:120],
                    "list_likes": src.list_likes,
                    "keyword": src.keyword or "",
                    "score": float(src.prerank_score),
                    "reason": src.prerank_reason or "",
                    "selected": False,
                    "skip_reason": "",
                }
            )
            continue
        skip = "视频剔除" if card.is_video else ("无URL" if not card.url else "未打分")
        rows.append(
            {
                "url": url,
                "title": (card.title or "")[:120],
                "list_likes": card.list_likes,
                "keyword": card.keyword or "",
                "score": None,
                "reason": "",
                "selected": False,
                "skip_reason": skip,
            }
        )
    # 入选在前，其余按分降序，便于读报告
    def _sort_key(r: dict):
        sel = 0 if r.get("selected") else 1
        sc = r.get("score")
        sc_v = -float(sc) if isinstance(sc, (int, float)) else 0.0
        return (sel, sc_v, r.get("url") or "")

    rows.sort(key=_sort_key)
    return rows


def prerank_candidates(
    cards: List[CandidateCard],
    top_k: int,
    topic_words: Optional[List[str]] = None,
    retrieval_policy: Optional[object] = None,
    *,
    executed_queries: Optional[List[str]] = None,
    return_meta: bool = False,
):
    """
    可解释规则分（非爆款宣称）+ 两阶段名额分配：
    - 视频卡降权/剔除
    - 一年外日期降权
    - 列表点赞（仅当 list_likes 非空）做样本内相对分
    - 作者多样性：同作者重复降权
    - 话题词：仅当列表 title 存在时匹配加分
    - 有候选的查询至少 1 篇；剩余按全局排名；单查询 ≤50%（多查询时）
    """
    scored = _score_cards(cards, topic_words=topic_words, retrieval_policy=retrieval_policy)
    if not scored:
        if return_meta:
            return [], {
                "phase1": 0,
                "phase2": 0,
                "keyword_coverage": {},
                "prerank_decisions": serialize_prerank_decisions(cards, [], []),
            }
        return []

    # 若没有任何 keywords 信息（全空），退回旧的全局选取，保持兼容
    has_kw = any(_card_keywords(c) for c in scored)
    if not has_kw:
        selected = _select_global_with_author_cap(scored, top_k)
        if return_meta:
            return selected, {
                "phase1": 0,
                "phase2": 0,
                "keyword_coverage": {},
                "prerank_decisions": serialize_prerank_decisions(cards, scored, selected),
            }
        return selected

    selected, stats = _allocate_two_stage(scored, top_k)
    coverage = build_keyword_coverage(
        scored,
        selected,
        executed_queries=executed_queries,
        deep_owner=stats.get("deep_owner") if isinstance(stats.get("deep_owner"), dict) else None,
    )
    if return_meta:
        return selected, {
            "phase1": stats.get("phase1", 0),
            "phase2": stats.get("phase2", 0),
            "keyword_coverage": coverage,
            "deep_owner": stats.get("deep_owner") or {},
            "prerank_decisions": serialize_prerank_decisions(cards, scored, selected),
        }
    return selected
