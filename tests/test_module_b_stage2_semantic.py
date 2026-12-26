"""Module B 阶段 2 切片二：单篇语义分析 + 账号级综合（UNIT，不调 LLM）。

覆盖：
- 单篇内容结构分析：正文证据校验、无证据不采纳、无正文不调 LLM
- 单篇评论信号分类：绑定真实评论、类型校验、低价值信号
- 内容方向综合：跨作品方向、方向必须有正文证据、单篇不算方向
- 读者需求综合：跨作品重复 vs 孤立信号、评论条数≠普遍程度、反例保留
- 账号级报告：六部分组装、缺数据不编造、性能口径正确
"""

from __future__ import annotations

import pytest

from app.models.module_b_analysis import (
    AccountSynthesis,
    CommentSignal,
    ContentDirection,
    EvidenceRef,
    ReaderNeed,
    SingleNoteCommentAnalysis,
    WorkContentStructure,
)
from app.models.own_account import (
    AccountPerformanceDataset,
    OwnCommentRecord,
    OwnWorkRecord,
)
from app.services.module_b_account_synthesis import (
    MIN_WORK_COVERAGE,
    split_needs_by_repetition,
    synthesize_content_directions,
    synthesize_reader_needs,
)
from app.services.module_b_single_semantic import (
    analyze_comment_signals,
    analyze_content_structure,
    summarize_signal_counts,
)


# ─────────────────────────── fixtures ───────────────────────────


def _work(
    note_id: str,
    body: str,
    comments: list[str] | None = None,
    *,
    body_status: str = "success",
    comments_status: str = "success",
) -> OwnWorkRecord:
    return OwnWorkRecord(
        note_id=note_id,
        title=f"标题{note_id}",
        content=body,
        body_status=body_status,  # type: ignore[arg-type]
        comments_status=comments_status,  # type: ignore[arg-type]
        comments=[
            OwnCommentRecord(
                note_id=note_id,
                comment_id=f"{note_id}_c{i}",
                text=t,
                attribution_ok=True,
                likes=1,
            )
            for i, t in enumerate(comments or [])
        ],
    )


def _single(
    note_id: str,
    *,
    topic: str = "",
    content_type: str = "opinion",
    body_evidence: list[str] | None = None,
    signals: list[tuple[str, str]] | None = None,
) -> SingleNoteCommentAnalysis:
    st = None
    if topic:
        st = WorkContentStructure(
            note_id=note_id,
            topic=topic,
            subtopic=topic + "细分",
            content_type=content_type,  # type: ignore[arg-type]
            core_viewpoint="核心观点",
            opening_approach="结论先行",
            narrative_structure="总-分-总",
            expression_style="平实",
            materials_used="史料",
            closing_approach="提问引导",
            body_evidence=[
                EvidenceRef(
                    note_id=note_id,
                    kind="body",
                    excerpt=e,
                    source="opencli_note",
                    verified=True,
                )
                for e in (body_evidence or [])
            ],
            structure_valid=True,
        )
    sigs = [
        CommentSignal(
            signal_type=t,  # type: ignore[arg-type]
            excerpt=e,
            note_id=note_id,
            verified=True,
        )
        for t, e in (signals or [])
    ]
    return SingleNoteCommentAnalysis(
        note_id=note_id,
        title=f"标题{note_id}",
        status="success",
        discussion_topic="讨论",
        agreement="共识",
        comments_used=len(sigs),
        content_structure=st,
        comment_signals=sigs,
    )


# ─────────────── 1. 单篇内容结构分析 ───────────────


class _FakeChain:
    """模拟 prompt | llm | parser 链，直接返回预设结构。"""

    def __init__(self, payload):
        self.payload = payload

    def invoke(self, _kwargs):
        return self.payload


def test_content_structure_requires_verified_body_evidence(monkeypatch):
    """没有可核验正文证据 → 不采纳结构结论。"""
    import app.services.module_b_single_semantic as sem

    out = sem._StructureLLMOut(
        topic="某个主题",
        core_viewpoint="某个观点",
        body_evidence=[
            {"note_id": "n1", "kind": "body", "excerpt": "根本不存在于正文的片段"}
        ],
    )
    monkeypatch.setattr(sem, "_invoke_chain", lambda *a, **k: out)

    w = _work("n1", "这是一段足够长的正文内容，用于测试证据校验。")
    st, rejects = analyze_content_structure(w)
    assert st is not None
    assert st.structure_valid is False
    assert st.body_evidence == []
    assert "no_verified_body_evidence" in rejects


def test_content_structure_accepted_with_valid_evidence(monkeypatch):
    """正文证据可定位 → 采纳结构结论。"""
    import app.services.module_b_single_semantic as sem

    out = sem._StructureLLMOut(
        topic="历史评析",
        subtopic="人物评价",
        content_type="opinion",
        core_viewpoint="该人物的核心作用在于平衡各方势力",
        body_evidence=[
            {"note_id": "n1", "kind": "body", "excerpt": "平衡各方势力"}
        ],
    )
    monkeypatch.setattr(sem, "_invoke_chain", lambda *a, **k: out)

    w = _work("n1", "作者认为此人最大的作用是平衡各方势力，其余皆次之。")
    st, rejects = analyze_content_structure(w)
    assert st is not None
    assert st.structure_valid is True
    assert st.topic == "历史评析"
    assert st.content_type == "opinion"
    assert len(st.body_evidence) == 1
    assert st.body_evidence[0].verified is True


def test_content_structure_accepts_text_field_name(monkeypatch):
    """LLM 用 text 而非 excerpt 承载原文片段时，证据仍应被采纳。

    字段名不统一不该导致可核验证据被丢弃。
    """
    import app.services.module_b_single_semantic as sem

    out = sem._StructureLLMOut(
        topic="讲座记录",
        core_viewpoint="作者记录了讲座经历",
        body_evidence=[
            {"note_id": "n1", "kind": "body", "text": "昨天下午顺利完成了我的讲座任务"}
        ],
    )
    monkeypatch.setattr(sem, "_invoke_chain", lambda *a, **k: out)

    w = _work("n1", "昨天下午顺利完成了我的讲座任务，来的人超出了主办方的意料。")
    st, _rejects = analyze_content_structure(w)
    assert st is not None
    assert st.structure_valid is True
    assert len(st.body_evidence) == 1
    assert "讲座任务" in st.body_evidence[0].excerpt


def test_prompt_templates_have_no_unescaped_braces():
    """prompt 里出现裸 { } 会被 LangChain 当成模板变量，导致运行时才炸。

    这类问题必须在单元测试里拦住，而不是等真实 LLM 调用才发现。
    """
    from pathlib import Path

    root = Path("app/prompts")
    files = [
        "module_b_content_structure_prompt.txt",
        "module_b_content_direction_prompt.txt",
        "module_b_reader_need_prompt.txt",
        "module_b_comment_signal_prompt.txt",
    ]
    for name in files:
        p = root / name
        assert p.exists(), f"缺少 prompt：{name}"
        text = p.read_text(encoding="utf-8")
        # 去掉已转义的 {{ }} 后，剩下的 { 必须是合法变量名
        stripped = text.replace("{{", "").replace("}}", "")
        import re

        for m in re.finditer(r"\{([^{}]*)\}", stripped):
            var = m.group(1).strip()
            assert var.isidentifier(), (
                f"{name} 含未转义的花括号（会被当作模板变量）：{{{m.group(1)}}}"
            )


def test_content_structure_prompt_vars_resolvable():
    """prompt 里声明的变量必须都能在调用时提供。"""
    from pathlib import Path
    import re

    text = Path("app/prompts/module_b_content_structure_prompt.txt").read_text(
        encoding="utf-8"
    )
    stripped = text.replace("{{", "").replace("}}", "")
    vars_ = {
        m.group(1).strip()
        for m in re.finditer(r"\{([^{}]*)\}", stripped)
        if m.group(1).strip()
    }
    assert vars_ == {"note_id", "title", "body", "format_instructions"}


def test_content_structure_no_body_returns_none(monkeypatch):
    """无正文 → 不调用 LLM，直接返回 None。"""
    import app.services.module_b_single_semantic as sem

    def _boom(*a, **k):
        raise AssertionError("无正文时不得调用 LLM")

    monkeypatch.setattr(sem, "_invoke_chain", _boom)
    w = _work("n1", "短", body_status="failed")
    st, rejects = analyze_content_structure(w)
    assert st is None
    assert "no_body" in rejects


def test_comment_signals_no_comments_returns_empty(monkeypatch):
    """无评论 → 不调用 LLM。"""
    import app.services.module_b_single_semantic as sem

    def _boom(*a, **k):
        raise AssertionError("无评论时不得调用 LLM")

    monkeypatch.setattr(sem, "_invoke_chain", _boom)
    w = _work("n1", "正文", [], comments_status="failed")
    sigs, rejects = analyze_comment_signals(w)
    assert sigs == []
    assert "no_comments" in rejects


def test_comment_signals_bind_real_comments(monkeypatch):
    """信号必须绑定真实评论；不存在的原文被拒收。"""
    import app.services.module_b_single_semantic as sem

    out = sem._SignalLLMOut(
        signals=[
            {
                "signal_type": "question",
                "excerpt": "有没有更详细的目录",
                "comment_id": "n1_c0",
                "signal_strength": "strong",
            },
            {
                "signal_type": "objection",
                "excerpt": "这条评论并不存在于原文",
                "comment_id": "n1_c1",
            },
            {
                "signal_type": "invalid_type",
                "excerpt": "太贵了",
                "comment_id": "n1_c1",
            },
        ]
    )
    monkeypatch.setattr(sem, "_invoke_chain", lambda *a, **k: out)

    w = _work("n1", "正文内容", ["有没有更详细的目录", "太贵了"])
    sigs, rejects = analyze_comment_signals(w)
    assert len(sigs) == 1
    assert sigs[0].signal_type == "question"
    assert sigs[0].verified is True
    assert len(rejects) == 2


def test_signal_counts():
    sigs = [
        CommentSignal(signal_type="question", excerpt="a"),
        CommentSignal(signal_type="question", excerpt="b"),
        CommentSignal(signal_type="agreement", excerpt="c"),
    ]
    counts = summarize_signal_counts(sigs)
    assert counts["question"] == 2
    assert counts["agreement"] == 1
    assert counts["objection"] == 0


# ─────────────── 2. 内容方向综合 ───────────────


def test_directions_require_at_least_two_works():
    """单篇作品不算方向。"""
    singles = [_single("n1", topic="历史评析", body_evidence=["正文片段"])]
    works = [_work("n1", "这是一段足够长的正文内容。")]
    dirs, diag = synthesize_content_directions(singles, works)
    assert dirs == []
    assert diag


def test_directions_accept_title_as_evidence(monkeypatch):
    """方向证据可以引用标题（标题也是作品的真实原文）。"""
    import app.services.module_b_account_synthesis as syn

    class _Out:
        directions = [
            {
                "name": "书单分享",
                "topic": "书单",
                "note_ids": ["n1", "n2"],
                "body_evidence": [
                    {"note_id": "n1", "excerpt": "第三季度最喜欢的9本书"},
                ],
            }
        ]
        insufficient_reason = ""

    monkeypatch.setattr(syn, "_invoke_chain", lambda *a, **k: _Out())

    w1 = _work("n1", "正文一内容")
    w1.title = "第三季度最喜欢的9本书"
    w2 = _work("n2", "正文二内容")
    w2.title = "十本书入门历史"
    singles = [
        _single("n1", topic="书单", body_evidence=["正文一内容"]),
        _single("n2", topic="书单", body_evidence=["正文二内容"]),
    ]
    dirs, _diag = synthesize_content_directions(singles, [w1, w2])
    assert len(dirs) == 1
    assert len(dirs[0].body_evidence) == 1
    assert dirs[0].body_evidence[0].verified is True
    assert dirs[0].body_evidence[0].excerpt == "第三季度最喜欢的9本书"


def test_directions_rejected_without_verified_body_evidence(monkeypatch):
    """方向没有可核验正文证据 → 拒收该方向。"""
    import app.services.module_b_account_synthesis as syn

    class _Out:
        directions = [
            {
                "name": "方向A",
                "topic": "主题A",
                "note_ids": ["n1", "n2"],
                "body_evidence": [{"note_id": "n1", "excerpt": "不存在的片段"}],
            }
        ]
        insufficient_reason = ""

    monkeypatch.setattr(syn, "_invoke_chain", lambda *a, **k: _Out())

    singles = [
        _single("n1", topic="主题A", body_evidence=["正文片段A"]),
        _single("n2", topic="主题A", body_evidence=["正文片段B"]),
    ]
    works = [
        _work("n1", "正文片段A 在这里出现。"),
        _work("n2", "正文片段B 在这里出现。"),
    ]
    dirs, diag = synthesize_content_directions(singles, works)
    assert dirs == []
    assert any("no_verified_body_evidence" in d for d in diag)


def test_directions_accepted_with_verified_evidence(monkeypatch):
    """方向有可核验正文证据 → 采纳。"""
    import app.services.module_b_account_synthesis as syn

    class _Out:
        directions = [
            {
                "name": "历史人物评析",
                "topic": "历史人物",
                "subtopics": ["人物作用"],
                "content_types": ["opinion"],
                "note_ids": ["n1", "n2"],
                "narrative_patterns": ["结论先行"],
                "expression_traits": ["平实"],
                "body_evidence": [
                    {"note_id": "n1", "excerpt": "正文片段A"},
                    {"note_id": "n2", "excerpt": "正文片段B"},
                ],
                "uncertainties": ["样本仅两篇"],
            }
        ]
        insufficient_reason = ""

    monkeypatch.setattr(syn, "_invoke_chain", lambda *a, **k: _Out())

    singles = [
        _single("n1", topic="历史人物", body_evidence=["正文片段A"]),
        _single("n2", topic="历史人物", body_evidence=["正文片段B"]),
    ]
    works = [
        _work("n1", "正文片段A 在这里出现。"),
        _work("n2", "正文片段B 在这里出现。"),
    ]
    dirs, _diag = synthesize_content_directions(singles, works)
    assert len(dirs) == 1
    d = dirs[0]
    assert d.name == "历史人物评析"
    assert d.work_count == 2
    assert set(d.note_ids) == {"n1", "n2"}
    assert len(d.body_evidence) == 2
    assert all(e.verified for e in d.body_evidence)


# ─────────────── 3. 跨作品读者需求综合 ───────────────


def test_needs_split_repeated_vs_isolated():
    repeated = ReaderNeed(
        need_id="n1", description="想看后续", work_coverage=3, repeated_across_works=True
    )
    isolated = ReaderNeed(
        need_id="n2", description="只在这一篇", work_coverage=1, repeated_across_works=False
    )
    rep, iso = split_needs_by_repetition([repeated, isolated])
    assert len(rep) == 1
    assert len(iso) == 1
    assert rep[0].need_id == "n1"


def test_need_confidence_lowers_with_counter_evidence():
    from app.services.module_b_account_synthesis import _need_confidence

    conf, reason = _need_confidence(
        work_coverage=3, support_count=5, has_counter=True
    )
    assert conf == "low"
    assert "反例" in reason

    conf2, reason2 = _need_confidence(
        work_coverage=3, support_count=5, has_counter=False
    )
    assert conf2 == "medium"
    assert "未经更多样本复核" in reason2

    conf3, reason3 = _need_confidence(
        work_coverage=1, support_count=30, has_counter=False
    )
    assert conf3 == "low"
    assert "孤立信号" in reason3


def test_needs_support_count_is_not_coverage():
    """评论条数不能替代作品覆盖度。"""
    from app.services.module_b_account_synthesis import _need_confidence

    # 30 条评论但只来自 1 篇 → low，且原因里点明作品数
    conf, reason = _need_confidence(
        work_coverage=1, support_count=30, has_counter=False
    )
    assert conf == "low"
    assert "1 篇作品" in reason
    assert "30 条评论" in reason


def test_min_work_coverage_is_two():
    assert MIN_WORK_COVERAGE == 2


def test_reader_needs_no_signals_returns_empty(monkeypatch):
    """没有信号 → 不调用 LLM，直接返回空。"""
    import app.services.module_b_account_synthesis as syn

    def _boom(*a, **k):
        raise AssertionError("无信号时不得调用 LLM")

    monkeypatch.setattr(syn, "build_llm", _boom)
    singles = [_single("n1", topic="t")]
    works = [_work("n1", "正文内容")]
    needs, diag = synthesize_reader_needs(singles, works)
    assert needs == []
    assert "no_signals_available" in diag


def test_reader_needs_filter_by_signal_type(monkeypatch):
    """signal_types 过滤生效。"""
    import app.services.module_b_account_synthesis as syn

    calls = {}

    class _Out:
        needs = []
        insufficient_reason = ""

    def _fake_chain(_path, _schema, payload):
        calls["block"] = payload["signals_block"]
        return _Out()

    monkeypatch.setattr(syn, "_invoke_chain", _fake_chain)
    singles = [
        _single(
            "n1",
            signals=[("agreement", "同感"), ("question", "有后续吗")],
        )
    ]
    works = [_work("n1", "正文内容", ["同感", "有后续吗"])]
    needs, _diag = synthesize_reader_needs(
        singles, works, signal_types=["question"]
    )
    assert "agreement" not in calls["block"]
    assert "question" in calls["block"]


def test_reader_needs_reject_unknown_signal_ids(monkeypatch):
    """LLM 引用不存在的 sig_id → 拿不到证据 → 该需求被拒收。"""
    import app.services.module_b_account_synthesis as syn

    class _Out:
        needs = [
            {
                "description": "想看后续",
                "signal_ids": ["不存在的id"],
                "counter_signal_ids": [],
            }
        ]
        insufficient_reason = ""

    monkeypatch.setattr(syn, "_invoke_chain", lambda *a, **k: _Out())
    singles = [_single("n1", signals=[("question", "有后续吗")])]
    works = [_work("n1", "正文内容", ["有后续吗"])]
    needs, diag = synthesize_reader_needs(singles, works)
    assert needs == []
    assert any("no_verified_support" in d for d in diag)


def test_reader_needs_builds_work_coverage(monkeypatch):
    """需求跨 2 篇 → repeated_across_works=True，覆盖度按作品数算。"""
    import app.services.module_b_account_synthesis as syn

    class _Out:
        needs = [
            {
                "description": "读者反复询问后续内容",
                "signal_ids": ["n1#0", "n2#0"],
                "counter_signal_ids": [],
                "signal_type": "question",
            }
        ]
        insufficient_reason = ""

    monkeypatch.setattr(syn, "_invoke_chain", lambda *a, **k: _Out())
    singles = [
        _single("n1", signals=[("question", "有后续吗")]),
        _single("n2", signals=[("question", "什么时候更")]),
    ]
    works = [
        _work("n1", "正文内容一", ["有后续吗"]),
        _work("n2", "正文内容二", ["什么时候更"]),
    ]
    needs, _diag = synthesize_reader_needs(singles, works)
    assert len(needs) == 1
    n = needs[0]
    assert n.work_coverage == 2
    assert n.repeated_across_works is True
    assert n.support_count == 2
    assert set(n.supporting_note_ids) == {"n1", "n2"}
    assert all(e.verified for e in n.supporting_evidence)


def test_reader_needs_keeps_counter_evidence(monkeypatch):
    """反例必须保留，并降低置信度。"""
    import app.services.module_b_account_synthesis as syn

    class _Out:
        needs = [
            {
                "description": "读者想看更详细的步骤",
                "signal_ids": ["n1#0", "n2#0"],
                "counter_signal_ids": ["n2#1"],
                "signal_type": "unmet_need",
            }
        ]
        insufficient_reason = ""

    monkeypatch.setattr(syn, "_invoke_chain", lambda *a, **k: _Out())
    singles = [
        _single("n1", signals=[("unmet_need", "想知道具体步骤")]),
        _single(
            "n2",
            signals=[("unmet_need", "想知道具体做法"), ("objection", "我觉得没必要写那么细")],
        ),
    ]
    works = [
        _work("n1", "正文内容一", ["想知道具体步骤"]),
        _work("n2", "正文内容二", ["想知道具体做法", "我觉得没必要写那么细"]),
    ]
    needs, _diag = synthesize_reader_needs(singles, works)
    assert len(needs) == 1
    n = needs[0]
    assert n.has_counter_evidence is True
    assert len(n.counter_evidence) == 1
    # 有反例 → 置信度不得升高
    assert n.confidence == "low"
    assert "反例" in n.confidence_reason


# ─────────────── 4. 账号级报告组装 ───────────────


def _dataset(works, role="own") -> AccountPerformanceDataset:
    return AccountPerformanceDataset(
        dataset_id="ds_t",
        run_id="r",
        account_user_id="u",
        account_role=role,  # type: ignore[arg-type]
        display_label="测试",
        homepage_url="https://www.xiaohongshu.com/user/profile/x",
        works=works,
    )


def test_account_synthesis_six_sections():
    from app.services.module_b_analysis_service import _build_account_synthesis
    from app.services.module_b_corpus_gate import evaluate_corpus_gate

    works = [
        _work("n1", "正文一内容足够长用于测试。", ["评论一"]),
        _work("n2", "正文二内容足够长用于测试。", ["评论二"]),
        _work("n3", "正文三内容足够长用于测试。", ["评论三"]),
    ]
    ds = _dataset(works)
    gate = evaluate_corpus_gate(ds)
    singles = [
        _single("n1", topic="主题一", body_evidence=["正文一内容"]),
        _single("n2", topic="主题二", body_evidence=["正文二内容"]),
        _single("n3", topic="主题一", body_evidence=["正文三内容"]),
    ]
    dirs = [
        ContentDirection(
            direction_id="d1", name="方向一", topic="主题一", note_ids=["n1", "n3"],
            work_count=2,
        )
    ]
    needs = [
        ReaderNeed(
            need_id="nd1", description="想看后续", signal_type="question",
            work_coverage=2, repeated_across_works=True, support_count=2,
        ),
        ReaderNeed(
            need_id="nd2", description="只在这一篇", signal_type="question",
            work_coverage=1, repeated_across_works=False, support_count=1,
        ),
        ReaderNeed(
            need_id="nd3", description="读者有异议", signal_type="objection",
            work_coverage=2, repeated_across_works=True, has_counter_evidence=True,
        ),
    ]

    syn = _build_account_synthesis(
        ds=ds, works=works, singles=singles, directions=dirs, needs=needs,
        gate=gate, account_role="own",
    )
    assert isinstance(syn, AccountSynthesis)
    # 1. 覆盖情况
    assert syn.coverage["works_analyzed"] == 3
    assert syn.coverage["comments_attributed"] == 3
    assert syn.coverage["distinct_directions"] == 1
    assert syn.coverage["repeated_needs"] == 2
    assert syn.coverage["isolated_signals"] == 1
    # 2. 内容结构
    assert len(syn.content_directions) == 1
    # 3. 共鸣
    assert all(n.signal_type == "agreement" for n in syn.resonance)
    # 4. 重复需求
    assert all(n.repeated_across_works for n in syn.repeated_needs)
    # 5. 争议
    assert any(n.has_counter_evidence for n in syn.disputes)
    # 6. 表现
    assert syn.performance_state == "not_applicable"
    assert "无后台导出指标" in syn.performance_note
    # 限制说明含孤立信号提示
    assert any("孤立" in x for x in syn.limitations)


def test_account_synthesis_demo_account_limits():
    from app.services.module_b_analysis_service import _build_account_synthesis
    from app.services.module_b_corpus_gate import evaluate_corpus_gate

    works = [_work("n1", "正文一足够长。", ["评论一"])]
    ds = _dataset(works, role="demo_account")
    gate = evaluate_corpus_gate(ds)
    syn = _build_account_synthesis(
        ds=ds, works=works, singles=[], directions=[], needs=[],
        gate=gate, account_role="demo_account",
    )
    assert any("演示账号" in x for x in syn.limitations)


def test_account_synthesis_synthetic_performance_note():
    """演示账号有 synthetic 指标 → 性能章节说明不可用于真实结论。"""
    from app.models.own_account import SourcedMetric
    from app.services.module_b_analysis_service import _build_account_synthesis
    from app.services.module_b_corpus_gate import evaluate_corpus_gate

    works = [_work("n1", "正文一足够长。", ["评论一"])]
    for w in works:
        w.metrics = [
            SourcedMetric(
                name="views", value=100, source="SYNTHETIC",
                presence="present", metric_class="synthetic",
            )
        ]
    ds = _dataset(works, role="demo_account")
    gate = evaluate_corpus_gate(ds)
    syn = _build_account_synthesis(
        ds=ds, works=works, singles=[], directions=[], needs=[],
        gate=gate, account_role="demo_account",
    )
    assert syn.performance_state == "blocked_by_synthetic"
    assert "模拟指标" in syn.performance_note


def test_account_synthesis_thin_sample_flagged():
    """样本不足 → 限制说明里明确写出。"""
    from app.services.module_b_analysis_service import _build_account_synthesis
    from app.services.module_b_corpus_gate import evaluate_corpus_gate

    works = [_work("n1", "正文一足够长。", ["评论一"])]
    ds = _dataset(works)
    gate = evaluate_corpus_gate(ds)
    syn = _build_account_synthesis(
        ds=ds, works=works, singles=[], directions=[], needs=[],
        gate=gate, account_role="own",
    )
    assert any("作品数仅 1 篇" in x for x in syn.limitations)
    assert syn.summary
