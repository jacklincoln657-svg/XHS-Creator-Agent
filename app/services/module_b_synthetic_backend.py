"""模拟创作者后台指标（**仅用于演示与回归测试**）。

为什么需要它
------------
Stage 3 的「表现向实验建议」需要一条可复算的基线。但仓库里：
- 演示账号的后台指标全是 `synthetic`，且统计窗口统一为 `lifetime`；
- 自有账号数据是夹具（正文 `body-9e70`、每篇 1 条评论），不可作真实样本。

所以需要一个**口径明确、窗口统一、可复现**的模拟后台指标生成器，
让表现向分析链路（含比率型指标）能被真实地跑通并被测试覆盖。

严格边界
--------
1. 全部输出 `metric_class="synthetic"`、`source="SYNTHETIC:..."`。
2. 统一统计窗口（`7天`），**不得**沿用 `lifetime`：
   不同作品观察时长不一致时，累计快照不可直接比较。
3. 模拟指标**只能**作为观察指标的基线，
   **不得**进入 `supporting_evidence` / `counter_evidence`。
4. 页面与报告必须显示「模拟基线，不代表真实经营效果」。

生成逻辑（业务逻辑驱动，非单一公式、非纯随机）
------------------------------------------------
1. **锚定真实公开互动**：以每篇作品真实的点赞/评论/收藏数为锚，
   保证模拟值与真实公开数据量级一致。
2. **内容类型先验**：不同内容类型的曝光与互动结构不同
   （书单类收藏率更高、评介类评论率更高、记录类关注转化更高）。
3. **表现分档**：分「爆发 / 中位 / 低表现」三档，档位由
   真实互动量 + 内容类型先验 + 稳定 hash 抖动共同决定，
   **不是**对所有作品套同一个公式。
4. **稳定可复现**：抖动来自 `sha256(note_id + salt)`，
   同一 note_id 反复生成结果一致。
"""

from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.models.own_account import OwnWorkRecord, SourcedMetric

# 模拟统计窗口（统一口径；显式声明，不推测）
SIMULATION_STAT_WINDOW = "7天"

# 表现分档
PERFORMANCE_TIERS = ("low", "mid", "breakout")

# 内容类型先验：曝光放大系数、互动结构偏置
#
# ── 领域边界（重要）────────────────────────────────────────────
# 这些系数**只**用于「模拟后台指标生成」，用于构造可复现的演示数据。
# 它们是**针对历史阅读类 Demo 的模拟业务先验**，
# **不是**任何创作者账号的通用表现规律，
# **不得**被引用为「书单类收藏率高」「评介类评论率高」这类跨账号结论。
# 未识别内容类型一律用 `other` 的中性先验（各 bias = 1.0），不引入领域偏差。
# 本表**不参与**真实指标分析、指标可比性判定或 Stage 1/1.5/2 任何逻辑。
# ───────────────────────────────────────────────────────────────
_CONTENT_TYPE_PRIORS: Dict[str, Dict[str, float]] = {
    "list": {  # 书单/清单：收藏率最高，评论率中等
        "impression_factor": 1.25,
        "collect_bias": 1.60,
        "comment_bias": 0.90,
        "share_bias": 1.05,
        "follow_bias": 0.85,
        "ctr_bias": 1.10,
    },
    "review": {  # 单本评介：评论率最高
        "impression_factor": 0.95,
        "collect_bias": 1.05,
        "comment_bias": 1.55,
        "share_bias": 0.90,
        "follow_bias": 0.95,
        "ctr_bias": 0.95,
    },
    "explanation": {  # 讲解/科普：阅读率与分享较高
        "impression_factor": 1.10,
        "collect_bias": 1.15,
        "comment_bias": 1.05,
        "share_bias": 1.30,
        "follow_bias": 1.05,
        "ctr_bias": 1.05,
    },
    "story": {  # 叙事/个人记录：关注转化最高，收藏最低
        "impression_factor": 1.05,
        "collect_bias": 0.70,
        "comment_bias": 1.10,
        "share_bias": 1.10,
        "follow_bias": 1.45,
        "ctr_bias": 1.00,
    },
    "experience": {
        "impression_factor": 0.90,
        "collect_bias": 0.95,
        "comment_bias": 1.15,
        "share_bias": 1.00,
        "follow_bias": 1.15,
        "ctr_bias": 0.90,
    },
    "discussion": {
        "impression_factor": 0.85,
        "collect_bias": 0.65,
        "comment_bias": 1.70,
        "share_bias": 0.85,
        "follow_bias": 0.80,
        "ctr_bias": 0.85,
    },
    "recommendation": {
        "impression_factor": 1.15,
        "collect_bias": 1.45,
        "comment_bias": 0.95,
        "share_bias": 1.00,
        "follow_bias": 0.90,
        "ctr_bias": 1.08,
    },
    "opinion": {
        "impression_factor": 1.00,
        "collect_bias": 0.90,
        "comment_bias": 1.25,
        "share_bias": 1.05,
        "follow_bias": 1.00,
        "ctr_bias": 1.00,
    },
    "other": {
        "impression_factor": 1.00,
        "collect_bias": 1.00,
        "comment_bias": 1.00,
        "share_bias": 1.00,
        "follow_bias": 1.00,
        "ctr_bias": 1.00,
    },
}

# 兜底先验
_DEFAULT_PRIOR = _CONTENT_TYPE_PRIORS["other"]

# 分档阈值（相对该批语料的互动中位数）
_TIER_BREAKOUT_RATIO = 1.45
_TIER_LOW_RATIO = 0.70

# 抖动幅度（相对系数）
_JITTER = 0.22


def _stable_unit(note_id: str, salt: str) -> float:
    """稳定的 [0,1) 伪随机数（同一 note_id + salt 结果恒定）。"""
    digest = hashlib.sha256(f"{note_id}:{salt}".encode("utf-8")).hexdigest()
    return int(digest[:12], 16) / float(16**12)


def _jitter(note_id: str, salt: str) -> float:
    """稳定抖动系数：1 ± _JITTER。"""
    return 1.0 + (_stable_unit(note_id, salt) * 2.0 - 1.0) * _JITTER


def _public_value(work: OwnWorkRecord, name: str) -> Optional[float]:
    from app.services.module_b_corpus_gate import is_synthetic_metric

    for m in (work.metrics or []):
        if is_synthetic_metric(m):
            continue
        if m.name != name:
            continue
        if m.presence != "present" or m.value is None:
            continue
        return float(m.value)
    return None


def _content_type_of(work: OwnWorkRecord, content_types: Optional[Dict[str, str]]) -> str:
    """取作品的内容类型：优先用 Stage 2 归纳结果，其次按标题/正文粗判。

    ── 领域边界（重要）────────────────────────────────────────
    本函数**只**用于「模拟后台指标生成」这一条链路
    （`build_synthetic_backend_metrics` / `build_batch_synthetic_backend`）。

    - 关键词兜底是**中文阅读领域**的启发式（书单/测评/讲解/记录）。
      它**不是**任何创作者账号的通用表现规律，
      也**不得**被当作「书单类收藏率高」这类跨账号结论使用。
    - 非中文语料、或未命中任何关键词的内容类型一律落入 `other`，
      使用中性先验（各 bias 均为 1.0），因此不会凭空产生领域偏差。
    - 本函数**不参与**真实指标分析、指标可比性判定或任何 Stage 1/1.5/2 逻辑。
    """
    if content_types and work.note_id in content_types:
        ct = (content_types.get(work.note_id) or "").strip().lower()
        if ct in _CONTENT_TYPE_PRIORS:
            return ct
    title = (work.title or "").strip()
    body = (work.content or "").strip()
    blob = f"{title}\n{body[:400]}"
    # ↓ 中文阅读领域启发式兜底（仅模拟生成链路使用）
    if any(k in blob for k in ("书单", "推荐", "清单", "必读", "几本书")):
        return "list"
    if any(k in blob for k in ("测评", "评价", "读后", "书评", "讲一下")):
        return "review"
    if any(k in blob for k in ("历史", "科普", "讲解", "为什么", "原理")):
        return "explanation"
    if any(k in blob for k in ("活动", "讲座", "日记", "记录", "日常")):
        return "story"
    # 未识别内容类型 → 中性先验（other），不引入领域偏差
    return "other"


def _prior_for(content_type: str) -> Dict[str, float]:
    return _CONTENT_TYPE_PRIORS.get(content_type, _DEFAULT_PRIOR)


def _assign_tier(
    note_id: str,
    engagement: float,
    median_engagement: float,
    content_type: str,
) -> str:
    """表现分档：由真实互动量 + 内容类型先验 + 稳定抖动共同决定。"""
    if median_engagement <= 0:
        return "mid"
    ratio = engagement / median_engagement
    adjusted = ratio * _jitter(note_id, "tier") * _prior_for(content_type)[
        "impression_factor"
    ]
    if adjusted >= _TIER_BREAKOUT_RATIO:
        return "breakout"
    if adjusted <= _TIER_LOW_RATIO:
        return "low"
    return "mid"


def build_synthetic_backend_metrics(
    work: OwnWorkRecord,
    *,
    read_at: str,
    batch_id: str,
    content_type: str = "other",
    tier: str = "mid",
    engagement_median: float = 0.0,
) -> List[SourcedMetric]:
    """为单篇作品生成模拟后台指标（全部 synthetic，统一 7 天窗口）。

    `tier` 由调用方按批次统一分档后传入，保证同一批次内口径一致。
    """
    prior = _prior_for(content_type)

    likes_real = _public_value(work, "likes") or 0.0
    comments_real = _public_value(work, "comments") or 0.0
    collects_real = _public_value(work, "collects") or 0.0

    # 锚：真实公开互动（缺失时用稳定小值，避免 0 分母）
    base_engagement = max(likes_real + comments_real * 3 + collects_real * 3, 1.0)

    # 分档系数（不同档位给不同的整体表现量级）
    tier_factor = {"low": 0.62, "mid": 1.0, "breakout": 1.85}.get(tier, 1.0)

    engagement = (
        base_engagement
        * tier_factor
        * _jitter(work.note_id, "engagement")
        * prior["impression_factor"]
    )

    # 阅读量：曝光的 18%~38%（内容类型影响深度阅读比例）
    read_ratio = 0.18 + _stable_unit(work.note_id, "read_ratio") * 0.20
    if content_type in ("review", "explanation"):
        read_ratio += 0.04
    reads = engagement * read_ratio

    # 曝光 = 阅读 / 点击率
    ctr = 0.13 + _stable_unit(work.note_id, "ctr") * 0.12
    ctr *= prior["ctr_bias"]
    ctr = max(0.06, min(0.42, ctr))
    impressions = reads / ctr

    # 互动结构：点赞 / 评论 / 收藏 / 分享
    likes = engagement * 0.30 * prior["collect_bias"] * 0.5 + engagement * 0.30
    likes = max(1.0, likes * _jitter(work.note_id, "likes"))
    comments = reads * 0.035 * prior["comment_bias"] * _jitter(work.note_id, "comments")
    comments = max(0.0, comments)
    collects = reads * 0.085 * prior["collect_bias"] * _jitter(work.note_id, "collects")
    collects = max(0.0, collects)
    shares = reads * 0.020 * prior["share_bias"] * _jitter(work.note_id, "shares")
    shares = max(0.0, shares)

    # 涨粉：按内容类型的关注转化偏置
    follower_delta = max(
        0.0,
        int(reads * 0.006 * prior["follow_bias"] * _jitter(work.note_id, "follow")),
    )

    # 平均观看时长（图文按阅读完成度折算）
    avg_watch = 8.0 + _stable_unit(work.note_id, "dur") * 26.0
    if content_type in ("review", "explanation"):
        avg_watch += 6.0
    if tier == "breakout":
        avg_watch += 4.0

    values = {
        "impressions": round(impressions, 2),
        "reads": round(reads, 2),
        "cover_ctr": round(ctr, 4),
        "likes": round(likes, 2),
        "comments": round(comments, 2),
        "collects": round(collects, 2),
        "shares": round(shares, 2),
        "follower_delta": round(follower_delta, 2),
        "avg_watch_duration": round(avg_watch, 2),
    }
    units = {
        "impressions": "count",
        "reads": "count",
        "cover_ctr": "ratio",
        "likes": "count",
        "comments": "count",
        "collects": "count",
        "shares": "count",
        "follower_delta": "count",
        "avg_watch_duration": "seconds",
    }

    out: List[SourcedMetric] = []
    for name, value in values.items():
        out.append(
            SourcedMetric(
                name=name,
                value=float(value),
                value_raw=str(value),
                source=f"SYNTHETIC:stage3_simulated_backend:{batch_id}",
                read_at=read_at,
                presence="present",
                stat_window=SIMULATION_STAT_WINDOW,
                notes=(
                    "模拟后台指标（Stage 3 演示/回归专用）："
                    "以真实公开互动为锚、按内容类型先验与表现分档生成，"
                    "统一 7 天统计窗口；非真实经营数据，不得作为真实绩效证据。"
                ),
                metric_class="synthetic",
                import_batch_id=batch_id,
                unit=units[name],  # type: ignore[arg-type]
            )
        )
    return out


def build_batch_synthetic_backend(
    works: Sequence[OwnWorkRecord],
    *,
    read_at: str,
    batch_id: str,
    content_types: Optional[Dict[str, str]] = None,
) -> List[Tuple[OwnWorkRecord, List[SourcedMetric]]]:
    """为一批作品生成模拟后台指标（批次内统一分档）。

    返回 [(作品, 指标列表), ...]。
    """
    engagements: List[float] = []
    for w in works:
        likes = _public_value(w, "likes") or 0.0
        comments = _public_value(w, "comments") or 0.0
        collects = _public_value(w, "collects") or 0.0
        engagements.append(max(likes + comments * 3 + collects * 3, 1.0))
    ordered = sorted(engagements)
    median = ordered[len(ordered) // 2] if ordered else 0.0

    out: List[Tuple[OwnWorkRecord, List[SourcedMetric]]] = []
    for w in works:
        likes = _public_value(w, "likes") or 0.0
        comments = _public_value(w, "comments") or 0.0
        collects = _public_value(w, "collects") or 0.0
        engagement = max(likes + comments * 3 + collects * 3, 1.0)
        ct = _content_type_of(w, content_types)
        tier = _assign_tier(w.note_id, engagement, median, ct)
        out.append(
            (
                w,
                build_synthetic_backend_metrics(
                    w,
                    read_at=read_at,
                    batch_id=batch_id,
                    content_type=ct,
                    tier=tier,
                    engagement_median=median,
                ),
            )
        )
    return out


def simulated_backend_rows(
    works: Sequence[OwnWorkRecord],
    *,
    read_at: str,
    batch_id: str,
    content_types: Optional[Dict[str, str]] = None,
) -> Dict[str, List[Tuple[OwnWorkRecord, Any]]]:
    """生成模拟后台指标并整理成 `build_performance_metrics` 需要的行结构。"""
    rows: Dict[str, List[Tuple[OwnWorkRecord, Any]]] = {}
    for work, metrics in build_batch_synthetic_backend(
        works,
        read_at=read_at,
        batch_id=batch_id,
        content_types=content_types,
    ):
        for m in metrics:
            rows.setdefault(m.name, []).append((work, m))
    return rows


__all__ = [
    "PERFORMANCE_TIERS",
    "SIMULATION_STAT_WINDOW",
    "build_batch_synthetic_backend",
    "build_synthetic_backend_metrics",
    "simulated_backend_rows",
]
