"""检索阶段内部模型（不依赖 Playwright）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class CandidateCard:
    """Recall 阶段：仅允许列表页字段（含平台原始位置）。"""

    url: str
    keyword: str
    author: Optional[str] = None
    card_date: Optional[str] = None
    title: Optional[str] = None  # 列表若有则填
    list_likes: Optional[int] = None  # 列表若有则填；无则 None
    is_video: bool = False
    prerank_score: float = 0.0
    prerank_reason: str = ""
    # 全部来源查询（URL 去重后合并）；keyword 仍保留首个来源以兼容旧缓存
    keywords: List[str] = field(default_factory=list)
    # 首个来源查询内的 DOM/返回列表位置（1-based）；非全局评分
    list_ord: Optional[int] = None
    # 多查询命中时保留各自位置：[{query, list_ord}, ...]
    source_positions: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        kws = list(self.keywords) if self.keywords else ([self.keyword] if self.keyword else [])
        return {
            "url": self.url,
            "keyword": self.keyword,
            "keywords": kws,
            "author": self.author,
            "card_date": self.card_date,
            "title": self.title,
            "list_likes": self.list_likes,
            "is_video": self.is_video,
            "prerank_score": self.prerank_score,
            "prerank_reason": self.prerank_reason,
            "list_ord": self.list_ord,
            "source_positions": list(self.source_positions or []),
        }


@dataclass
class ResearchStatus:
    """研究完成状态：禁止无样本时伪装成完整结论。"""

    code: str  # ok | insufficient_candidates | incomplete_data | login_required | error
    message: str
    recalled: int = 0
    preranked: int = 0
    deep_fetched: int = 0
    deep_accepted: int = 0
    evidence_level: str = "none"  # none | preliminary | sufficient

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "recalled": self.recalled,
            "preranked": self.preranked,
            "deep_fetched": self.deep_fetched,
            "deep_accepted": self.deep_accepted,
            "evidence_level": self.evidence_level,
        }


@dataclass
class CheckpointState:
    run_id: str
    stage: str
    used_keywords: List[str] = field(default_factory=list)
    candidate_urls: List[str] = field(default_factory=list)
    accepted_urls: List[str] = field(default_factory=list)
    budget: Dict[str, Any] = field(default_factory=dict)
