"""统一指标分析接口（内容向 + 表现向）。

为什么单独建这个模块（产品审查修正）
------------------------------------
Stage 2 的 `evaluate_metric_comparability()` 只回答一个问题：
**「这个 Dataset 的真实后台指标能不能做作品级比较？」**
它的答案里，synthetic 永远是 `blocked_by_synthetic`——这是**正确的**，
正式报告本来就不该拿模拟数据当真实经营证据。

但 Stage 3 需要「表现向实验建议」有可观察的基线。如果沿用正式判定，
模拟指标生成出来却**永远无法参与分析**，形成死循环。

因此本模块把两件事分开：

| 模式 | 用途 | synthetic 的待遇 | `metric_state` |
| --- | --- | --- | --- |
| `official`（默认） | 正式报告 / 真实经营结论 | 一律不参与表现向基线 | `comparable` / `insufficient` / `not_applicable` / `blocked_by_synthetic` |
| `simulation` | 演示与回归测试 | **允许**作为表现向基线，但全程标注模拟 | `synthetic_simulation`（独立状态，不冒充 `comparable`） |

关键不变量
----------
1. `evaluate_metric_comparability()` **行为完全不变**（本模块只调用、不修改）。
2. `synthetic_simulation` **≠** `comparable`：前者永远带模拟声明，
   且实验结论不得表述为真实经营效果。
3. 模拟指标**不得**进入 `supporting_evidence` / `counter_evidence`
   （由 `module_b_experiments.py` 在程序层拦截）。
4. 口径纪律：没有有效分母或统计周期不一致时，
   **不得**把互动数量描述为「率 / 转化率」——由 `MetricCaliber` 程序约束。
5. 真实公开互动（`kind=public_engagement`）与后台指标（`kind=backend`）
   分开标记，不混用统计口径。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from app.models.module_b_analysis import EvidenceRef, ModuleBAnalysisRun, ReaderNeed
from app.models.module_b_experiment import (
    CreationExperiment,
    MetricCaliber,
    MetricKind,
    MetricState,
    ObservationMetric,
)
from app.models.own_account import AccountPerformanceDataset, OwnWorkRecord

# 模拟模式声明（必须出现在实验与页面上）
SYNTHETIC_NOTICE = "模拟基线，不代表真实经营效果"

# 统计周期：本次分析语料的统一口径
CORPUS_WINDOW = "本次分析语料整体"

# 后台指标集合（模拟基线与真实后台共用同一套字段名）
BACKEND_METRIC_NAMES = (
    "impressions",
    "reads",
    "cover_ctr",
    "likes",
    "comments",
    "collects",
    "shares",
    "follower_delta",
    "avg_watch_duration",
)

# 可作为比率指标的分子/分母配对（真实或模拟后台都按这套口径）
BACKEND_RATIO_PAIRS: Tuple[Tuple[str, str, str, str], ...] = (
    ("collect_rate", "collects", "reads", "收藏率"),
    ("comment_rate", "comments", "reads", "评论率"),
    ("read_rate", "reads", "impressions", "阅读率"),
)

# 公开互动计数字段（真实公开数据，**不是**后台口径）
PUBLIC_COUNT_METRICS: Tuple[Tuple[str, str], ...] = (
    ("likes", "点赞数"),
    ("comments", "评论数"),
    ("collects", "收藏数"),
    ("shares", "分享数"),
)


# --- 小工具 ---

def _is_synthetic(metric: Any) -> bool:
    from app.services.module_b_corpus_gate import is_synthetic_metric

    return is_synthetic_metric(metric)


def _metric_value(metric: Any) -> Optional[float]:
    if metric is None:
        return None
    if metric.presence != "present":
        return None
    return metric.value


def _public_counts(works: Sequence[OwnWorkRecord]) -> Dict[str, float]:
    """统计真实公开互动计数（按 name 汇总，presence=present 且有值）。"""
    out: Dict[str, float] = {}
    for w in works:
        for m in (w.metrics or []):
            if _is_synthetic(m):
                continue
            if getattr(m, "metric_class", None) != "public_engagement":
                continue
            v = _metric_value(m)
            if v is None:
                continue
            out[m.name] = out.get(m.name, 0.0) + float(v)
    return out


def _backend_rows(
    works: Sequence[OwnWorkRecord],
    *,
    allow_synthetic: bool,
) -> Dict[str, List[Tuple[OwnWorkRecord, Any]]]:
    """按名称收集后台指标行。正式模式排除 synthetic。"""
    rows: Dict[str, List[Tuple[OwnWorkRecord, Any]]] = {}
    for w in works:
        for m in (w.metrics or []):
            if not allow_synthetic and _is_synthetic(m):
                continue
            if getattr(m, "metric_class", None) not in (
                "creator_backend",
                "synthetic",
            ):
                continue
            v = _metric_value(m)
            if v is None:
                continue
            rows.setdefault(m.name, []).append((w, m))
    return rows


def _stat_window_of(rows: Sequence[Tuple[OwnWorkRecord, Any]]) -> str:
    windows = {
        str(getattr(m, "stat_window", None) or "").strip()
        for _, m in rows
    }
    windows.discard("")
    if not windows:
        return ""
    if len(windows) == 1:
        return next(iter(windows))
    return "|".join(sorted(windows))


def scope_works(
    experiment: CreationExperiment,
    ds: AccountPerformanceDataset,
    run: Optional[ModuleBAnalysisRun] = None,
) -> List[OwnWorkRecord]:
    """取实验作用域内的作品。

    - 方向级：只取该方向的作品（方向归属由 Stage 2 的 `ContentDirection` 决定）。
    - 账号级：全部作品。
    """
    by_id = {w.note_id: w for w in (ds.works or [])}
    if experiment.scope_level == "direction":
        allowed: Set[str] = set(experiment.direction_ids or [])
        # direction_ids 存的是 direction_id；通过 run 的方向表换算 note_ids
        note_ids: Set[str] = set()
        if run is not None and run.account_synthesis is not None:
            for d in run.account_synthesis.content_directions:
                if d.direction_id in allowed:
                    note_ids.update(d.note_ids or [])
        if not note_ids and experiment.evidence_work_ids:
            note_ids = set(experiment.evidence_work_ids)
        if not note_ids:
            return []
        return [by_id[nid] for nid in sorted(note_ids) if nid in by_id]
    return list(ds.works or [])


# --- 指标状态判定 ---

def evaluate_metric_state(
    ds: AccountPerformanceDataset,
    *,
    mode: str = "official",
) -> Tuple[MetricState, str]:
    """判定指标分析状态。

    `official`：完全沿用 Stage 2 的资格判断（synthetic 永远不可 comparable）。
    `simulation`：允许模拟后台指标参与表现向基线，状态为 `synthetic_simulation`。
    """
    from app.services.module_b_metric_comparability import (
        evaluate_metric_comparability,
    )

    comp = evaluate_metric_comparability(ds)

    if mode == "simulation":
        if comp.state == "comparable":
            return "comparable", comp.reason
        if comp.state == "insufficient":
            return (
                "insufficient",
                comp.reason
                + "（模拟模式下仍沿用该资格判定，不因模拟数据放宽口径要求）",
            )
        if comp.state == "not_applicable":
            return (
                "synthetic_simulation",
                "模拟测试模式：该 Dataset 无后台指标，"
                "按真实公开互动构造统一窗口的模拟后台基线。" + SYNTHETIC_NOTICE,
            )
        return (
            "synthetic_simulation",
            "模拟测试模式：使用按统一窗口生成的模拟后台指标做表现向分析。"
            + SYNTHETIC_NOTICE,
        )

    # --- official ---
    if comp.state == "comparable":
        return "comparable", comp.reason
    if comp.state == "insufficient":
        return "insufficient", comp.reason
    if comp.state == "blocked_by_synthetic":
        return (
            "blocked_by_synthetic",
            comp.reason
            + "（正式模式不产出表现向结论；如需演示请显式使用 simulation 模式）",
        )
    # not_applicable：看是否有真实公开互动
    pub = _public_counts(ds.works or [])
    if pub:
        return (
            "public_baseline",
            "无后台导出指标，仅有真实公开互动计数："
            "可作数量参照，不构成后台口径、不计算率与排名。",
        )
    return "not_applicable", comp.reason


def is_simulation_mode(mode: str) -> bool:
    return str(mode or "").strip().lower() == "simulation"


# --- 内容向指标 ---

def build_content_metrics(
    experiment: CreationExperiment,
    ds: AccountPerformanceDataset,
    run: Optional[ModuleBAnalysisRun],
    *,
    needs: Sequence[ReaderNeed],
    scope_note_ids: Set[str],
) -> List[ObservationMetric]:
    """内容向观察指标：基于**真实评论信号**计算，口径完整可复算。

    指标一：同类信号复现率
      分子 = 作用域内出现该信号类别的已核验作品数
      分母 = 作用域内有可归属评论的作品数
    指标二：同类信号条数（计数口径，不构成率）
    """
    out: List[ObservationMetric] = []
    if run is None:
        return out

    # 作用域内有可归属评论的作品
    scope_with_comments: Set[str] = set()
    for w in (ds.works or []):
        if scope_note_ids and w.note_id not in scope_note_ids:
            continue
        has = any(
            c.attribution_ok and (c.text or "").strip() for c in (w.comments or [])
        )
        if has:
            scope_with_comments.add(w.note_id)

    # 各信号类别 → 作品集合 / 条数
    signal_works: Dict[str, Set[str]] = {}
    signal_count: Dict[str, int] = {}
    for s in run.single_note:
        if scope_note_ids and s.note_id not in scope_note_ids:
            continue
        for sig in (s.comment_signals or []):
            if not getattr(sig, "verified", False):
                continue
            t = sig.signal_type
            signal_works.setdefault(t, set()).add(s.note_id)
            signal_count[t] = signal_count.get(t, 0) + 1

    # 优先用来源需求的信号类别；无来源需求则用出现过的全部类别
    signal_types: List[str] = []
    for n in needs:
        if n.signal_type and n.signal_type not in signal_types:
            signal_types.append(n.signal_type)
    if not signal_types:
        signal_types = sorted(signal_works.keys())

    for t in signal_types:
        works_hit = signal_works.get(t, set())
        denom = len(scope_with_comments)
        numer = len(works_hit)
        usable = denom > 0
        caliber = MetricCaliber(
            numerator=f"作用域内出现「{t}」类已核验评论信号的作品数（当前 {numer} 篇）",
            denominator=f"作用域内有可归属评论的作品数（当前 {denom} 篇）",
            stat_window=CORPUS_WINDOW,
            data_source="真实公开评论（opencli_comments，已核验）",
            ratio=True,
            usable=usable,
            unusable_reason="" if usable else "作用域内无带评论作品，无有效分母",
        )
        out.append(
            ObservationMetric(
                metric_name=f"signal_recurrence_{t}",
                unit="ratio",
                kind="content_signal",
                caliber=caliber,
                stat_window=CORPUS_WINDOW,
                stat_window_aligned=True,
                baseline_value=(numer / denom) if usable else None,
                baseline_source="真实公开评论（opencli_comments，已核验）",
                baseline_is_synthetic=False,
                comparison_rule=(
                    f"下一篇发布后，在同一内容方向「{t}」类信号的出现篇数 / "
                    f"该方向有评论作品数，与本次基线对比（同一窗口：{CORPUS_WINDOW}）"
                    if usable
                    else "无有效分母，本次不设基线"
                ),
                available=usable,
                unavailable_reason="" if usable else caliber.unusable_reason,
            )
        )

        out.append(
            ObservationMetric(
                metric_name=f"signal_count_{t}",
                unit="count",
                kind="content_signal",
                caliber=MetricCaliber(
                    numerator=f"作用域内「{t}」类已核验评论信号条数（当前 {signal_count.get(t, 0)} 条）",
                    denominator="不适用（计数指标，不构成率）",
                    stat_window=CORPUS_WINDOW,
                    data_source="真实公开评论（opencli_comments，已核验）",
                    ratio=False,
                    usable=True,
                ),
                stat_window=CORPUS_WINDOW,
                stat_window_aligned=True,
                baseline_value=float(signal_count.get(t, 0)),
                baseline_source="真实公开评论（opencli_comments，已核验）",
                baseline_is_synthetic=False,
                comparison_rule=(
                    f"下一篇发布后统计「{t}」类信号条数，与本次基线对比"
                    f"（仅数量对照，不换算为率）"
                ),
                available=True,
            )
        )
    return out


# --- 表现向指标 ---

def build_performance_metrics(
    experiment: CreationExperiment,
    ds: AccountPerformanceDataset,
    *,
    mode: str,
    scope_works_list: Sequence[OwnWorkRecord],
    simulated_rows: Optional[Dict[str, List[Tuple[OwnWorkRecord, Any]]]] = None,
) -> List[ObservationMetric]:
    """表现向观察指标。

    - 正式模式：只使用真实 `creator_backend`（synthetic 一律排除）。
    - 模拟模式：可使用 `simulated_rows`（按统一窗口生成的模拟后台指标）。
    - 真实公开互动计数单独标记为 `kind=public_engagement`，**不与后台口径混用**。
    """
    out: List[ObservationMetric] = []
    simulation = is_simulation_mode(mode)

    # --- 后台指标 ---
    if simulation and simulated_rows is not None:
        rows = simulated_rows
        window = "7天"
        synthetic_flag = True
        source_label = "模拟后台指标（统一 7 天窗口，由 module_b_synthetic_backend 生成）"
    else:
        rows = _backend_rows(scope_works_list, allow_synthetic=False)
        synthetic_flag = False
        source_label = "真实创作者后台导出（creator_backend）"
        window = _stat_window_of([m for lst in rows.values() for m in lst])

    total: Dict[str, float] = {}
    for name, lst in rows.items():
        total[name] = sum(float(_metric_value(m) or 0.0) for _, m in lst)

    # 比率型后台指标（分子分母都存在才可用）
    for metric_name, num_name, den_name, label in BACKEND_RATIO_PAIRS:
        if num_name not in total or den_name not in total:
            continue
        den = total.get(den_name, 0.0)
        usable = den > 0
        caliber = MetricCaliber(
            numerator=f"{label}分子：{num_name} 合计（当前 {total.get(num_name, 0.0):.0f}）",
            denominator=f"{label}分母：{den_name} 合计（当前 {den:.0f}）",
            stat_window=window,
            data_source=source_label,
            ratio=True,
            usable=usable,
            unusable_reason="" if usable else "分母为 0，无有效分母",
        )
        out.append(
            ObservationMetric(
                metric_name=metric_name,
                unit="ratio",
                kind="backend",
                caliber=caliber,
                stat_window=window,
                stat_window_aligned=bool(window),
                baseline_value=(total.get(num_name, 0.0) / den) if usable else None,
                baseline_source=source_label,
                baseline_is_synthetic=synthetic_flag,
                comparison_rule=(
                    f"下一篇发布后按同一窗口（{window}）计算{label}，与本次基线对比"
                    if usable
                    else "无有效分母，本次不设基线"
                ),
                available=usable,
                unavailable_reason="" if usable else caliber.unusable_reason,
            )
        )

    # 计数型后台指标（曝光、阅读、涨粉、平均观看时长）
    for name in ("impressions", "reads", "follower_delta", "avg_watch_duration"):
        if name not in total:
            continue
        unit = "seconds" if name == "avg_watch_duration" else "count"
        out.append(
            ObservationMetric(
                metric_name=name,
                unit=unit,
                kind="backend",
                caliber=MetricCaliber(
                    numerator=(
                        f"{name} 合计/均值（当前 {total[name]:.2f}）"
                        if name != "avg_watch_duration"
                        else f"{name} 均值（当前 {total[name]:.2f} 秒）"
                    ),
                    denominator="不适用（计数/时长指标，不构成率）",
                    stat_window=window,
                    data_source=source_label,
                    ratio=False,
                    usable=True,
                ),
                stat_window=window,
                stat_window_aligned=bool(window),
                baseline_value=float(total[name]),
                baseline_source=source_label,
                baseline_is_synthetic=synthetic_flag,
                comparison_rule=(
                    f"下一篇发布后按同一窗口（{window}）统计 {name}，与本次基线对比"
                    "（仅数量对照，不换算为率）"
                ),
                available=True,
            )
        )

    # --- 真实公开互动计数（与后台口径分开标记） ---
    pub = _public_counts(scope_works_list)
    for name, label in PUBLIC_COUNT_METRICS:
        if name not in pub:
            continue
        out.append(
            ObservationMetric(
                metric_name=f"public_{name}",
                unit="count",
                kind="public_engagement",
                caliber=MetricCaliber(
                    numerator=f"作用域内{label}累计（当前 {pub[name]:.0f}）",
                    denominator="不适用（计数指标，不构成率、不作排名）",
                    stat_window="未声明（累计数量口径）",
                    data_source="公开主页互动数（public_homepage）",
                    ratio=False,
                    usable=True,
                ),
                stat_window="未声明（累计数量口径）",
                stat_window_aligned=False,
                baseline_value=float(pub[name]),
                baseline_source="公开主页互动数（public_homepage）",
                baseline_is_synthetic=False,
                comparison_rule=(
                    f"下一篇发布后统计{label}，与本次作用域累计数量对比"
                    "（仅数量参照；统计窗口未声明，不作率、不作跨作品排名）"
                ),
                available=True,
            )
        )
    return out


def build_metric_plan(
    experiment: CreationExperiment,
    ds: AccountPerformanceDataset,
    run: Optional[ModuleBAnalysisRun],
    *,
    mode: str = "official",
    needs: Sequence[ReaderNeed] = (),
    simulated_rows: Optional[Dict[str, List[Tuple[OwnWorkRecord, Any]]]] = None,
) -> Tuple[List[ObservationMetric], MetricState, str]:
    """统一指标计划入口。

    返回 (观察指标列表, 指标状态, 状态说明)。
    """
    state, reason = evaluate_metric_state(ds, mode=mode)
    simulation = is_simulation_mode(mode)

    scoped = scope_works(experiment, ds, run)
    scope_note_ids = {w.note_id for w in scoped}

    metrics: List[ObservationMetric] = []
    metrics.extend(
        build_content_metrics(
            experiment,
            ds,
            run,
            needs=needs,
            scope_note_ids=scope_note_ids,
        )
    )

    # 表现向：仅在有可用后台口径时产出
    performance_ok = state in ("comparable", "synthetic_simulation")
    if performance_ok:
        metrics.extend(
            build_performance_metrics(
                experiment,
                ds,
                mode=mode,
                scope_works_list=scoped,
                simulated_rows=simulated_rows,
            )
        )
    elif state == "public_baseline":
        # 只有真实公开互动：只给计数参照，不给后台口径
        metrics.extend(
            [
                m
                for m in build_performance_metrics(
                    experiment,
                    ds,
                    mode="official",
                    scope_works_list=scoped,
                )
                if m.kind == "public_engagement"
            ]
        )
    return metrics, state, reason


def assert_no_synthetic_evidence(refs: Sequence[EvidenceRef]) -> None:
    """程序层拦截：模拟/合成来源不得进入证据链。"""
    for r in refs:
        if "SYNTHETIC" in (r.source or "").upper():
            raise ValueError("synthetic_source_in_evidence")


__all__ = [
    "BACKEND_METRIC_NAMES",
    "BACKEND_RATIO_PAIRS",
    "CORPUS_WINDOW",
    "PUBLIC_COUNT_METRICS",
    "SYNTHETIC_NOTICE",
    "assert_no_synthetic_evidence",
    "build_content_metrics",
    "build_metric_plan",
    "build_performance_metrics",
    "evaluate_metric_state",
    "is_simulation_mode",
    "scope_works",
]
