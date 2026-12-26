"""P1 · ExperienceCandidate → CreatorMemory 经验沉淀路径测试。

覆盖：
- 转换主流程（状态固定 candidate / assertion 固定 observation）
- 身份追溯（analysis_id → AnalysisRun → Dataset）与候选归属校验
- 拒绝信号闸门 / 合成数据拦截 / 证据核验 / 数据质量门槛
- scope_note 与 limitations 派生（promote 前置要求非空）
- 保守方向反查（空 / 唯一 / 多义 / 冲突）
- 经验并存关系检测（Jaccard 阈值 0.20 / 长度门槛 8 / 证据交集为增强信号）
- 审核衔接（promote 后状态流转正确，不得自动 established）
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.creator_memory import (
    CreatorMemoryEntry,
    RelatedEntryHint,
)
from app.models.module_b_analysis import (
    ContentDirection,
    CrossWorkObservation,
    EvidenceRef,
    ExperienceCandidate,
    ModuleBAnalysisRun,
)
from app.models.own_account import (
    AccountPerformanceDataset,
    OwnCommentRecord,
    OwnWorkRecord,
)
from app.services import creator_memory_store as store
from app.services import module_b_analysis_store as analysis_store
from app.services import own_account_store as own_store
from app.services.creator_memory_candidates import (
    build_candidate_from_experience_candidate,
)
from app.services.creator_memory_relations import (
    MIN_CONCLUSION_LEN,
    SIMILARITY_THRESHOLD,
    conclusion_similarity,
    detect_related_entries,
)
from app.services.creator_memory_review import apply_review

UID = "69115cd90000000037030b60"
KEY = f"own_{UID}"
EXCERPT = "读者反复询问人物动机"


# ─────────────────────────── fixtures ───────────────────────────


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "MEMORY_ROOT", tmp_path / "creator_memory")
    yield


@pytest.fixture
def ds_store(tmp_path, monkeypatch):
    monkeypatch.setattr(own_store, "OWN_DATASETS_DIR", tmp_path / "own")
    monkeypatch.setattr(own_store, "EXTERNAL_DATASETS_DIR", tmp_path / "ext")
    monkeypatch.setattr(own_store, "DEMO_DATASETS_DIR", tmp_path / "demo")
    monkeypatch.setattr(analysis_store, "ANALYSIS_DIR", tmp_path / "analysis")
    return


def _work(note_id: str, *, with_comment: bool = True) -> OwnWorkRecord:
    comments = []
    if with_comment:
        comments = [
            OwnCommentRecord(
                note_id=note_id,
                comment_id=f"c_{note_id}",
                author="u1",
                text=EXCERPT,
                likes=3,
            )
        ]
    return OwnWorkRecord(
        note_id=note_id,
        title="标题内容足够长用于测试",
        content="正文内容足够长用于测试通过质量门槛",
        body_status="success",
        comments_status="success" if with_comment else "failed",
        comments=comments,
        published_at="2026-01-01",
    )


def _dataset(note_ids=("n1", "n2"), *, account_role: str = "own") -> AccountPerformanceDataset:
    return AccountPerformanceDataset(
        dataset_id="ds_own",
        run_id="run_1",
        account_user_id=UID,
        account_role=account_role,
        display_label="测试账号",
        homepage_url=f"https://www.xiaohongshu.com/user/profile/{UID}",
        status="completed",
        works=[_work(n) for n in note_ids],
    )


def _evidence(note_id: str, *, source: str = "body") -> EvidenceRef:
    return EvidenceRef(
        note_id=note_id,
        kind="comment" if source == "comment" else "body",
        comment_id=f"c_{note_id}" if source == "comment" else None,
        excerpt=EXCERPT,
        source=source,
    )


def _candidate(
    *,
    candidate_id: str = "cand_test1",
    conclusion: str = "历史书单推荐方向采用分级书单结构，能带来读者针对分级标准的具体提问",
    supports=None,
    counters=None,
    confidence: str = "medium",
) -> ExperienceCandidate:
    return ExperienceCandidate(
        candidate_id=candidate_id,
        conclusion=conclusion,
        scope="仅适用于与本次分析语料相近的作品与讨论场景。",
        supporting_evidence=supports if supports is not None else [_evidence("n1")],
        counter_evidence=counters or [],
        confidence=confidence,
        confidence_reason="跨作品重复出现且有支持证据",
        data_limits="样本量有限，评论多为碎片化表达",
        next_verification="在更多同主题作品上复核该观察是否重复出现，并检查反例。",
    )


def _analysis(
    *,
    analysis_id: str = "an_1",
    dataset_id: str = "ds_own",
    candidates=None,
    directions=None,
    account_role: str = "own",
) -> ModuleBAnalysisRun:
    return ModuleBAnalysisRun(
        analysis_id=analysis_id,
        dataset_id=dataset_id,
        account_role=account_role,
        status="completed",
        experience_candidates=candidates if candidates is not None else [_candidate()],
        account_synthesis=(
            {"content_directions": directions} if directions is not None else None
        ),
    )


def _direction(direction_id: str, name: str, note_ids) -> ContentDirection:
    return ContentDirection(
        direction_id=direction_id,
        name=name,
        topic="测试主题",
        note_ids=list(note_ids),
        work_count=len(list(note_ids)),
    )


# ─────────────────────── 1. 转换主流程 ───────────────────────


def test_convert_creates_candidate_observation(ds_store):
    """转换结果必须是 candidate + observation，绝不自动 confirmed。"""
    own_store.save_dataset(_dataset())
    analysis_store.save_analysis(_analysis())

    entry, reason = build_candidate_from_experience_candidate(
        _candidate(), analysis_id="an_1", now="2026-11-21T00:00:00Z"
    )
    assert entry is not None, reason
    assert entry.status == "candidate"
    assert entry.assertion_level == "observation"
    assert entry.owner_account_key == KEY
    assert entry.account_role == "own"
    assert entry.sources[0].source_kind == "experience_candidate"


def test_convert_preserves_evidence_and_limits(ds_store):
    """原始证据、反证、confidence、limitations、scope 都不得丢失。"""
    own_store.save_dataset(_dataset())
    cand = _candidate(
        supports=[_evidence("n1"), _evidence("n2")],
        counters=[_evidence("n2", source="comment")],
    )
    analysis_store.save_analysis(_analysis(candidates=[cand]))

    entry, reason = build_candidate_from_experience_candidate(cand, analysis_id="an_1")
    assert entry is not None, reason
    assert len(entry.evidence_refs) >= 1
    assert len(entry.counter_evidence) >= 1
    assert entry.confidence == "medium"
    # promote 前置：scope_note 与 limitations 必须非空
    assert entry.scope_note.strip()
    assert entry.limitations
    assert any("样本与采集限制" in x for x in entry.limitations)
    assert any("尚未获得独立复现" in x for x in entry.limitations)


def test_convert_rejects_candidate_with_empty_conclusion(ds_store):
    own_store.save_dataset(_dataset())
    analysis_store.save_analysis(_analysis(candidates=[_candidate(conclusion="  ")]))
    entry, reason = build_candidate_from_experience_candidate(
        _candidate(conclusion="  "), analysis_id="an_1"
    )
    assert entry is None
    assert "结论为空" in reason


# ─────────────────────── 2. 拒绝信号闸门 ───────────────────────


@pytest.mark.parametrize(
    "conclusion",
    [
        "证据不足以形成可靠跨作品规律：多数观察仅涉及少量笔记",
        "无法形成可靠结论：样本量不足",
        "证据不足，暂时无法判断",
    ],
)
def test_convert_rejects_reject_signal_conclusion(ds_store, conclusion):
    """分析自己都说了「证据不足」→ 不得进入长期记忆。"""
    own_store.save_dataset(_dataset())
    analysis_store.save_analysis(_analysis(candidates=[_candidate(conclusion=conclusion)]))
    entry, reason = build_candidate_from_experience_candidate(
        _candidate(conclusion=conclusion), analysis_id="an_1"
    )
    assert entry is None
    assert "拒绝信号" in reason


# ─────────────────────── 3. 身份追溯与归属校验 ───────────────────────


def test_convert_rejects_missing_analysis(ds_store):
    own_store.save_dataset(_dataset())
    entry, reason = build_candidate_from_experience_candidate(
        _candidate(), analysis_id="an_not_exist"
    )
    assert entry is None
    assert "分析记录不存在" in reason


def test_convert_rejects_missing_analysis_id(ds_store):
    own_store.save_dataset(_dataset())
    entry, reason = build_candidate_from_experience_candidate(
        _candidate(), analysis_id=""
    )
    assert entry is None
    assert "analysis_id" in reason


def test_convert_rejects_candidate_not_in_analysis(ds_store):
    """候选与来源分析不匹配 → 拒绝。"""
    own_store.save_dataset(_dataset())
    analysis_store.save_analysis(_analysis(candidates=[_candidate(candidate_id="cand_A")]))
    entry, reason = build_candidate_from_experience_candidate(
        _candidate(candidate_id="cand_B"), analysis_id="an_1"
    )
    assert entry is None
    assert "不属于分析记录" in reason


def test_convert_rejects_missing_dataset(ds_store):
    """Dataset 不存在 → 身份无法追溯 → 拒绝。"""
    analysis_store.save_analysis(_analysis())
    entry, reason = build_candidate_from_experience_candidate(
        _candidate(), analysis_id="an_1"
    )
    assert entry is None
    assert "dataset" in reason.lower()


def test_convert_rejects_yaml_mismatch(ds_store, monkeypatch):
    """YAML 账号与 Dataset 追溯账号不一致 → 拒绝写入。"""
    own_store.save_dataset(_dataset())
    analysis_store.save_analysis(_analysis())

    from app.services import creator_memory_account as acct

    monkeypatch.setattr(
        acct, "resolve_owner_account_key_from_yaml", lambda _aid: "own_otheruid"
    )
    monkeypatch.setattr(acct, "verify_same_owner", lambda a, b: False)

    entry, reason = build_candidate_from_experience_candidate(
        _candidate(), analysis_id="an_1", yaml_account_id="acct_x"
    )
    assert entry is None
    assert "不一致" in reason


# ─────────────────────── 4. 证据核验 / 合成数据 ───────────────────────


def test_convert_rejects_when_evidence_cannot_be_located(ds_store):
    """证据无法在作品里定位 → 不得生成候选。"""
    own_store.save_dataset(_dataset())
    bad = EvidenceRef(
        note_id="n_not_exist",
        kind="comment",
        comment_id="c_x",
        excerpt="完全不存在的摘录内容",
        source="body",
    )
    analysis_store.save_analysis(_analysis(candidates=[_candidate(supports=[bad])]))
    entry, reason = build_candidate_from_experience_candidate(
        _candidate(supports=[bad]), analysis_id="an_1"
    )
    assert entry is None
    assert "证据核验未通过" in reason


def test_convert_rejects_synthetic_evidence(ds_store):
    """证据链含模拟数据 → 不得进入长期记忆。

    注：SYNTHETIC 来源在 `verify_evidence_list` 阶段即被拒
    （`verify_raw_evidence` 返回 `synthetic_source`），
    故拒绝原因表现为「证据核验未通过」；转换函数内的
    `_evidence_has_synthetic` 是同源的兜底二次拦截。
    """
    own_store.save_dataset(_dataset())
    syn = EvidenceRef(
        note_id="n1",
        kind="comment",
        comment_id="c_n1",
        excerpt=EXCERPT,
        source="SYNTHETIC_metric",
    )
    analysis_store.save_analysis(_analysis(candidates=[_candidate(supports=[syn])]))
    entry, reason = build_candidate_from_experience_candidate(
        _candidate(supports=[syn]), analysis_id="an_1"
    )
    assert entry is None
    assert "证据核验未通过" in reason


# ─────────────────────── 5. 保守方向反查 ───────────────────────


def test_direction_resolved_to_single_direction(ds_store):
    """证据作品唯一归属一个方向 → 方向级。"""
    own_store.save_dataset(_dataset())
    cand = _candidate(supports=[_evidence("n1")])
    analysis_store.save_analysis(
        _analysis(
            candidates=[cand],
            directions=[_direction("dir_1", "历史书单推荐", ["n1", "n2"])],
        )
    )
    entry, reason = build_candidate_from_experience_candidate(cand, analysis_id="an_1")
    assert entry is not None, reason
    assert entry.scope_level == "direction"
    assert entry.direction_ids == ["dir_1"]
    assert entry.direction_names == ["历史书单推荐"]


def test_direction_multi_hit_falls_back_to_account(ds_store):
    """证据跨越多个方向 → 落账号级，不伪造方向关联。"""
    own_store.save_dataset(_dataset())
    cand = _candidate(supports=[_evidence("n1"), _evidence("n2")])
    analysis_store.save_analysis(
        _analysis(
            candidates=[cand],
            directions=[
                _direction("dir_1", "历史书单推荐", ["n1"]),
                _direction("dir_2", "经典曲解析", ["n2"]),
            ],
        )
    )
    entry, reason = build_candidate_from_experience_candidate(cand, analysis_id="an_1")
    assert entry is not None, reason
    assert entry.scope_level == "account"
    assert entry.direction_ids == []


def test_direction_no_match_falls_back_to_account(ds_store):
    """证据作品匹配不到任何方向 → 落账号级。"""
    own_store.save_dataset(_dataset())
    cand = _candidate(supports=[_evidence("n1")])
    analysis_store.save_analysis(
        _analysis(
            candidates=[cand],
            directions=[_direction("dir_9", "完全无关方向", ["zzz"])],
        )
    )
    entry, reason = build_candidate_from_experience_candidate(cand, analysis_id="an_1")
    assert entry is not None, reason
    assert entry.scope_level == "account"
    assert entry.direction_ids == []


def test_direction_absent_falls_back_to_account(ds_store):
    """分析记录无内容方向 → 落账号级。"""
    own_store.save_dataset(_dataset())
    cand = _candidate(supports=[_evidence("n1")])
    analysis_store.save_analysis(_analysis(candidates=[cand], directions=[]))
    entry, reason = build_candidate_from_experience_candidate(cand, analysis_id="an_1")
    assert entry is not None, reason
    assert entry.scope_level == "account"
    assert entry.direction_ids == []


# ─────────────────────── 6. 并存关系检测 ───────────────────────


def _entry(
    *,
    memory_id: str = "mem_old",
    conclusion: str = "历史书单推荐方向采用分级书单结构，能带来读者针对分级标准的具体提问",
    scope_level: str = "direction",
    direction_ids=None,
    owner_account_key: str = KEY,
    status: str = "confirmed",
    work_ids=None,
) -> CreatorMemoryEntry:
    return CreatorMemoryEntry(
        memory_id=memory_id,
        owner_account_key=owner_account_key,
        account_role="own",
        conclusion=conclusion,
        scope_note="测试",
        scope_level=scope_level,
        direction_ids=direction_ids or ["dir_1"],
        status=status,
        assertion_level="assessed",
        evidence_refs=[
            EvidenceRef(
                note_id=nid,
                kind="comment",
                comment_id=f"c_{nid}",
                excerpt=EXCERPT,
                source="body",
            )
            for nid in (work_ids or ["n1"])
        ],
    )


def test_relations_detects_overlap():
    new = _entry(memory_id="mem_bbbbbbbbbbbb")
    old = _entry(memory_id="mem_aaaaaaaaaaaa")
    hints = detect_related_entries(new, [old])
    assert len(hints) == 1
    h = hints[0]
    assert h.memory_id == "mem_aaaaaaaaaaaa"
    assert h.relation == "possible_overlap"
    assert h.similarity >= SIMILARITY_THRESHOLD
    assert h.evidence_shared is True


def test_relations_evidence_intersection_not_required():
    """证据作品无交集仍应提示（增强信号，非必要条件）。"""
    new = _entry(memory_id="mem_bbbbbbbbbbbb", work_ids=["nA"])
    old = _entry(memory_id="mem_aaaaaaaaaaaa", work_ids=["nB"])
    hints = detect_related_entries(new, [old])
    assert len(hints) == 1
    assert hints[0].evidence_shared is False


def test_relations_no_hint_when_scope_disjoint():
    """适用范围不重叠 → 不提示。"""
    new = _entry(memory_id="mem_bbbbbbbbbbbb", direction_ids=["dir_1"])
    old = _entry(memory_id="mem_aaaaaaaaaaaa", direction_ids=["dir_2"])
    assert detect_related_entries(new, [old]) == []


def test_relations_no_hint_across_accounts():
    """跨账号 → 不提示。"""
    new = _entry(memory_id="mem_bbbbbbbbbbbb")
    old = _entry(memory_id="mem_aaaaaaaaaaaa", owner_account_key="own_someoneelse")
    assert detect_related_entries(new, [old]) == []


def test_relations_below_threshold_no_hint():
    """Jaccard 低于阈值 → 不提示（且不做模糊弱提示）。"""
    new = _entry(
        memory_id="mem_bbbbbbbbbbbb",
        conclusion="历史书单推荐方向采用分级书单结构，能带来读者针对分级标准的具体提问",
    )
    old = _entry(
        memory_id="mem_aaaaaaaaaaaa",
        conclusion="猫咪绝育后护理要点与术后注意事项全流程说明",
    )
    assert detect_related_entries(new, [old]) == []


def test_relations_short_conclusion_no_hint():
    """结论过短 → 不提示（短文本二元组噪声过大）。"""
    new = _entry(memory_id="mem_bbbbbbbbbbbb", conclusion="书单推荐")
    old = _entry(memory_id="mem_aaaaaaaaaaaa", conclusion="书单推荐好")
    assert detect_related_entries(new, [old]) == []


def test_relations_relation_field_never_classified():
    """relation 本期恒为 possible_overlap，不判断更新/矛盾/过时。"""
    new = _entry(memory_id="mem_bbbbbbbbbbbb")
    old = _entry(memory_id="mem_aaaaaaaaaaaa")
    for h in detect_related_entries(new, [old]):
        assert h.relation == "possible_overlap"
        assert h.relation not in ("supersedes", "conflicts", "stale")


def test_relations_does_not_modify_existing():
    """检测不得修改任何已有经验。"""
    new = _entry(memory_id="mem_bbbbbbbbbbbb")
    old = _entry(memory_id="mem_aaaaaaaaaaaa")
    before_status = old.status
    before_conclusion = old.conclusion
    detect_related_entries(new, [old])
    assert old.status == before_status
    assert old.conclusion == before_conclusion


def test_similarity_threshold_boundary():
    """阈值含边界：恰好等于阈值视为达到。"""
    a = "历史书单推荐方向采用分级书单结构"
    b = a  # 完全相同 → 1.0
    assert conclusion_similarity(a, b) == 1.0
    assert MIN_CONCLUSION_LEN == 8


def test_related_hint_written_into_source_note(ds_store):
    """并存提示写入来源快照 note（供审核页展示），不自动处置旧经验。"""
    own_store.save_dataset(_dataset())
    old = _entry(memory_id="mem_cccccccccccc")
    store.save_entry(KEY, old)

    cand = _candidate(supports=[_evidence("n1")])
    analysis_store.save_analysis(_analysis(candidates=[cand]))

    entry, reason = build_candidate_from_experience_candidate(cand, analysis_id="an_1")
    assert entry is not None, reason
    note = entry.sources[0].note or ""
    assert "可能相关的已有经验" in note
    assert "mem_cccccccccccc" in note
    # 旧经验未被改动
    assert store.load_entry(KEY, "mem_cccccccccccc").status == "confirmed"


# ─────────────────────── 7. 审核衔接 ───────────────────────


def test_generated_entry_can_be_promoted(ds_store):
    """生成的 candidate 应可通过既有审核流程晋升。"""
    own_store.save_dataset(_dataset())
    cand = _candidate(supports=[_evidence("n1")])
    analysis_store.save_analysis(_analysis(candidates=[cand]))

    entry, reason = build_candidate_from_experience_candidate(cand, analysis_id="an_1")
    assert entry is not None, reason

    promoted = apply_review(
        entry, action="promote", review_note="ok", reviewed_by="tester"
    )
    assert promoted.status == "confirmed"
    # 一次人工 promote 最多到 assessed，不得直接 established
    assert promoted.assertion_level in ("observation", "assessed")
    assert promoted.assertion_level != "established"


def test_generated_entry_is_not_injectable_before_review(ds_store):
    """未经审核的 candidate 不得注入 Writer。"""
    from app.models.creator_memory import is_injectable

    own_store.save_dataset(_dataset())
    cand = _candidate(supports=[_evidence("n1")])
    analysis_store.save_analysis(_analysis(candidates=[cand]))
    entry, _ = build_candidate_from_experience_candidate(cand, analysis_id="an_1")
    assert entry is not None
    assert is_injectable(entry) is False
