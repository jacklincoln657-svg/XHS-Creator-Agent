"""指标可比性检查（阶段 2 底座）。

`performance_comparison_available` 只是一个粗粒度布尔值（"有没有 creator_backend
且 present 的指标"），不足以支撑报告层的表现对照结论。本模块给出**具体资格判断**。

四态判定
--------
- `comparable`         真实、可比：满足全部前置条件，可展示有限的表现对照。
- `insufficient`       有真实指标，但不满足比较条件：说明具体缺少什么。
- `not_applicable`     完全没有后台指标：内容分析照常，绩效章节不补齐。
- `blocked_by_synthetic` 只有模拟指标：仅展示演示状态，不产生真实绩效结论。

关键规则（经产品审查修正）
--------------------------
1. **先排除 synthetic，再评估剩余真实样本。**
   存在混合数据（部分 synthetic + 部分真实）时，不能因为出现一条 synthetic
   就无条件否定所有真实指标；应剔除 synthetic 后评估真实部分。
2. **未知窗口 / 未知单位 / 未知观察时长 → insufficient，不推测。**
   不同发布时间作品的累计快照不能直接做排名。
3. 账号周期数据（`account_period_stats`）属于账号级，不拆到单篇作品。
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Dict, List, Literal, Optional, Sequence, Set

from pydantic import BaseModel, Field

from app.models.own_account import AccountPerformanceDataset, OwnWorkRecord

ComparabilityState = Literal[
    "comparable", "insufficient", "not_applicable", "blocked_by_synthetic"
]


class MetricComparabilityResult(BaseModel):
    """表现对照资格判定结果。"""

    state: ComparabilityState = "not_applicable"
    reason: str = ""
    # 参与比较的样本量（作品数）
    sample_size: int = 0
    # 参与比较的指标名
    metric_names: List[str] = Field(default_factory=list)
    # 具体检查明细（逐项说明通过/未通过）
    checks: List[str] = Field(default_factory=list)
    # 缺失项（用于报告层说明「具体缺少什么」）
    missing: List[str] = Field(default_factory=list)

    @property
    def comparable(self) -> bool:
        return self.state == "comparable"


# 作品级可比较所需的最小样本量
MIN_COMPARABLE_WORKS = 3

# 观察时长差异容忍上限（天数）；超过则视为不同观察窗口
MAX_OBSERVATION_GAP_DAYS = 7


def _iter_backend_metrics(
    ds: AccountPerformanceDataset,
) -> List[tuple[str, Any]]:
    """返回 (note_id, metric) 列表，只含 creator_backend 且 present 有值的指标。"""
    rows: List[tuple[str, Any]] = []
    for w in ds.works or []:
        for m in w.metrics or []:
            if m.presence != "present" or m.value is None:
                continue
            if m.metric_class != "creator_backend":
                continue
            rows.append((w.note_id, m))
    return rows


def _has_synthetic_present(ds: AccountPerformanceDataset) -> bool:
    for w in ds.works or []:
        for m in w.metrics or []:
            if m.presence == "present" and m.value is not None:
                if m.metric_class == "synthetic":
                    return True
    return False


def _unmatched_backend_rows(ds: AccountPerformanceDataset) -> int:
    n = 0
    for o in ds.metric_import_orphans or []:
        if any(
            m.presence == "present"
            and m.value is not None
            and m.metric_class == "creator_backend"
            for m in (o.metrics or [])
        ):
            n += 1
    return n


def _parse_window_date_range(raw: str) -> Optional[float]:
    """解析日期区间写法，返回**含首尾**的天数；不是日期区间则返回 None。

    支持分隔符 "~" / "-" / "至" / "到"，以及 "-" / "/" 两种日期内分隔。
    例："2026-01-01~2026-01-07" → 7；"2026/01/01 - 2026/01/07" → 7。
    """
    text = raw.strip()
    # 分隔符（区间用 ~ 或 至/到；"-" 单独用会与日期内分隔混淆，先排除）
    parts = None
    for sep in ("~", "～", "至", "到"):
        if sep in text:
            parts = [p.strip() for p in text.split(sep, 1)]
            break
    if parts is None and " - " in text:
        parts = [p.strip() for p in text.split(" - ", 1)]
    if not parts or len(parts) != 2:
        return None

    start = _parse_window_date(parts[0])
    end = _parse_window_date(parts[1])
    if start is None or end is None:
        return None
    days = (end - start).days + 1  # 含首尾
    if days <= 0:
        return None
    return float(days)


def _parse_window_date(text: str) -> Optional[date]:
    """解析单个日期；格式不识别返回 None。"""
    s = (text or "").strip()
    m = re.match(r"^(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?$", s)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _observation_days(m: Any) -> Optional[float]:
    """从 stat_window 推断观察天数；无法确定则 None（不推测）。

    支持两种写法：
    - 天数写法："7天" / "7 天" / "7d"
    - 日期区间写法："2026-01-01~2026-01-07"（也支持 "2026-01-01 - 2026-01-07"、
      "2026/01/01~2026/01/07"）。日期区间按**含首尾**计算天数，
      即 end - start + 1，与「1 号到 7 号共 7 天」的自然读法一致。

    ⚠️ 口径固定为「含首尾」。改口径会改变观察时长差异判定，
    因此这里只做格式兼容，不调整任何阈值或判据。
    """
    raw = (getattr(m, "stat_window", None) or "").strip()
    if not raw:
        return None

    # --- 日期区间写法：优先解析（否则会被误当成超长天数）---
    span = _parse_window_date_range(raw)
    if span is not None:
        return span

    # --- 天数写法 ---
    digits = ""
    for ch in raw:
        if ch.isdigit():
            digits += ch
        elif digits:
            break
    if not digits:
        return None
    try:
        val = float(digits)
    except ValueError:
        return None
    if val > 365:  # 更像日期序列而非天数
        return None
    return val


def _window_key(m: Any) -> str:
    return (getattr(m, "stat_window", None) or "").strip()


def _unit_key(m: Any) -> str:
    return (getattr(m, "unit", None) or "").strip()


def evaluate_metric_comparability(
    ds: AccountPerformanceDataset,
) -> MetricComparabilityResult:
    """判定该 Dataset 是否具备「真实表现对照」资格。"""
    checks: List[str] = []
    missing: List[str] = []

    backend_rows = _iter_backend_metrics(ds)
    has_synthetic = _has_synthetic_present(ds)

    # --- 情形 1：没有任何 creator_backend 指标 ---
    if not backend_rows:
        if has_synthetic:
            checks.append("synthetic_present: 存在模拟后台指标（演示数据）")
            return MetricComparabilityResult(
                state="blocked_by_synthetic",
                reason=(
                    "仅有模拟（synthetic）后台指标：可做内容与读者反馈分析，"
                    "但不得产出真实绩效结论或排名。"
                ),
                checks=checks,
                missing=["creator_backend 真实指标"],
            )
        checks.append("no_backend_metrics: 未找到 creator_backend 指标")
        return MetricComparabilityResult(
            state="not_applicable",
            reason=(
                "没有后台导出指标：内容与读者反馈分析照常完成，"
                "本次不输出表现对照章节（不补齐、不推测）。"
            ),
            checks=checks,
            missing=["creator_backend 真实指标"],
        )

    # --- 情形 2：有真实指标（可能混入 synthetic）---
    # 关键：先排除 synthetic，只评估真实部分
    checks.append(
        f"backend_metrics: 找到 {len(backend_rows)} 条 creator_backend present 指标"
    )
    if has_synthetic:
        checks.append(
            "synthetic_mixed: 数据中同时存在 synthetic 指标，"
            "已将其排除出比较样本，不因此否定真实指标"
        )

    # 3.1 作品可靠匹配：未匹配的孤儿行不计入
    orphan_rows = _unmatched_backend_rows(ds)
    if orphan_rows:
        missing.append(f"{orphan_rows} 行 creator_backend 指标未匹配到作品（不计入）")

    # 3.2 样本量
    note_ids: Set[str] = {nid for nid, _ in backend_rows}
    sample_size = len(note_ids)
    if sample_size < MIN_COMPARABLE_WORKS:
        missing.append(
            f"可比较作品数 {sample_size} 篇（需要≥{MIN_COMPARABLE_WORKS}）"
        )

    # 3.3 指标定义一致性：同一指标名必须只有一个 unit
    unit_by_metric: Dict[str, Set[str]] = {}
    for _, m in backend_rows:
        unit_by_metric.setdefault(m.name, set()).add(_unit_key(m))
    inconsistent_units = [
        name for name, units in unit_by_metric.items() if len(units) > 1
    ]
    if inconsistent_units:
        missing.append(
            "指标单位不一致：" + "、".join(sorted(inconsistent_units)[:5])
        )
    else:
        checks.append("units_consistent: 指标单位一致或未声明")

    # 3.4 统计观察窗口一致性
    window_by_metric: Dict[str, Set[str]] = {}
    for _, m in backend_rows:
        window_by_metric.setdefault(m.name, set()).add(_window_key(m))
    empty_window = [
        name for name, wins in window_by_metric.items() if not any(wins)
    ]
    multi_window = [
        name
        for name, wins in window_by_metric.items()
        if len([w for w in wins if w]) > 1
    ]
    if empty_window:
        missing.append(
            "缺少统计观察窗口（stat_window）声明：" + "、".join(sorted(empty_window)[:5])
        )
    if multi_window:
        missing.append(
            "统计观察窗口不一致：" + "、".join(sorted(multi_window)[:5])
        )
    if not empty_window and not multi_window:
        checks.append("windows_consistent: 统计观察窗口一致或未声明")

    # 3.5 观察时长差异
    durations = [
        d
        for d in (_observation_days(m) for _, m in backend_rows)
        if d is not None
    ]
    if durations:
        gap = max(durations) - min(durations)
        if gap > MAX_OBSERVATION_GAP_DAYS:
            missing.append(
                f"不同作品观察时长差异 {gap:.0f} 天"
                f"（超过 {MAX_OBSERVATION_GAP_DAYS} 天）：累计快照不可直接排名"
            )
        else:
            checks.append(f"observation_span: 观察时长差异 {gap:.0f} 天（可接受）")
    else:
        missing.append("无法确定观察时长：不得推测，需导出中提供 stat_window")

    # 3.6 账号周期数据独立（不参与单篇比较）
    if ds.account_period_stats:
        checks.append(
            "account_period_stats: 账号周期数据独立保留，不拆到单篇作品"
        )

    metric_names = sorted({m.name for _, m in backend_rows})

    if missing:
        return MetricComparabilityResult(
            state="insufficient",
            reason=(
                "存在真实后台指标，但不满足作品级比较条件："
                + "；".join(missing)
                + "。本次仅展示内容与读者反馈结论，不产出表现对照。"
            ),
            sample_size=sample_size,
            metric_names=metric_names,
            checks=checks,
            missing=missing,
        )

    return MetricComparabilityResult(
        state="comparable",
        reason=(
            f"真实后台指标 {len(backend_rows)} 条覆盖 {sample_size} 篇作品，"
            "口径、单位与观察窗口一致，可做有限的表现对照。"
        ),
        sample_size=sample_size,
        metric_names=metric_names,
        checks=checks,
        missing=missing,
    )


def attach_comparability(
    ds: AccountPerformanceDataset,
) -> MetricComparabilityResult:
    """判定并把结果写回 Dataset 的 capability notes（供前端与报告层使用）。"""
    result = evaluate_metric_comparability(ds)
    notes = list(ds.analysis_capability_notes or [])
    line = f"表现对照资格={result.state}：{result.reason}"
    if line not in notes:
        notes.append(line)
    ds.analysis_capability_notes = notes
    return result
