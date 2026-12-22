"""候选池：去重 / 简单缓存 / 作者多样性（借鉴 OpenBiliClaw 思想，轻量实现）。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

from app.services.research.models import CandidateCard

CACHE_DIR = Path("data/raw/research_cache")


class CandidatePool:
    def __init__(self, cache_ttl_sec: int = 3600 * 6):
        self._by_url: Dict[str, CandidateCard] = {}
        self._order: List[str] = []
        self.cache_ttl_sec = cache_ttl_sec
        # 阶段六 A6-2：稳定文章身份（note_id）索引，用于跨词重复拦截。
        # 完整 URL 之外增加 note_id 口径，防小红书 xsec_token 变化导致同一篇被当作两篇。
        self._by_note_id: Dict[str, str] = {}
        CACHE_DIR.mkdir(parents=True, exist_ok=True)

    def __len__(self) -> int:
        return len(self._by_url)

    def urls(self) -> Set[str]:
        return set(self._by_url.keys())

    def note_id_index(self) -> Dict[str, str]:
        """note_id -> 已收录 URL 的只读快照（A6-2 去重观测用）。"""
        return dict(self._by_note_id)

    def is_duplicate(self, url: str, note_id: str = "") -> bool:
        """是否已收录（完整 URL 或 note_id 任一命中即算重复）。

        阶段六 A6-2：**必须在 ``add()`` 之前调用** —— ``add()`` 遇重复会走
        merge 分支**合并 keywords 归属**，导致一张卡同时挂到多个检索词下，
        破坏「首次归属、不重叠」语义与 round-robin 队列归属。
        """
        u = (url or "").strip()
        if u and u in self._by_url:
            return True
        nid = (note_id or "").strip()
        if nid and nid in self._by_note_id:
            return True
        return False

    def add(self, card: CandidateCard) -> bool:
        """加入池；URL 去重。返回是否为新卡片。

        同一 URL 被多查询召回时：合并来源到 keywords，不新增卡片、不占名额。
        """
        if not card.url:
            return False
        kw = str(card.keyword or "").strip()
        if card.url in self._by_url:
            exist = self._by_url[card.url]
            if not exist.keywords:
                exist.keywords = [exist.keyword] if exist.keyword else []
            if kw and kw not in exist.keywords:
                exist.keywords.append(kw)
            # 合并多查询原始位置（不去重丢来源）
            if not exist.source_positions:
                exist.source_positions = []
            incoming = list(card.source_positions or [])
            if not incoming and card.list_ord is not None and kw:
                incoming = [{"query": kw, "list_ord": int(card.list_ord)}]
            seen_q = {
                str(p.get("query") or "")
                for p in exist.source_positions
                if isinstance(p, dict)
            }
            for p in incoming:
                if not isinstance(p, dict):
                    continue
                q = str(p.get("query") or "").strip()
                if q and q not in seen_q:
                    exist.source_positions.append(
                        {"query": q, "list_ord": p.get("list_ord")}
                    )
                    seen_q.add(q)
            return False
        cached = self._load_cache(card.url)
        if cached:
            # 缓存命中：保留更新的 keyword 痕迹，字段以缓存为准补全空值
            for key in ("author", "card_date", "title", "list_likes"):
                if getattr(card, key) is None and cached.get(key) is not None:
                    setattr(card, key, cached[key])
            cached_kws = cached.get("keywords")
            if isinstance(cached_kws, list):
                for ck in cached_kws:
                    cks = str(ck or "").strip()
                    if cks and cks not in (card.keywords or []):
                        if not card.keywords:
                            card.keywords = [card.keyword] if card.keyword else []
                        if cks not in card.keywords:
                            card.keywords.append(cks)
        if not card.keywords:
            card.keywords = [kw] if kw else []
        elif kw and kw not in card.keywords:
            card.keywords = [kw] + [x for x in card.keywords if x != kw]
        if not card.source_positions and card.list_ord is not None and kw:
            card.source_positions = [{"query": kw, "list_ord": int(card.list_ord)}]
        self._by_url[card.url] = card
        self._order.append(card.url)
        # 阶段六 A6-2：登记稳定文章身份（note_id），供后续词的重复拦截使用。
        nid = self._resolve_note_id(card.url)
        if nid:
            self._by_note_id.setdefault(nid, card.url)
        self._save_cache(card)
        return True

    @staticmethod
    def _resolve_note_id(url: str) -> str:
        """从 URL 提取稳定 note_id（失败返回空串）。"""
        try:
            from app.services.note_bundle_store import extract_note_id

            return extract_note_id(url, fallback="") or ""
        except Exception:
            return ""

    def extend(self, cards: Iterable[CandidateCard], limit: Optional[int] = None) -> int:
        added = 0
        for card in cards:
            if limit is not None and added >= limit:
                break
            if self.add(card):
                added += 1
        return added

    def all_cards(self) -> List[CandidateCard]:
        return [self._by_url[u] for u in self._order if u in self._by_url]

    def _cache_path(self, url: str) -> Path:
        safe = str(abs(hash(url)))
        return CACHE_DIR / f"{safe}.json"

    def _load_cache(self, url: str) -> Optional[dict]:
        path = self._cache_path(url)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - data.get("_ts", 0) > self.cache_ttl_sec:
                return None
            return data
        except Exception:
            return None

    def _save_cache(self, card: CandidateCard) -> None:
        try:
            payload = card.to_dict()
            payload["_ts"] = time.time()
            self._cache_path(card.url).write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass
