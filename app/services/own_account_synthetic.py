"""外部测试语料的创作者后台 SYNTHETIC 夹具。

- 字段结构对齐真实 creator-notes / detail 曾出现的名称。
- 数值由 noteId + 公开互动派生，固定可复现；不复用任何真实账号数值。
- 不得声称代表目标账号真实后台表现。
"""

from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional

from app.services.own_account_opencli import metric_from_raw


def _stable_int(note_id: str, salt: str = "") -> int:
    h = hashlib.md5(f"{note_id}:{salt}".encode("utf-8")).hexdigest()
    return int(h[:8], 16)


def build_synthetic_creator_row(
    *,
    note_id: str,
    title: Optional[str],
    public_likes: Optional[int],
    public_comments_hint: Optional[int] = None,
) -> Dict[str, Any]:
    """生成与公开作品 noteId 对齐的模拟后台列表行。"""
    likes = int(public_likes or 0)
    seed = _stable_int(note_id, "views")
    # 观看量：公开赞的放大倍数（80–160），保证可复现且量级随公开热度变化
    mult = 80 + (seed % 81)
    views = max(likes * mult, likes + 20, 30)
    collects = max(0, likes // (3 + (seed % 4)))
    comments = int(public_comments_hint) if public_comments_hint is not None else max(
        0, likes // (5 + (seed % 5))
    )
    shares = max(0, likes // (10 + (seed % 6)))
    # 伪日期：仅占位，不冒充真实发布时间
    day = 1 + (seed % 28)
    return {
        "id": note_id,
        "note_id": note_id,
        "title": title or "",
        "date": f"SYNTHETIC-2026-09-{day:02d}",
        "views": views,
        "likes": likes,
        "collects": collects,
        "comments": comments,
        "shares": shares,
        "url": f"synthetic://creator/note-detail?noteId={note_id}",
        "_synthetic": True,
    }


def synthetic_list_metrics(row: Dict[str, Any], *, read_at: str) -> List[Dict[str, Any]]:
    out = []
    for name in ("views", "likes", "collects", "comments", "shares"):
        m = metric_from_raw(
            name,
            row.get(name),
            source="SYNTHETIC",
            read_at=read_at,
        )
        m["notes"] = "synthetic_creator_backend; not real creator-center data"
        out.append(m)
    return out


def synthetic_advanced_metrics(note_id: str, *, read_at: str) -> List[Dict[str, Any]]:
    """高级指标：按 noteId 稳定地部分 missing/unavailable（对齐真实后台常缺字段）。"""
    seed = _stable_int(note_id, "adv")
    pattern = seed % 4
    # 0: 全 missing；1: 曝光有、其余 -；2: 曝光+时长；3: 全 unavailable 文案
    specs = [
        ("impressions", "曝光数"),
        ("cover_ctr", "封面点击率"),
        ("avg_watch_duration", "平均观看时长"),
        ("follower_delta", "涨粉数"),
    ]
    out: List[Dict[str, Any]] = []
    for i, (eng, _) in enumerate(specs):
        if pattern == 0:
            raw = None
        elif pattern == 3:
            raw = "-"
        elif pattern == 1 and i == 0:
            raw = 1000 + (seed % 5000)
        elif pattern == 2 and i in (0, 2):
            raw = (1000 + (seed % 5000)) if i == 0 else f"{10 + (seed % 40)}s"
        else:
            raw = "-"
        m = metric_from_raw(eng, raw, source="SYNTHETIC", read_at=read_at)
        m["notes"] = "synthetic_advanced; not real"
        out.append(m)
    return out
