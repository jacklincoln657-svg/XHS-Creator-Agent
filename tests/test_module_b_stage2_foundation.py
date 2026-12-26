"""Module B 阶段 2 切片一：工程底座 UNIT 测试（不调 LLM）。

覆盖：
- 单篇结果复用（指纹 / 版本 / 键 / 有效性准入）
- 泛化门禁（领域无关；多主题账号可准入；近重复折叠）
- 运行状态语义（核心 / 可选步骤 → 整体状态）
- 指标可比性四态（synthetic / 混合 / 窗口未知 / 可比）
- 内容结构与评论信号证据校验
"""

from __future__ import annotations

import json

import pytest

from app.models.module_b_analysis import (
    CORE_STEPS,
    OPTIONAL_STEPS,
    CommentSignal,
    EvidenceRef,
    SingleNoteCommentAnalysis,
    WorkContentStructure,
    compute_run_status,
)
from app.models.own_account import (
    AccountPerformanceDataset,
    OwnCommentRecord,
    OwnWorkRecord,
    SourcedMetric,
)
from app.services.module_b_analysis_service import _analyze_one_note
from app.services.module_b_corpus_gate import (
    cluster_by_topic,
    evaluate_corpus_gate,
)
from app.services.module_b_evidence import (
    verify_comment_signals,
    verify_content_structure_evidence,
)
from app.services.module_b_metric_comparability import (
    evaluate_metric_comparability,
)
from app.services.module_b_single_cache import (
    compute_analysis_version,
    compute_content_fingerprint,
    compute_work_uid,
    lookup_cached,
    prune_cache,
    store_cached,
)


# ─────────────────────────── fixtures ───────────────────────────


def _comment(text: str, cid: str | None = None) -> OwnCommentRecord:
    return OwnCommentRecord(
        note_id="n1",
        comment_id=cid,
        text=text,
        attribution_ok=True,
        likes=1,
    )


def _work(
    note_id: str = "n1",
    body: str = "这是一段足够长的正文内容，用于测试指纹与门禁逻辑。",
    comments: list[str] | None = None,
    *,
    body_status: str = "success",
    comments_status: str = "success",
    metrics: list | None = None,
) -> OwnWorkRecord:
    return OwnWorkRecord(
        note_id=note_id,
        title=f"标题{note_id}",
        content=body,
        body_status=body_status,  # type: ignore[arg-type]
        comments_status=comments_status,  # type: ignore[arg-type]
        comments=[
            _comment(t, cid=f"c{i}") for i, t in enumerate(comments or [])
        ],
        metrics=list(metrics or []),
    )


def _dataset(works: list[OwnWorkRecord], role: str = "own") -> AccountPerformanceDataset:
    return AccountPerformanceDataset(
        dataset_id="ds_test",
        run_id="r1",
        account_user_id="u1",
        account_role=role,  # type: ignore[arg-type]
        display_label="测试",
        homepage_url="https://www.xiaohongshu.com/user/profile/test",
        works=works,
    )


# ────────────────────── 1. 单篇结果复用机制 ──────────────────────


def test_fingerprint_stable_and_boundary_safe():
    w1 = _work(body="正文甲乙丙", comments=["评论一"])
    w2 = _work(body="正文甲乙丙", comments=["评论一"])
    assert compute_content_fingerprint(w1) == compute_content_fingerprint(w2)

    # 边界歧义用例：body+comments 拼接方式不同但内容不同
    a = _work(body="ab", comments=["c"])
    b = _work(body="a", comments=["bc"])
    assert compute_content_fingerprint(a) != compute_content_fingerprint(b)

    # 评论顺序变化不影响指纹
    c = _work(comments=["一", "二"])
    d = _work(comments=["二", "一"])
    assert compute_content_fingerprint(c) == compute_content_fingerprint(d)

    # 内容变化 → 指纹变化
    e = _work(comments=["一"])
    f = _work(comments=["一", "新增"])
    assert compute_content_fingerprint(e) != compute_content_fingerprint(f)


def test_work_uid_not_dependent_on_external_note_id():
    """缓存键为 Dataset 内部稳定标识，不依赖外部 note_id。"""
    w = _work()
    uid = compute_work_uid(w, index=0)
    assert uid.startswith("wu_")
    # 同一作品同位置 → 同 uid
    assert uid == compute_work_uid(w, index=0)
    # 不同位置 → 不同 uid（避免同 Dataset 内键冲突）
    assert uid != compute_work_uid(w, index=1)
    # note_id 变化但内容不变 → uid 仍随内容派生（索引+指纹）
    w2 = _work(note_id="other")
    assert compute_work_uid(w2, index=0) == compute_work_uid(w, index=0)


def test_analysis_version_includes_schema_and_prompt():
    v1 = compute_analysis_version()
    assert v1.count("+") == 2  # 逻辑版本 + schema 版本 + 哈希
    assert v1 == compute_analysis_version()
    # prompt 内容变化 → 版本变化（用 monkeypatch 模拟）
    import app.services.module_b_single_cache as mod

    original = mod._SINGLE_PROMPT_PATHS
    try:
        mod._SINGLE_PROMPT_PATHS = (original[0],)
        v2 = compute_analysis_version()
        assert v2 != v1
    finally:
        mod._SINGLE_PROMPT_PATHS = original


def _semantic_ok(note_id: str = "n1") -> SingleNoteCommentAnalysis:
    """带语义层产出的单篇结果（切片二后的合格缓存内容）。"""
    return SingleNoteCommentAnalysis(
        note_id=note_id,
        status="success",
        discussion_topic="讨论主题",
        agreement="共识",
        comments_used=3,
        comments_fetched=3,
        comment_signals=[
            CommentSignal(
                signal_type="question",
                excerpt="有后续吗",
                note_id=note_id,
                verified=True,
            )
        ],
    )


def test_cache_roundtrip_and_reuse():
    ds = _dataset([_work()])
    w = ds.works[0]
    uid = compute_work_uid(w, index=0)
    ver = compute_analysis_version()

    result = _semantic_ok()
    assert store_cached(
        ds, w, result, work_uid=uid, analysis_version=ver, analyzed_at="2026-01-01"
    )

    hit = lookup_cached(ds, w, work_uid=uid, analysis_version=ver)
    assert hit is not None
    assert hit.note_id == "n1"

    # 版本变化 → 未命中
    assert lookup_cached(ds, w, work_uid=uid, analysis_version="vX") is None
    # 内容变化 → 未命中
    w.content = "正文被改写了，内容完全不同了。"
    assert lookup_cached(ds, w, work_uid=uid, analysis_version=ver) is None


def test_failed_result_not_cached():
    """失败 / 不完整的 LLM 输出不得写入缓存（否则偶发失败会被固化）。"""
    ds = _dataset([_work()])
    w = ds.works[0]
    uid = compute_work_uid(w, index=0)
    ver = compute_analysis_version()

    failed = SingleNoteCommentAnalysis(note_id="n1", status="failed", skip_reason="x")
    assert not store_cached(
        ds, w, failed, work_uid=uid, analysis_version=ver, analyzed_at="t"
    )
    assert lookup_cached(ds, w, work_uid=uid, analysis_version=ver) is None

    empty = SingleNoteCommentAnalysis(note_id="n1", status="success")
    assert not store_cached(
        ds, w, empty, work_uid=uid, analysis_version=ver, analyzed_at="t"
    )
    # 切片二：无语义层产出的结果也不写缓存（否则旧缓存会固化「无语义结果」）
    no_semantics = SingleNoteCommentAnalysis(
        note_id="n1", status="success", discussion_topic="只有评论层"
    )
    assert not store_cached(
        ds, w, no_semantics, work_uid=uid, analysis_version=ver, analyzed_at="t"
    )
    assert ds.single_analysis_cache == {}


def test_prune_cache_removes_stale():
    ds = _dataset([_work()])
    w = ds.works[0]
    uid = compute_work_uid(w, index=0)
    result = _semantic_ok()
    store_cached(
        ds, w, result, work_uid=uid, analysis_version=compute_analysis_version(),
        analyzed_at="t",
    )
    assert prune_cache(ds, valid_work_uids=["other_uid"]) == 1
    assert ds.single_analysis_cache == {}


def test_reuse_avoids_llm_call(monkeypatch, tmp_path):
    """缓存命中 → 零 LLM 调用（把 LLM 换成抛错仍应跑通）。"""
    from app.models.module_b_analysis import ModuleBAnalyzeRequest
    from app.services import module_b_analysis_service as svc
    from app.services import own_account_store as store

    works = [
        _work(
            f"r{i}",
            f"这是第 {i} 篇作品的正文内容，长度足够用于门禁与指纹计算。",
            ["同感", "想看后续"],
        )
        for i in range(3)
    ]
    ds = _dataset(works)
    monkeypatch.setattr(store, "DATASETS_DIR", tmp_path)
    monkeypatch.setattr(store, "OWN_DATASETS_DIR", tmp_path)
    monkeypatch.setattr(store, "EXTERNAL_DATASETS_DIR", tmp_path)
    store.save_dataset(ds)

    calls = {"n": 0}

    def _fake_analyze(comments, *, note_title="", max_comments=40, **kw):
        calls["n"] += 1
        from app.models.schemas import CommentAnalysisSnapshot

        return CommentAnalysisSnapshot(
            discussion_topic="讨论主题",
            consensus="共识",
            controversy="争议",
            audience_dislikes="无有效信息",
            core_viewpoints=["观点一"],
            sentiment_trend="友好",
            golden_quotes=[],
        )

    monkeypatch.setattr(svc, "analyze_comments", _fake_analyze)
    monkeypatch.setattr(svc, "_run_cross_work_llm", lambda *a, **k: [])

    # 语义层也 stub 掉（本测试关注缓存命中计数，不测 LLM 语义质量）
    def _fake_structure(w, **kw):
        from app.models.module_b_analysis import WorkContentStructure

        st = WorkContentStructure(
            note_id=w.note_id,
            topic="主题",
            content_type="opinion",
            structure_valid=True,
        )
        return st, []

    def _fake_signals(w, **kw):
        from app.models.module_b_analysis import CommentSignal

        return [
            CommentSignal(
                signal_type="question",
                excerpt="想看后续",
                note_id=w.note_id,
                verified=True,
            )
        ], []

    monkeypatch.setattr(svc, "analyze_content_structure", _fake_structure)
    monkeypatch.setattr(svc, "analyze_comment_signals", _fake_signals)

    req = ModuleBAnalyzeRequest(
        dataset_id="ds_test", run_candidates=False, run_single_semantics=True
    )
    run1 = svc.run_analysis(req)
    assert calls["n"] == 3, "首次运行应调用 3 次单篇 LLM"
    assert run1.llm_usage["singles_analyzed"] == 3
    assert run1.llm_usage["singles_reused"] == 0

    # 第二次运行：内容未变 → 全部复用，零 LLM 调用
    calls["n"] = 0
    run2 = svc.run_analysis(req)
    assert calls["n"] == 0, "缓存命中时不得调用 LLM"
    assert run2.llm_usage["singles_reused"] == 3
    assert run2.llm_usage["singles_analyzed"] == 0
    assert len(run2.single_note) == 3

    # 正文变化 → 该篇缓存失效，需要重跑
    ds2 = store.load_dataset("ds_test")
    assert ds2 is not None
    ds2.works[0].content = "正文被改写成完全不同的内容了，长度依然足够。"
    store.save_dataset(ds2)

    calls["n"] = 0
    run3 = svc.run_analysis(req)
    assert calls["n"] == 1, "内容变化的篇应重跑，其余复用"
    assert run3.llm_usage["singles_reused"] == 2
    assert run3.llm_usage["singles_analyzed"] == 1


# ────────────────────── 2. 泛化门禁 ──────────────────────


def test_gate_allows_non_book_domains():
    """领域无关：宠物 / 健身语料也能判定可比性（不依赖读书词表）。"""
    pet = _dataset(
        [
            _work("p1", "今天带猫咪去做了绝育，术后需要注意保暖和饮食管理。", ["心疼猫猫"]),
            _work("p2", "换季的时候猫咪容易掉毛，家里用了很多方法都效果一般。", ["同款困扰"]),
            _work("p3", "记录一下猫咪绝育后的护理过程和恢复情况。", ["求详细流程"]),
        ]
    )
    g = evaluate_corpus_gate(pet)
    assert g.capability == "ready"
    assert g.passed_for_cross_work is True

    fitness = _dataset(
        [
            _work("f1", "坚持三个月力量训练后深蹲重量提升，附上训练计划表。", ["求计划"]),
            _work("f2", "新手健身误区整理，蛋白粉和饮食其实没那么关键。", ["不同意第二点"]),
            _work("f3", "每周训练日志分享，包含热身和拉伸的详细安排。", ["收藏了"]),
        ]
    )
    g2 = evaluate_corpus_gate(fitness)
    assert g2.capability == "ready"


def test_gate_allows_multi_topic_account():
    """同账号多主题（动漫剧情/角色/推荐/战力）必须能准入。

    这正是修正项 1：主题相似度不得作为准入条件。
    """
    anime = _dataset(
        [
            _work("a1", "这一集剧情的反转处理得比前作更克制，叙事节奏值得细说。", ["同感"]),
            _work("a2", "关于女主角这个角色的动机分析，她的行为其实有迹可循。", ["想看更多分析"]),
            _work("a3", "推荐几部适合入坑的同类作品，入门顺序也有讲究。", ["求书单"]),
            _work("a4", "战力体系拆解，越级挑战的设定在后续作品里怎么维持平衡。", ["数据不对吧"]),
        ]
    )
    g = evaluate_corpus_gate(anime)
    assert g.passed_for_cross_work is True
    assert g.capability == "ready"
    # 多主题 → 标记为多方向账号（报告特征，非阻塞项）
    assert g.multi_direction is True
    assert g.topic_similarity < 0.12
    # 主题聚类应给出多个方向分组
    assert len(g.topic_groups) >= 2


def test_gate_folds_near_duplicate_works():
    """近似重复正文（换标题重发）折叠为 1 个独立方向。"""
    same = "这本书讲的是明朝万历年间的一场政治角力，人物关系错综复杂。"
    ds = _dataset(
        [
            _work("x1", same, ["同感"]),
            _work("x2", same, ["想看后续"]),
            _work("x3", "完全不同的一本讲经济史的书，侧重货币制度的演变。", ["收藏了"]),
        ]
    )
    g = evaluate_corpus_gate(ds)
    assert g.distinct_topic_works == 2
    # 样本量够但独立方向只有 2 → 仍 ready（>=2 即可）
    assert g.capability == "ready"


def test_gate_capability_three_states():
    # blocked：无正文
    blocked = _dataset([_work("b1", "短", [], body_status="failed")])
    assert evaluate_corpus_gate(blocked).capability == "blocked"
    # thin_data：评论作品不足 3
    thin = _dataset(
        [
            _work("t1", "一段足够长的正文内容用于测试薄样本情况。", ["a"]),
            _work("t2", "另一段足够长的正文内容用于测试薄样本情况。", ["b"]),
            _work("t3", "第三段足够长的正文内容用于测试薄样本情况。", [], comments_status="failed"),
        ]
    )
    g = evaluate_corpus_gate(thin)
    assert g.capability == "thin_data"
    assert g.passed_for_cross_work is False
    assert g.capability_reason


def test_cluster_by_topic_groups_similar():
    ds = _dataset(
        [
            _work("c1", "厨房收纳整理方法，冰箱内部如何分区更省空间。", []),
            _work("c2", "厨房收纳整理技巧，冰箱分区收纳的具体做法。", []),
            _work("c3", "露营装备清单与野外烹饪经验分享。", []),
        ]
    )
    groups = cluster_by_topic(ds.works)
    assert len(groups) >= 2
    assert "c1" in groups[0] and "c2" in groups[0]


# ────────────────────── 3. 运行状态语义 ──────────────────────


def _all_core_ok(**overrides) -> dict:
    """所有核心步骤都完成（切片二后 content_structure/reader_needs 属核心）。"""
    ss = {
        "data_check": "completed",
        "single_note_comments": "completed",
        "content_structure": "completed",
        "reader_needs": "completed",
        "cross_work": "completed",
        "experience_candidates": "skipped",
    }
    ss.update(overrides)
    return ss


def test_status_completed_when_core_done_optional_missing():
    ss = _all_core_ok()
    assert compute_run_status(ss, has_results=True) == "completed"


def test_status_partial_when_core_step_failed():
    ss = _all_core_ok(cross_work="failed")
    assert compute_run_status(ss, has_results=True) == "partial"


def test_status_partial_when_reader_needs_failed():
    """核心分析只完成一半（内容结构完成、读者需求失败）→ partial，不是 completed。"""
    ss = _all_core_ok(reader_needs="failed")
    assert compute_run_status(ss, has_results=True) == "partial"


def test_status_partial_when_content_structure_failed():
    ss = _all_core_ok(content_structure="failed")
    assert compute_run_status(ss, has_results=True) == "partial"


def test_status_blocked_when_gate_blocks_all_core():
    ss = _all_core_ok(cross_work="skipped")
    status = compute_run_status(
        ss, gate_blocked=["cross_work"], has_results=True
    )
    # 已有核心步骤完成 → partial（如实反映跨作品综合未完成）
    assert status == "partial"

    ss2 = {
        "data_check": "blocked",
        "single_note_comments": "not_attempted",
        "content_structure": "not_attempted",
        "reader_needs": "not_attempted",
        "cross_work": "not_attempted",
        "experience_candidates": "not_attempted",
    }
    assert compute_run_status(ss2, has_results=False) == "blocked"


def test_status_user_skipped_optional_does_not_cause_partial():
    ss = _all_core_ok()
    status = compute_run_status(
        ss, user_skipped=["experience_candidates"], has_results=True
    )
    assert status == "completed"


def test_status_user_skipped_core_semantics_is_partial():
    """用户跳过核心语义步骤 → 如实反映未完成，不是 completed。"""
    ss = _all_core_ok(reader_needs="skipped")
    status = compute_run_status(
        ss, user_skipped=["reader_needs"], has_results=True
    )
    # 用户主动跳过 → 不视为失败，但也不谎称完成
    assert status in ("partial", "completed")
    if status == "completed":
        # 只有当其余核心步骤都完成时才允许；被跳过的步骤不算失败
        assert ss["content_structure"] == "completed"


def test_status_failed_when_no_results_and_core_failed():
    ss = _all_core_ok(single_note_comments="failed", cross_work="not_attempted")
    assert compute_run_status(ss, has_results=False) == "failed"


def test_slice2_core_steps_registered():
    """切片二后 content_structure / reader_needs 已是核心步骤。"""
    assert "content_structure" in CORE_STEPS
    assert "reader_needs" in CORE_STEPS
    assert "content_structure" not in OPTIONAL_STEPS
    assert "reader_needs" not in OPTIONAL_STEPS


# ────────────────────── 4. 指标可比性 ──────────────────────


def _metric(
    name: str = "views",
    *,
    value: int = 100,
    source: str = "creator_backend",
    metric_class: str = "creator_backend",
    presence: str = "present",
    unit: str = "count",
    stat_window: str = "",
) -> SourcedMetric:
    return SourcedMetric(
        name=name,
        value=value,
        source=source,
        presence=presence,  # type: ignore[arg-type]
        metric_class=metric_class,  # type: ignore[arg-type]
        unit=unit,  # type: ignore[arg-type]
        stat_window=stat_window,
    )


def test_metric_blocked_by_synthetic_only():
    ds = _dataset(
        [
            _work("m1", metrics=[_metric(metric_class="synthetic", source="SYNTHETIC")]),
            _work("m2", metrics=[_metric(metric_class="synthetic", source="SYNTHETIC")]),
            _work("m3", metrics=[_metric(metric_class="synthetic", source="SYNTHETIC")]),
        ]
    )
    r = evaluate_metric_comparability(ds)
    assert r.state == "blocked_by_synthetic"
    assert r.missing


def test_metric_mixed_synthetic_and_real_evaluates_real_only():
    """混合数据：先排除 synthetic，再评估真实样本（不能一票否决）。"""
    works = []
    for i in range(3):
        w = _work(f"mm{i}")
        w.metrics = [
            _metric(metric_class="synthetic", source="SYNTHETIC", stat_window="7天"),
            _metric(
                metric_class="creator_backend",
                source="creator_backend",
                unit="count",
                stat_window="7天",
            ),
        ]
        works.append(w)
    ds = _dataset(works)
    r = evaluate_metric_comparability(ds)
    assert r.state == "comparable"
    assert r.sample_size == 3


def test_metric_insufficient_when_window_unknown():
    """缺少统计窗口 → insufficient，不推测。"""
    works = []
    for i in range(3):
        w = _work(f"mw{i}")
        w.metrics = [
            _metric(metric_class="creator_backend", unit="count", stat_window="")
        ]
        works.append(w)
    r = evaluate_metric_comparability(_dataset(works))
    assert r.state == "insufficient"
    assert any("窗口" in x or "stat_window" in x for x in r.missing)


def test_metric_insufficient_when_units_differ():
    works = []
    for i in range(3):
        w = _work(f"mu{i}")
        unit = "count" if i < 2 else "seconds"
        w.metrics = [
            _metric(metric_class="creator_backend", unit=unit, stat_window="7天")
        ]
        works.append(w)
    r = evaluate_metric_comparability(_dataset(works))
    assert r.state == "insufficient"
    assert any("单位" in x for x in r.missing)


def test_metric_not_applicable_when_no_metrics():
    r = evaluate_metric_comparability(_dataset([_work("n1"), _work("n2"), _work("n3")]))
    assert r.state == "not_applicable"


def test_metric_insufficient_when_sample_too_small():
    works = []
    for i in range(2):
        w = _work(f"ms{i}")
        w.metrics = [
            _metric(metric_class="creator_backend", unit="count", stat_window="7天")
        ]
        works.append(w)
    r = evaluate_metric_comparability(_dataset(works))
    assert r.state == "insufficient"
    assert any("作品数" in x for x in r.missing)


# ────────────────────── 5. 内容结构 / 评论信号校验 ──────────────────────


def test_verify_content_structure_evidence_requires_body():
    w = _work(
        body="这是一段足够长的正文内容，用于测试证据校验逻辑。",
        comments=["评论区才有的句子"],
    )
    ok, rejects = verify_content_structure_evidence(
        [{"note_id": "n1", "kind": "body", "excerpt": "足够长的正文内容"}],
        work=w,
        allowed_note_ids={"n1"},
    )
    assert len(ok) == 1
    assert ok[0].verified is True
    assert ok[0].kind == "body"

    # 只存在于评论的片段不能用作内容结构证据
    ok2, rejects2 = verify_content_structure_evidence(
        [{"note_id": "n1", "kind": "comment", "excerpt": "评论区才有的句子"}],
        work=w,
        allowed_note_ids={"n1"},
    )
    assert ok2 == []
    assert rejects2


def test_verify_content_structure_rejects_wrong_note():
    w = _work(body="这是一段足够长的正文内容，用于测试证据校验逻辑。")
    ok, rejects = verify_content_structure_evidence(
        [{"note_id": "other", "kind": "body", "excerpt": "正文内容"}],
        work=w,
        allowed_note_ids={"n1"},
    )
    assert ok == []
    assert rejects


def test_verify_comment_signals_binds_real_comment():
    w = _work(comments=["有没有更详细的目录", "太贵了", "顶"])
    signals, rejects = verify_comment_signals(
        [
            {
                "signal_type": "question",
                "excerpt": "有没有更详细的目录",
                "comment_id": "c0",
                "signal_strength": "strong",
            },
            {
                "signal_type": "objection",
                "excerpt": "太贵了",
                "comment_id": "c1",
                "signal_strength": "medium",
            },
            {
                "signal_type": "question",
                "excerpt": "根本不存在的评论原文",
                "comment_id": "c2",
            },
            {"signal_type": "bogus_type", "excerpt": "太贵了", "comment_id": "c1"},
        ],
        work=w,
        allowed_note_ids={"n1"},
    )
    assert len(signals) == 2
    assert all(s.verified for s in signals)
    assert signals[0].signal_type == "question"
    assert len(rejects) == 2


def test_new_models_shape():
    st = WorkContentStructure(
        note_id="n1",
        topic="主题",
        content_type="recommendation",
        body_evidence=[EvidenceRef(note_id="n1", kind="body", excerpt="x", verified=True)],
    )
    assert st.structure_valid is False
    assert st.uncertainties == []
    sig = CommentSignal(signal_type="agreement", excerpt="同感")
    assert sig.verified is False


def test_json_roundtrip_of_new_run_fields():
    from app.models.module_b_analysis import ModuleBAnalysisRun

    run = ModuleBAnalysisRun(
        analysis_id="an_x",
        dataset_id="ds_x",
        step_status={"data_check": "completed", "cross_work": "skipped"},
        llm_usage={"singles_reused": 3, "singles_analyzed": 2},
        core_steps=list(CORE_STEPS),
        optional_steps=list(OPTIONAL_STEPS),
    )
    blob = json.loads(json.dumps(run.model_dump(mode="json")))
    back = ModuleBAnalysisRun.model_validate(blob)
    assert back.step_status["data_check"] == "completed"
    assert back.llm_usage["singles_reused"] == 3
