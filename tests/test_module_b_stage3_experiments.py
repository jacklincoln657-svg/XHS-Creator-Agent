"""模块 B 阶段 3：创作实验建议 UNIT 测试（不调 LLM）。

覆盖：
- 方向级 / 账号级作用域约束（不互串）
- 需求聚类合并与数量上限
- 证据核验与置信度程序判定
- 泛化措辞与口径纪律
- **模拟表现向实验路径确实能产出完整的表现向实验建议**
- 实验执行状态机
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from app.models.module_b_analysis import (
    AccountSynthesis,
    ContentDirection,
    EvidenceRef,
    ModuleBAnalysisRun,
    ReaderNeed,
    SingleNoteCommentAnalysis,
)
from app.models.module_b_experiment import (
    ALLOWED_TRANSITIONS,
    CreationExperiment,
    ExperimentExecution,
    ObservedValue,
)
from app.models.own_account import (
    AccountPerformanceDataset,
    OwnCommentRecord,
    OwnWorkRecord,
    SourcedMetric,
)
from app.services.module_b_experiment_metrics import (
    SYNTHETIC_NOTICE,
    evaluate_metric_state,
)
from app.services.module_b_experiment_store import (
    ExperimentTransitionError,
    apply_transition,
)
from app.services.module_b_experiments import (
    MAX_ACCOUNT_EXPERIMENTS,
    MAX_DIRECTION_EXPERIMENTS,
    build_experiments,
)
from app.services.module_b_synthetic_backend import (
    SIMULATION_STAT_WINDOW,
    build_batch_synthetic_backend,
    simulated_backend_rows,
)


# ─────────────────────────── 夹具 ───────────────────────────

def _work(
    note_id: str,
    *,
    title: str,
    body: str,
    comments: List[str],
    likes: float = 100.0,
    comments_count: float = 10.0,
    collects: float = 20.0,
) -> OwnWorkRecord:
    return OwnWorkRecord(
        note_id=note_id,
        title=title,
        content=body,
        body_status="success",
        comments_status="success",
        comments_count_fetched=len(comments),
        match_status="MATCHED",
        comments=[
            OwnCommentRecord(
                note_id=note_id,
                comment_id=None,
                text=c,
                attribution_ok=True,
                source="opencli_comments",
            )
            for c in comments
        ],
        metrics=[
            SourcedMetric(
                name="likes",
                value=likes,
                value_raw=str(likes),
                source="public_homepage",
                presence="present",
                metric_class="public_engagement",
                unit="count",
            ),
            SourcedMetric(
                name="comments",
                value=comments_count,
                value_raw=str(comments_count),
                source="public_homepage",
                presence="present",
                metric_class="public_engagement",
                unit="count",
            ),
            SourcedMetric(
                name="collects",
                value=collects,
                value_raw=str(collects),
                source="public_homepage",
                presence="present",
                metric_class="public_engagement",
                unit="count",
            ),
        ],
    )


def _dataset(works: List[OwnWorkRecord]) -> AccountPerformanceDataset:
    return AccountPerformanceDataset(
        dataset_id="ds_test",
        run_id="run_test",
        account_user_id="u_test",
        account_role="own",
        homepage_url="https://www.xiaohongshu.com/user/profile/u_test",
        status="completed",
        works=works,
    )


def _evidence(note_id: str, excerpt: str) -> EvidenceRef:
    return EvidenceRef(
        note_id=note_id,
        kind="comment",
        comment_id=None,
        excerpt=excerpt,
        source="opencli_comments",
        verified=True,
    )


def _need(
    need_id: str,
    description: str,
    *,
    level: str = "direction",
    direction_ids: Optional[List[str]] = None,
    direction_names: Optional[List[str]] = None,
    note_ids: Optional[List[str]] = None,
    supports: Optional[List[EvidenceRef]] = None,
    confidence: str = "medium",
    signal_type: str = "question",
) -> ReaderNeed:
    """构造需求夹具。

    **一致性约定**：`supporting_evidence` 的 note_id、`supporting_note_ids`
    与 `work_coverage` 必须彼此一致 —— 不得手写 coverage 掩盖
    实际证据数量不足。
    """
    if supports is None:
        supports = [
            _evidence("n1", "想要按难度分层的书单"),
            _evidence("n2", "想知道这本适不适合入门"),
        ]
    # note_ids / work_coverage 一律由**实际证据**推导，避免手写数字掩盖问题
    derived_note_ids = list(note_ids) if note_ids is not None else sorted(
        {e.note_id for e in supports}
    )
    coverage = len(derived_note_ids)
    return ReaderNeed(
        need_id=need_id,
        description=description,
        level=level,  # type: ignore[arg-type]
        direction_ids=direction_ids if direction_ids is not None else ["dir_a"],
        direction_names=direction_names if direction_names is not None else ["方向A"],
        signal_type=signal_type,
        supporting_evidence=supports,
        supporting_note_ids=derived_note_ids,
        work_coverage=coverage,
        support_count=len(supports),
        confidence=confidence,  # type: ignore[arg-type]
        repeated_across_works=coverage >= 2,
    )


def _run(
    ds: AccountPerformanceDataset,
    *,
    directions: List[ContentDirection],
    direction_needs: List[ReaderNeed],
    cross_needs: List[ReaderNeed],
    singles: Optional[List[SingleNoteCommentAnalysis]] = None,
) -> ModuleBAnalysisRun:
    return ModuleBAnalysisRun(
        analysis_id="an_test",
        dataset_id=ds.dataset_id,
        account_role="own",
        status="completed",
        single_note=singles or [],
        account_synthesis=AccountSynthesis(
            content_directions=directions,
            direction_needs=direction_needs,
            cross_direction_needs=cross_needs,
            repeated_needs=direction_needs + cross_needs,
        ),
    )


def _direction(direction_id: str, name: str, note_ids: List[str]) -> ContentDirection:
    return ContentDirection(
        direction_id=direction_id,
        name=name,
        topic=name,
        note_ids=note_ids,
        work_count=len(note_ids),
    )


@pytest.fixture
def simple_world():
    """夹具：3 个内容方向互不重叠，便于精确验证跨方向判定。

    方向划分（**互不重叠**）：
      dir_a 历史书单推荐   → n1, n2
      dir_b 单本历史著作评介 → n3, n4

    每条需求的证据摘录都**真实存在于对应作品的评论里**，
    且 `supporting_note_ids` / `work_coverage` 由证据推导（见 `_need`）。
    """
    works = [
        _work(
            "n1",
            title="中国史入门书单",
            body="历史书单正文内容，列出十本入门历史书，供新手选择阅读。",
            comments=["想要按难度分层的书单", "有没有电子版", "太学术了读不下去"],
        ),
        _work(
            "n2",
            title="世界史入门书单",
            body="世界史入门书单正文，按国别与年代列出适合新手的历史读物。",
            comments=["想知道这本适不适合入门", "能不能讲讲人物动机"],
        ),
        _work(
            "n3",
            title="一本书的读后感",
            body="单本历史著作的详细测评与评价，包含难度提示和阅读顺序建议。",
            comments=["想知道这本讲了什么", "有没有回放"],
        ),
        _work(
            "n4",
            title="另一本书的评介",
            body="另一部历史著作的评介文章，讨论版本、装帧与阅读门槛。",
            comments=["想确认这本适不适合初学者", "电子版在哪买"],
        ),
    ]
    ds = _dataset(works)
    directions = [
        _direction("dir_a", "历史书单推荐", ["n1", "n2"]),
        _direction("dir_b", "单本历史著作评介", ["n3", "n4"]),
    ]
    dir_needs = [
        _need(
            "need_1",
            "读者希望获得按难度分层的入门书单推荐",
            direction_ids=["dir_a"],
            direction_names=["历史书单推荐"],
            supports=[
                _evidence("n1", "想要按难度分层的书单"),
                _evidence("n2", "想知道这本适不适合入门"),
            ],
        ),
        _need(
            "need_2",
            "读者希望获得按难度分层的入门书单推荐指南",
            direction_ids=["dir_a"],
            direction_names=["历史书单推荐"],
            supports=[
                _evidence("n1", "想要按难度分层的书单"),
                _evidence("n2", "想知道这本适不适合入门"),
            ],
        ),
        _need(
            "need_3",
            "读者想知道某本历史书是否适合入门阅读",
            direction_ids=["dir_b"],
            direction_names=["单本历史著作评介"],
            supports=[
                _evidence("n3", "想知道这本讲了什么"),
                _evidence("n4", "想确认这本适不适合初学者"),
            ],
        ),
    ]
    cross_needs = [
        _need(
            "need_x1",
            "读者希望获得按难度分层的入门书单推荐",
            level="cross_direction",
            direction_ids=["dir_a", "dir_b"],
            direction_names=["历史书单推荐", "单本历史著作评介"],
            # n1 属 dir_a、n4 属 dir_b → 真正跨两个方向
            supports=[
                _evidence("n1", "想要按难度分层的书单"),
                _evidence("n4", "想确认这本适不适合初学者"),
            ],
        ),
    ]
    run = _run(ds, directions=directions, direction_needs=dir_needs, cross_needs=cross_needs)
    return ds, run, dir_needs, cross_needs


# ─────────────────────────── 1. 作用域 ───────────────────────────

def test_direction_experiment_has_single_direction(simple_world):
    ds, run, _, _ = simple_world
    exps, _ = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    dir_exps = [e for e in exps if e.scope_level == "direction"]
    assert dir_exps, "应产出方向级实验"
    for e in dir_exps:
        assert len(e.direction_ids) == 1
        assert len(e.direction_names) == 1


def test_direction_and_account_scopes_do_not_mix(simple_world):
    ds, run, dir_needs, cross_needs = simple_world
    exps, _ = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    dir_exps = [e for e in exps if e.scope_level == "direction"]
    acc_exps = [e for e in exps if e.scope_level == "account"]
    assert dir_exps and acc_exps

    dir_need_ids = {n.need_id for n in dir_needs}
    cross_need_ids = {n.need_id for n in cross_needs}
    for e in dir_exps:
        assert set(e.source_need_ids) <= dir_need_ids
        assert not (set(e.source_need_ids) & cross_need_ids)
    for e in acc_exps:
        assert set(e.source_need_ids) <= cross_need_ids
        assert e.direction_ids == []


def test_account_experiment_source_spans_multiple_directions(simple_world):
    """账号级实验的证据必须**实际**横跨 ≥2 个内容方向。

    不能只验证 note_id 数量 > 1 —— 两篇作品可能同属一个方向。
    """
    ds, run, _, _ = simple_world
    exps, _ = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    acc = [e for e in exps if e.scope_level == "account"]
    assert acc

    # 作品 → 方向集合（与生产代码同一套反查口径）
    note_to_dirs: Dict[str, Set[str]] = {}
    for d in run.account_synthesis.content_directions:
        for nid in d.note_ids or []:
            note_to_dirs.setdefault(nid, set()).add(d.direction_id)

    for e in acc:
        evidence_notes = {ev.note_id for ev in e.supporting_evidence}
        # 证据涉及的方向集合
        dirs: Set[str] = set()
        for nid in evidence_notes:
            dirs |= note_to_dirs.get(nid, set())
        assert len(dirs) >= 2, (
            f"账号级实验 {e.experiment_id} 的证据只覆盖 {dirs}，"
            f"证据作品={sorted(evidence_notes)}"
        )
        # 且必须有 ≥2 篇**不同**作品分别提供不同方向的证据
        assert len(evidence_notes) >= 2


def test_account_experiment_rejected_when_evidence_spans_one_direction(simple_world):
    """反例：需求**声明**跨两个方向，但核验后证据只来自一个方向 → 必须拒收。

    账号级作用域不能仅凭 `ReaderNeed.direction_ids` 自述成立。
    """
    ds, run, _, _ = simple_world
    # 声称跨 dir_a / dir_b，但证据全部落在 n1 与 n2（两者都只属 dir_a）
    fake = _need(
        "need_fake_acc",
        "读者希望获得按难度分层的入门书单推荐",
        level="cross_direction",
        direction_ids=["dir_a", "dir_b"],
        direction_names=["历史书单推荐", "单本历史著作评介"],
        supports=[
            _evidence("n1", "想要按难度分层的书单"),
            _evidence("n2", "想知道这本适不适合入门"),
        ],
    )
    run.account_synthesis.cross_direction_needs = [fake]
    exps, diags = build_experiments(run, ds, use_llm=False, mode="official", now="t0")

    acc = [e for e in exps if e.scope_level == "account"]
    assert not acc, "证据只落在一个方向的账号级实验必须被拒收"
    assert any("experiment_rejected" in d for d in diags), "拒收原因应写入 diagnostics"
    assert any("跨方向" in d for d in diags), "拒收原因应说明跨方向证据不足"


def test_account_experiment_rejected_when_single_work_spans_two_directions(simple_world):
    """反例：单篇作品同时属于两个方向，也不得单独满足跨方向条件。

    注意：单篇证据在需求聚类阶段就会先被 `work_coverage < 2` 拦掉，
    因此这里**直接测守卫函数**，验证「单篇跨多方向」这一条规则本身。
    """
    from app.services.module_b_experiments import _cross_direction_evidence_ok

    ds, run, _, _ = simple_world
    # 临时让 n2 同时归属两个方向
    for d in run.account_synthesis.content_directions:
        if d.direction_id == "dir_b":
            d.note_ids = ["n2"]

    supports = [_evidence("n2", "想知道这本适不适合入门")]
    ok, reason, dirs = _cross_direction_evidence_ok(run, supports)
    assert not ok, "单篇作品跨两个方向不得满足跨方向证据条件"
    assert "单篇" in reason or "跨方向" in reason
    # 两篇都属 dir_a、dir_b —— 方向数 ≥2 但作品数不足
    assert len(dirs) == 2

    # 端到端：单篇需求也不会生成账号级实验
    fake = _need(
        "need_fake_single",
        "读者希望获得按难度分层的入门书单推荐",
        level="cross_direction",
        direction_ids=["dir_a", "dir_b"],
        direction_names=["历史书单推荐", "单本历史著作评介"],
        supports=[_evidence("n2", "想知道这本适不适合入门")],
    )
    run.account_synthesis.cross_direction_needs = [fake]
    exps, diags = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    assert not [e for e in exps if e.scope_level == "account"]
    assert any(
        "cluster_skipped_low_coverage" in d or "experiment_rejected" in d
        for d in diags
    ), "拒收原因应写入 diagnostics"


def test_direction_need_with_multiple_directions_is_rejected(simple_world):
    ds, run, dir_needs, _ = simple_world
    # 伪造一条 level=direction 但归属 2 个方向的需求
    bad = _need(
        "need_bad",
        "读者想要一份混合两个方向的书单",
        direction_ids=["dir_a", "dir_b"],
        direction_names=["历史书单推荐", "单本历史著作评介"],
        note_ids=["n1", "n2"],
    )
    run.account_synthesis.direction_needs = dir_needs + [bad]
    exps, diags = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    for e in exps:
        assert "need_bad" not in e.source_need_ids
    assert any("cluster_skipped_scope" in d for d in diags)


# ─────────────────────────── 2. 数量与合并 ───────────────────────────

def test_synonymous_needs_are_merged_not_one_to_one(simple_world):
    ds, run, _, _ = simple_world
    exps, _ = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    dir_exps = [e for e in exps if e.scope_level == "direction"]
    # need_1 与 need_2 语义相近 → 应合并为一条实验
    merged = [e for e in dir_exps if len(e.source_need_ids) >= 2]
    assert merged, "同义需求应合并为一条实验"
    assert len(dir_exps) < 3, "不应把 3 条方向需求一对一变成 3 条实验"


def test_experiment_count_respects_limits(simple_world):
    ds, run, _, _ = simple_world
    many = []
    topics = [
        "朝代断代顺序梳理",
        "电子版获取渠道",
        "实体书装帧材质",
        "阅读计时工具方法",
        "线下讲座城市分布",
        "活动回放录像",
        "版本勘误与错字",
        "作者生平考据",
        "插图史料出处",
        "跨国比较视角",
        "青少年分级阅读",
        "跨学科延伸书目",
    ]
    for i, t in enumerate(topics):
        many.append(
            _need(
                f"need_many_{i}",
                f"读者提出关于{t}的具体请求",
                direction_ids=["dir_a"],
                direction_names=["历史书单推荐"],
                note_ids=["n1", "n2"],
            )
        )
    run.account_synthesis.direction_needs = many
    run.account_synthesis.cross_direction_needs = []
    exps, diags = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    assert len(exps) <= MAX_DIRECTION_EXPERIMENTS
    assert any("experiment_truncated" in d for d in diags)


def test_single_work_need_does_not_generate_experiment(simple_world):
    ds, run, dir_needs, _ = simple_world
    lonely = _need(
        "need_solo",
        "读者想知道博主下一场讲座在哪个城市举办",
        direction_ids=["dir_b"],
        direction_names=["单本历史著作评介"],
        note_ids=["n2"],
        confidence="low",
    )
    run.account_synthesis.direction_needs = dir_needs + [lonely]
    exps, diags = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    for e in exps:
        assert "need_solo" not in e.source_need_ids
    assert any("cluster_skipped_low_coverage" in d for d in diags)


# ─────────────────────────── 3. 证据与置信度 ───────────────────────────

def test_fabricated_evidence_is_rejected(simple_world):
    ds, run, dir_needs, _ = simple_world
    fake = _need(
        "need_fake",
        "读者要求提供一份并不存在的证据支撑的说法",
        direction_ids=["dir_a"],
        direction_names=["历史书单推荐"],
        note_ids=["n1", "n2"],
        supports=[_evidence("n1", "这句摘录根本不在任何评论里出现过")],
    )
    run.account_synthesis.direction_needs = [fake]
    run.account_synthesis.cross_direction_needs = []
    exps, _ = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    assert not exps, "证据不可核验时不得生成实验"


def test_confidence_is_program_assigned(simple_world):
    ds, run, _, _ = simple_world
    exps, _ = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    for e in exps:
        # 置信度必须由程序给出理由
        assert e.confidence in ("low", "medium", "high", "unknown")
        assert e.confidence_reason


def test_synthetic_never_enters_supporting_evidence(simple_world):
    ds, run, _, _ = simple_world
    exps, _ = build_experiments(run, ds, use_llm=False, mode="simulation", now="t0")
    for e in exps:
        for ev in e.supporting_evidence + e.counter_evidence:
            assert "SYNTHETIC" not in (ev.source or "").upper()


# ─────────────────────────── 4. 模拟表现向路径（关键）───────────────────────────

def test_simulation_mode_produces_performance_experiment(simple_world):
    """模拟模式必须**实际产出**带表现向观察指标的战斗建议。"""
    ds, run, _, _ = simple_world
    exps, _ = build_experiments(run, ds, use_llm=False, mode="simulation", now="t0")
    assert exps, "模拟模式应产出实验建议"

    perf_exps = [
        e
        for e in exps
        if any(m.kind == "backend" for m in e.observation_metrics)
    ]
    assert perf_exps, "模拟模式应产出含后台指标的表现向实验"

    for e in perf_exps:
        assert e.metric_state == "synthetic_simulation"
        assert e.synthetic_notice, "模拟实验必须带模拟声明"
        assert "不代表真实经营效果" in e.synthetic_notice
        # 建议内容必须完整
        assert e.title and e.hypothesis and e.change_plan
        assert e.pass_condition and e.fail_condition
        # 观察指标必须有口径
        backend_metrics = [m for m in e.observation_metrics if m.kind == "backend"]
        assert backend_metrics
        for m in backend_metrics:
            assert m.caliber.numerator
            assert m.caliber.data_source
            assert m.baseline_value is not None
            assert m.baseline_is_synthetic is True


def test_official_mode_refuses_synthetic_performance(simple_world):
    """正式模式：synthetic 不得产出表现向结论。"""
    ds, run, _, _ = simple_world
    exps, _ = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    for e in exps:
        assert e.metric_state != "synthetic_simulation"
        assert not any(
            m.kind == "backend" and m.baseline_is_synthetic
            for m in e.observation_metrics
        )


def test_stage2_comparability_behavior_unchanged(simple_world):
    """Stage 2 的 evaluate_metric_comparability 行为未被修改。"""
    from app.services.module_b_metric_comparability import (
        evaluate_metric_comparability,
    )

    ds, run, _, _ = simple_world
    # 给作品加上 synthetic 后台指标
    for w in ds.works:
        w.metrics.append(
            SourcedMetric(
                name="impressions",
                value=1000.0,
                value_raw="1000",
                source="SYNTHETIC:stage3_simulated_backend:b1",
                presence="present",
                metric_class="synthetic",
                unit="count",
                stat_window=SIMULATION_STAT_WINDOW,
            )
        )
    comp = evaluate_metric_comparability(ds)
    assert comp.state == "blocked_by_synthetic"

    state, _ = evaluate_metric_state(ds, mode="official")
    assert state == "blocked_by_synthetic"
    state2, _ = evaluate_metric_state(ds, mode="simulation")
    assert state2 == "synthetic_simulation"


def test_synthetic_backend_metrics_are_deterministic_and_tiered(simple_world):
    ds, run, _, _ = simple_world
    works = ds.works
    batch1 = build_batch_synthetic_backend(works, read_at="t0", batch_id="b1")
    batch2 = build_batch_synthetic_backend(works, read_at="t0", batch_id="b1")
    vals1 = {w.note_id: [m.value for m in ms] for w, ms in batch1}
    vals2 = {w.note_id: [m.value for m in ms] for w, ms in batch2}
    assert vals1 == vals2, "同一 batch 应可复现"

    for _, metrics in batch1:
        for m in metrics:
            assert m.metric_class == "synthetic"
            assert "SYNTHETIC" in m.source
            assert m.stat_window == SIMULATION_STAT_WINDOW


def test_synthetic_backend_is_not_single_formula(simple_world):
    """不同作品的分档不同 → 模拟值不应是同一公式的等比缩放。"""
    ds, _, _, _ = simple_world
    batch = build_batch_synthetic_backend(ds.works, read_at="t0", batch_id="b1")
    ctrs = []
    for _, metrics in batch:
        for m in metrics:
            if m.name == "cover_ctr":
                ctrs.append(m.value)
    assert len(set(ctrs)) >= 2, "CTR 不应全部相同"
    assert max(ctrs) - min(ctrs) > 0.01, "CTR 应有分布"


# ─────────────────────────── 5. 口径纪律 ───────────────────────────

def test_metrics_require_valid_caliber(simple_world):
    ds, run, _, _ = simple_world
    exps, _ = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    for e in exps:
        for m in e.observation_metrics:
            assert m.caliber.numerator
            assert m.caliber.data_source
            if m.caliber.ratio:
                assert m.caliber.denominator, "比率型指标必须有分母"
                assert m.available, "无有效分母的比率指标必须不可用"


def test_public_and_synthetic_metrics_are_separated(simple_world):
    ds, run, _, _ = simple_world
    exps, _ = build_experiments(run, ds, use_llm=False, mode="simulation", now="t0")
    for e in exps:
        kinds = {m.kind for m in e.observation_metrics}
        if "public_engagement" in kinds and "backend" in kinds:
            # 不得混用同一条口径
            for m in e.observation_metrics:
                if m.kind == "public_engagement":
                    assert "SYNTHETIC" not in m.baseline_source.upper()
                    assert m.baseline_is_synthetic is False


def test_public_engagement_not_described_as_rate(simple_world):
    """无「有效分母 + 窗口一致」的比率指标时，不得出现率/转化率表述。"""
    ds, run, _, _ = simple_world
    exps, _ = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    for e in exps:
        has_valid_ratio = any(
            m.caliber.ratio
            and m.available
            and bool(m.caliber.denominator)
            and bool(m.caliber.numerator)
            and m.stat_window_aligned
            for m in e.observation_metrics
        )
        if not has_valid_ratio:
            for bad in ("转化率", "互动率", "点击率", "阅读率", "收藏率", "评论率"):
                assert bad not in e.pass_condition
                assert bad not in e.fail_condition


def test_count_metrics_are_not_described_as_rate(simple_world):
    """内容向计数指标不得在判断条件里被写成「率」。"""
    ds, run, _, _ = simple_world
    exps, _ = build_experiments(run, ds, use_llm=False, mode="official", now="t0")
    for e in exps:
        for m in e.observation_metrics:
            if m.kind == "public_engagement":
                assert not m.caliber.ratio, "公开互动计数不得声明为比率"
                assert m.baseline_is_synthetic is False


# ─────────────────────────── 6. 状态机 ───────────────────────────

def test_state_machine_transitions():
    assert ALLOWED_TRANSITIONS["proposed"] == ("accepted", "rejected")
    assert ALLOWED_TRANSITIONS["accepted"] == ("in_progress", "rejected")
    assert ALLOWED_TRANSITIONS["in_progress"] == ("completed", "rejected")
    assert ALLOWED_TRANSITIONS["completed"] == ("evaluated",)
    assert ALLOWED_TRANSITIONS["evaluated"] == ()
    assert ALLOWED_TRANSITIONS["rejected"] == ()


def _base_experiment() -> CreationExperiment:
    return CreationExperiment(
        experiment_id="exp_t",
        title="t",
        hypothesis="h",
        change_plan="c",
        pass_condition="p",
        fail_condition="f",
    )


def test_illegal_transition_is_rejected():
    rec = _base_experiment()
    rec.status = "accepted"
    with pytest.raises(ExperimentTransitionError):
        apply_transition(rec, target="completed", followup_note_ids=["n1"])


def test_in_progress_requires_adopted_change():
    rec = _base_experiment()
    rec.status = "accepted"
    with pytest.raises(ExperimentTransitionError):
        apply_transition(rec, target="in_progress")


def test_completed_requires_followup_note_ids():
    rec = _base_experiment()
    rec.status = "accepted"
    rec.execution = ExperimentExecution(adopted_change="改开头")
    with pytest.raises(ExperimentTransitionError):
        apply_transition(rec, target="completed")


def test_evaluated_requires_valid_conclusion():
    rec = _base_experiment()
    rec.status = "completed"
    rec.execution = ExperimentExecution(adopted_change="x", followup_note_ids=["n1"])
    with pytest.raises(ExperimentTransitionError):
        apply_transition(rec, target="evaluated", conclusion="great")
    with pytest.raises(ExperimentTransitionError):
        apply_transition(rec, target="evaluated")


def test_terminal_states_have_no_outgoing_transitions():
    for terminal in ("evaluated", "rejected"):
        rec = _base_experiment()
        rec.status = terminal
        for target in ("accepted", "in_progress", "completed", "evaluated"):
            with pytest.raises(ExperimentTransitionError):
                apply_transition(rec, target=target)


def test_execution_records_observed_values():
    rec = _base_experiment()
    rec.status = "accepted"
    rec = apply_transition(
        rec,
        target="in_progress",
        adopted_change="下一篇把难度分层放到正文前三分之一",
        updated_at="t1",
    )
    assert rec.status == "in_progress"
    assert rec.execution is not None
    assert "难度分层" in rec.execution.adopted_change

    rec = apply_transition(
        rec,
        target="completed",
        followup_note_ids=["note_new_1"],
        observed_metrics=[
            {
                "metric_name": "signal_recurrence_question",
                "value": 0.5,
                "unit": "ratio",
                "observed_at": "t2",
                "source": "manual",
                "is_synthetic": False,
            }
        ],
        updated_at="t2",
    )
    assert rec.status == "completed"
    assert rec.execution.followup_note_ids == ["note_new_1"]
    assert rec.execution.observed_metrics[0].metric_name == "signal_recurrence_question"

    rec = apply_transition(
        rec,
        target="evaluated",
        conclusion="effective",
        conclusion_note="同类提问明显增多",
        updated_at="t3",
    )
    assert rec.status == "evaluated"
    assert rec.execution.conclusion == "effective"


# ─────────────────────────── 8. API ───────────────────────────

def test_experiment_api_endpoints(monkeypatch, simple_world, tmp_path):
    """API 链路：生成 → 列表 → 详情 → 审核 → 执行记录 → 结论。"""
    from fastapi.testclient import TestClient

    from app.api import routes_module_b_experiment as routes
    from app.main import app
    from app.services import module_b_experiment_store as store_mod

    ds, run, _, _ = simple_world

    # 隔离落盘目录，避免污染仓库数据
    monkeypatch.setattr(store_mod, "EXPERIMENTS_DIR", tmp_path / "module_b_experiments")
    monkeypatch.setattr(routes.store, "EXPERIMENTS_DIR", tmp_path / "module_b_experiments")

    monkeypatch.setattr(routes, "load_analysis", lambda aid: run)
    monkeypatch.setattr(routes, "load_dataset", lambda did: ds)

    exps, _ = build_experiments(run, ds, use_llm=False, mode="simulation", now="t0")
    for e in exps:
        store_mod.save_experiment(e)

    client = TestClient(app)

    r = client.get("/api/module-b-experiments", params={"analysis_id": "an_test"})
    assert r.status_code == 200
    body = r.json()
    assert body["experiment_count"] == len(exps)

    eid = exps[0].experiment_id
    r = client.get(f"/api/module-b-experiments/{eid}")
    assert r.status_code == 200
    detail = r.json()
    assert detail["experiment_id"] == eid
    # 模拟模式必须带模拟声明
    assert detail["metric_state"] == "synthetic_simulation"
    assert "不代表真实经营效果" in detail["synthetic_notice"]

    # 审核：采纳
    r = client.post(
        f"/api/module-b-experiments/{eid}/review",
        json={"action": "accept", "note": "可以试"},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "accepted"

    # 非法流转：accepted → completed（跳过 in_progress）
    r = client.post(
        f"/api/module-b-experiments/{eid}/execution",
        json={"status": "completed", "followup_note_ids": ["n9"]},
    )
    assert r.status_code == 400

    # 正常推进：in_progress → completed → evaluated
    r = client.post(
        f"/api/module-b-experiments/{eid}/execution",
        json={"status": "in_progress", "adopted_change": "开头改成分层清单"},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "in_progress"

    r = client.post(
        f"/api/module-b-experiments/{eid}/execution",
        json={
            "status": "completed",
            "followup_note_ids": ["n9"],
            "observed_metrics": [
                {
                    "metric_name": "signal_recurrence_content_request",
                    "value": 0.8,
                    "unit": "ratio",
                    "is_synthetic": False,
                }
            ],
        },
    )
    assert r.status_code == 200
    out = r.json()
    assert out["status"] == "completed"
    assert out["execution"]["followup_note_ids"] == ["n9"]
    assert out["execution"]["observed_metrics"][0]["is_synthetic"] is False

    r = client.post(
        f"/api/module-b-experiments/{eid}/execution",
        json={"status": "evaluated", "conclusion": "effective"},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "evaluated"
    assert r.json()["execution"]["conclusion"] == "effective"

    # 终态不可再流转
    r = client.post(
        f"/api/module-b-experiments/{eid}/execution",
        json={"status": "in_progress", "adopted_change": "x"},
    )
    assert r.status_code == 400


def test_experiment_api_rejects_unknown_mode(monkeypatch, simple_world):
    from fastapi.testclient import TestClient

    from app.api import routes_module_b_experiment as routes
    from app.main import app

    ds, run, _, _ = simple_world
    monkeypatch.setattr(routes, "load_analysis", lambda aid: run)
    client = TestClient(app)
    r = client.post(
        "/api/module-b-experiments/generate",
        json={"analysis_id": "an_test", "mode": "bogus"},
    )
    assert r.status_code == 400


def test_experiment_api_404_for_unknown_id():
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    assert client.get("/api/module-b-experiments/nope").status_code == 404


# ─────────────────────────── 9. Prompt ───────────────────────────

def test_experiment_prompt_has_scope_and_no_bare_braces():
    p = Path("app/prompts/module_b_experiment_prompt.txt")
    assert p.is_file()
    text = p.read_text(encoding="utf-8")
    assert "cluster_index" in text
    assert "pass_condition" in text
    # 除 JSON 示例块外不得有裸花括号（切片二踩过的坑）
    assert "{{" not in text
    assert "}}" not in text
    # 关键：整份 prompt 必须能被 LangChain 的 f-string 模板解析
    # （裸 JSON 花括号会导致 ValueError: Invalid format specifier）
    from langchain_core.prompts import ChatPromptTemplate

    tmpl = ChatPromptTemplate.from_template(text)
    assert set(tmpl.input_variables) >= {
        "cluster_block",
        "direction_hint",
        "scope_note_ids",
        "format_instructions",
    }


def test_no_new_dependencies_imported():
    src = Path("app/services/module_b_experiments.py").read_text(encoding="utf-8")
    for banned in ("import pandas", "import openpyxl", "langgraph"):
        assert banned not in src


# ─────────────────────────── 10. LIVE_LLM（真实 LLM 措辞路径）───────────────────────────

@pytest.mark.live_llm
def test_live_llm_generates_specific_wording():
    """真实 LLM：措辞必须具体到「下一篇改什么」，且不越作用域。"""
    from app.services.module_b_analysis_store import load_analysis
    from app.services.module_b_experiments import _GENERIC_PHRASES
    from app.services.own_account_store import load_dataset

    run = load_analysis("an_23bad9c5742542cf")
    if run is None:
        pytest.skip("演示分析结果不存在")
    ds = load_dataset(run.dataset_id)
    if ds is None:
        pytest.skip("演示 Dataset 不存在")

    exps, _ = build_experiments(run, ds, mode="official", now="t0", use_llm=True)
    assert exps, "LIVE 应产出实验建议"

    # 至少一条用了 LLM 措辞（而非完全回退到模板）
    templated = all("在选题与正文结构中显式回应" in e.change_plan for e in exps)
    if templated:
        # LLM 通道可能因网络/限流不可用；此时只断言程序层保证，
        # 不把外部网络抖动误判为功能失败。
        pytest.skip("LLM 通道本次不可用，全部回退到程序化模板")

    for e in exps:
        assert e.change_plan, "change_plan 不得为空"
        assert len(e.change_plan) >= 30, "change_plan 应足够具体"
        for p in _GENERIC_PHRASES:
            assert p not in e.change_plan, f"change_plan 命中泛化措辞：{p}"
        if e.scope_level == "direction":
            assert len(e.direction_ids) == 1
            # 方向级实验不得越界到其它方向
            assert e.direction_names == e.direction_names[:1]

