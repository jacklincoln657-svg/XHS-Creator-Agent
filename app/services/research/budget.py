"""ResearchBudget：有限检索预算（借鉴 Reddit 档位，非自适应）。"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Dict, Literal

BudgetTier = Literal["fast", "standard", "deep"]

# 检索方向数：产品上限，不是档位。拆词、截断、搜索停止都读这个值。
# 档位只管每词召回、深读篇数、评论拉取篇数；不得再映射成 2/4/6。
MAX_SEARCH_QUERIES = 4


@dataclass
class ResearchBudget:
    tier: BudgetTier
    max_search_queries: int
    max_recall_per_query: int
    max_deep_reads: int
    max_comment_reads: int  # 对多少篇笔记拉取评论正文（opencli）；playwright 仍为 0
    max_supplement_rounds: int
    detail_concurrency: int

    # 运行时计数
    search_queries_used: int = 0
    recalled: int = 0
    deep_reads_used: int = 0
    comment_reads_used: int = 0
    supplement_rounds_used: int = 0

    def can_search(self) -> bool:
        return self.search_queries_used < self.max_search_queries

    def can_deep_read(self) -> bool:
        return self.deep_reads_used < self.max_deep_reads

    def remaining_deep(self) -> int:
        return max(0, self.max_deep_reads - self.deep_reads_used)

    def snapshot(self) -> Dict:
        d = asdict(self)
        return d


def budget_from_tier(tier: BudgetTier = "standard") -> ResearchBudget:
    presets = {
        "fast": ResearchBudget(
            tier="fast",
            max_search_queries=MAX_SEARCH_QUERIES,
            max_recall_per_query=12,
            max_deep_reads=5,
            max_comment_reads=2,
            max_supplement_rounds=0,
            detail_concurrency=2,
        ),
        "standard": ResearchBudget(
            tier="standard",
            max_search_queries=MAX_SEARCH_QUERIES,
            max_recall_per_query=24,
            # 阶段五 A5：深读预算 20 → 40。
            # 深读上限只由本预算决定，与「最终入选多少篇」解耦
            # （最终入选上限仍是 min(20, target_count)，见 hybrid_material_selector）。
            max_deep_reads=40,
            # 阶段六 A6-11：6 → 20。
            #
            # 依据（用户指出）：入选素材是**给 Writer 参考的**，
            # 它们的价值有很大一部分在评论区；而 `max_comment_reads=6`
            # 是「入选只有 7 篇」时代的遗留值，与后来提高的入选上限（20 篇）
            # 以及新增的下游打捞候选不一致 ——
            # 结果是 6/20 = 只有 30% 的入选素材能拿到评论，
            # 其余 70% 的素材在 Writer 眼里是「没有评论区信息」。
            #
            # 20 = 入选硬上限（MAX_SELECTION_CAP），保证**每一篇**入选素材
            # 都能采到评论；每篇的评论条数另由 `limit_per_note` 限制
            # （opencli --limit，默认 50 条），成本可控。
            #
            # 成本实测（标准档）：单篇评论 8~24s（含 opencli 进程启动），
            # 6 篇 ≈ 124s。若 20 篇全采 ≈ 400s —— 这是评论阶段的独立墙钟，
            # 不与正文/召回共用预算，但**会显著拉长总耗时**。
            # 若需更短，可把 budget_tier 降到 fast（2 篇）或
            # 直接调小本值（见 budget.snapshot().max_comment_reads）。
            max_comment_reads=20,
            max_supplement_rounds=0,
            detail_concurrency=2,
        ),
        "deep": ResearchBudget(
            tier="deep",
            max_search_queries=MAX_SEARCH_QUERIES,
            max_recall_per_query=36,
            # 阶段五 A5：24 → 48。
            # 理由：standard 提到 40 后，档位单调性 `fast < standard < deep`
            # 被打破（5 < 40 但 40 > 24）。把 deep 提到 48 恢复单调，
            # 且 48 篇在三入口都可承载：
            #   playwright(并发2) ≈ 50s / hybrid(串行2.33s) ≈ 112s < 300s 墙钟
            #   opencli(串行12.79s) ≈ 614s ≈ 600s 墙钟（差额会被 candidate_funnel
            #   显式记为 wall_budget_hit，不会静默丢弃）
            max_deep_reads=48,
            # 阶段六 A6-11：12 → 20（与 standard 对齐）。
            # deep 档入选上限同为 20（MAX_SELECTION_CAP），
            # 保证 deep 档也能让每篇入选素材都拿到评论。
            # 档位单调性保持：fast(2) < standard(20) = deep(20)。
            max_comment_reads=20,
            max_supplement_rounds=1,
            detail_concurrency=2,
        ),
    }
    return presets.get(tier, presets["standard"])
