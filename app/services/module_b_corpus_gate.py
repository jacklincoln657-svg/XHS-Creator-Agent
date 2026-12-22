"""语料门禁：跨作品综合前的硬门槛（程序强制，非仅 prompt）。

阶段 2 底座改造要点
--------------------
原实现用「读书/历史」硬编码词表判断主题可比性（`_THEME_TOKENS`），
换领域即失效。本实现改为**领域无关**判据。

关键设计立场（经产品审查修正）
--------------------------------
1. **作品主题相似度不是准入条件。**
   一个账号同时做剧情分析 / 角色讨论 / 作品推荐 / 战力讨论是正常且常见的。
   主题不同不等于「不能做跨作品综合」——恰恰相反，这正是需要 Agent 识别
   的差异。因此相似度只用于两件事：
     a) 识别近似重复作品（同题改写重发），避免把重复当作多作品共性；
     b) 辅助主题聚类，供后续按方向分别归纳。
   准入只看**样本量**（可读正文数、有评论作品数、去重后独立作品数）。

2. **去重是有效的样本量校正。**
   同一批内容换标题重发不构成独立证据，必须在计数时折叠掉。

3. **评论总数 ≠ 跨作品覆盖。**
   该约束由跨作品层保证：需求须跨 ≥2 篇作品且有已核验证据，
   才可称为账号级规律。本层只负责样本量与去重。

`theme_comparable` 字段名与语义保留（供前端/报告复用），计算方式已换：
现在表示「是否存在至少 2 个去重后独立的内容方向」，**不含相似度阈值**。
"""

from __future__ import annotations

import logging
import re
from typing import Dict, List, Sequence, Set, Tuple

from app.models.own_account import AccountPerformanceDataset, CorpusGateResult

# 跨作品综合的最小样本要求（与阶段 1 一致）
MIN_BODY_WORKS = 3
MIN_COMMENT_WORKS = 3

# 正文近似重复判定：Jaccard 相似度阈值（仅用于去重，不用于准入）
NEAR_DUPLICATE_JACCARD = 0.82

# 主题聚类阈值（仅用于给后续按方向归纳分组，不用于准入）
TOPIC_CLUSTER_JACCARD = 0.30

# 低于该平均相似度视为「多方向账号」（报告特征，非阻塞项）
MULTI_DIRECTION_SIM = 0.12

# 参与主题相似度计算所需的最小正文长度
_MIN_BODY_LEN = 8

_STOP_CHARS = set("的了是在和与也都就都很更最我你他她它这那有没不吗吧啊呀哦嗯")


def _tokenize(text: str) -> List[str]:
    """轻量中文分词：优先 jieba，失败则退回字符二元组。"""
    s = (text or "").strip()
    if not s:
        return []
    try:
        import jieba  # 延迟导入，避免无依赖环境直接失败

        # jieba 首次加载会往 stderr 打印词典构建日志，干扰调用方输出
        jieba.setLogLevel(logging.ERROR)
        words = [
            w.strip()
            for w in jieba.cut(s)
            if w.strip() and len(w.strip()) > 1 and w.strip() not in _STOP_CHARS
        ]
        if words:
            return words
    except Exception:
        pass
    cleaned = re.sub(r"[^\w一-鿿]+", "", s)
    cleaned = "".join(ch for ch in cleaned if ch not in _STOP_CHARS)
    if len(cleaned) < 2:
        return []
    return [cleaned[i : i + 2] for i in range(len(cleaned) - 1)]


def _token_set(text: str) -> Set[str]:
    return set(_tokenize(text))


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / float(len(a) + len(b) - inter)


def _text_blob(title: str | None, content: str | None) -> str:
    return f"{title or ''}\n{content or ''}"


def _works_ready(ds: AccountPerformanceDataset) -> Tuple[List, List]:
    body_works = []
    comment_works = []
    for w in ds.works or []:
        content = (w.content or "").strip()
        if w.body_status == "success" and len(content) >= _MIN_BODY_LEN:
            body_works.append(w)
        attributed = [
            c
            for c in (w.comments or [])
            if c.attribution_ok and (c.text or "").strip()
        ]
        if w.comments_status == "success" and len(attributed) > 0:
            comment_works.append(w)
    return body_works, comment_works


def _distinct_topic_works(body_works: Sequence) -> Tuple[int, float]:
    """返回 (去重后独立作品数, 两两平均相似度)。

    近重复（正文近似）作品只计一次：同一批内容换标题重发不算多作品共性。
    相似度本身不参与准入判定。
    """
    tokens = [_token_set(_text_blob(w.title, w.content)) for w in body_works]
    n = len(body_works)
    if n == 0:
        return 0, 0.0
    if n == 1:
        return 1, 1.0

    sims: List[float] = []
    for i in range(n):
        for j in range(i + 1, n):
            sims.append(_jaccard(tokens[i], tokens[j]))
    mean_sim = sum(sims) / float(len(sims)) if sims else 0.0

    # 去重：贪心保留，与已保留作品近重复者丢弃
    kept: List[int] = []
    for i in range(n):
        dup = False
        for k in kept:
            if _jaccard(tokens[i], tokens[k]) >= NEAR_DUPLICATE_JACCARD:
                dup = True
                break
        if not dup:
            kept.append(i)
    return len(kept), mean_sim


def cluster_by_topic(body_works: Sequence) -> List[List[str]]:
    """按正文相似度做贪心聚类，供后续「按方向分别归纳」使用。

    仅作辅助分组，不作为准入条件。返回 note_id 分组列表。
    """
    if not body_works:
        return []
    tokens = [_token_set(_text_blob(w.title, w.content)) for w in body_works]
    groups: List[List[int]] = []
    for i in range(len(body_works)):
        placed = False
        for g in groups:
            if any(_jaccard(tokens[i], tokens[k]) >= TOPIC_CLUSTER_JACCARD for k in g):
                g.append(i)
                placed = True
                break
        if not placed:
            groups.append([i])
    return [[body_works[i].note_id for i in g] for g in groups]


def evaluate_corpus_gate(ds: AccountPerformanceDataset) -> CorpusGateResult:
    body_works, comment_works = _works_ready(ds)
    body_ok = len(body_works)
    comments_ok = len(comment_works)

    distinct_works, mean_sim = _distinct_topic_works(body_works)
    groups = cluster_by_topic(body_works)
    reasons: List[str] = []

    # --- 主题描述（信息性，不是门槛）---
    if body_ok >= 2:
        if mean_sim >= NEAR_DUPLICATE_JACCARD:
            diversity_note = (
                f"正文高度相似（两两平均相似度 {mean_sim:.2f}）："
                "作品可能是同题改写重发，跨作品共性结论应降级。"
            )
        elif mean_sim < MULTI_DIRECTION_SIM:
            diversity_note = (
                f"正文主题分散（两两平均相似度 {mean_sim:.2f}，聚为 {len(groups)} 组）："
                "该账号覆盖多个内容方向，应按方向分别归纳，不得压成单一账号标签。"
            )
        else:
            diversity_note = (
                f"正文主题可比（两两平均相似度 {mean_sim:.2f}，"
                f"去重后 {distinct_works} 个独立方向，聚为 {len(groups)} 组）。"
            )
    else:
        diversity_note = "无足够正文做主题可比判断"

    # 主题可比 = 至少 2 个去重后独立的内容方向（领域无关；不含相似度阈值）
    theme_comparable = distinct_works >= 2

    if body_ok < MIN_BODY_WORKS:
        reasons.append(f"正文可读仅 {body_ok} 篇（需要≥{MIN_BODY_WORKS}）")
    if comments_ok < MIN_COMMENT_WORKS:
        reasons.append(
            f"可归属评论作品仅 {comments_ok} 篇（需要≥{MIN_COMMENT_WORKS}）"
        )
    if body_ok >= MIN_BODY_WORKS and distinct_works < 2:
        reasons.append("独立内容方向不足 2 个：正文近似重复，无法形成跨作品比较")

    # --- capability 三态：核心语义能力的可用程度（只看样本量）---
    if body_ok == 0 or comments_ok == 0:
        capability = "blocked"
        capability_reason = (
            "缺少可读正文或可归属评论，无法进行跨作品语义综合。"
        )
    elif (
        body_ok >= MIN_BODY_WORKS
        and comments_ok >= MIN_COMMENT_WORKS
        and distinct_works >= 2
    ):
        capability = "ready"
        capability_reason = (
            f"可读正文 {body_ok} 篇、有评论作品 {comments_ok} 篇、"
            f"去重后独立方向 {distinct_works} 个，具备跨作品综合的最小样本。"
        )
    else:
        capability = "thin_data"
        capability_reason = (
            f"可读正文 {body_ok} 篇、有评论作品 {comments_ok} 篇、"
            f"去重后独立方向 {distinct_works} 个，"
            f"样本偏薄（跨作品综合建议≥{MIN_BODY_WORKS}/{MIN_COMMENT_WORKS}）；"
            "可做受限归纳，结论须标注样本限制。"
        )

    passed = capability == "ready"

    return CorpusGateResult(
        passed_for_cross_work=passed,
        body_readable=body_ok,
        comments_attributed=comments_ok,
        theme_comparable=theme_comparable,
        theme_notes=diversity_note,
        reasons=reasons,
        allow_single_note_only=body_ok >= 1,
        capability=capability,  # type: ignore[arg-type]
        capability_reason=capability_reason,
        topic_similarity=round(mean_sim, 4),
        distinct_topic_works=distinct_works,
        comparable_sample_size=body_ok,
        topic_groups=groups,
        multi_direction=bool(
            body_ok >= 2 and mean_sim < MULTI_DIRECTION_SIM and distinct_works >= 2
        ),
    )


def is_synthetic_metric(m) -> bool:
    """SYNTHETIC source / metric_class=synthetic 均视为模拟指标。"""
    if m is None:
        return False
    if isinstance(m, dict):
        src = str(m.get("source") or "")
        mc = str(m.get("metric_class") or "")
    else:
        src = str(getattr(m, "source", None) or "")
        mc = str(getattr(m, "metric_class", None) or "")
    if mc == "synthetic":
        return True
    if "SYNTHETIC" in src.upper():
        return True
    return False


def strip_synthetic_from_evidence_metrics(metrics) -> list:
    """结构隔离：真实证据链不得携带 SYNTHETIC 指标。"""
    return [m for m in (metrics or []) if not is_synthetic_metric(m)]
