"""Stage 4 · CreatorMemory 单元测试。

覆盖 4.1–4.5 全部硬约束：
- 账号键严格校验与四项身份验证
- 候选生成的身份追溯 / 证据核验 / 数据质量门槛
- 审核状态机与 established 独立性判定
- 下游注入门槛与用户主动选择
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.creator_memory import (
    CreatorMemoryEntry,
    MemorySource,
    is_injectable,
)
from app.models.module_b_analysis import EvidenceRef
from app.models.module_b_experiment import CreationExperiment, ExperimentExecution
from app.models.own_account import (
    AccountPerformanceDataset,
    OwnCommentRecord,
    OwnWorkRecord,
)
from app.services import creator_memory_store as store
from app.services import creator_memory_quality as quality
from app.services.creator_memory_account import (
    check_dataset_identity,
    parse_homepage_uid,
    resolve_owner_account_key_from_dataset,
    resolve_owner_account_key_from_yaml,
)
from app.services.creator_memory_candidates import (
    build_candidate_from_creator,
    build_candidate_from_experiment,
    trace_experiment_owner_key,
)
from app.services.creator_memory_injection import (
    build_memory_context,
    build_research_memory_context,
    format_memory_block,
    load_injectable_memories,
)
from app.services.creator_memory_review import (
    ReviewError,
    apply_review,
    check_established_eligibility,
)

UID = "69115cd90000000037030b60"
KEY = f"own_{UID}"
DEMO_UID = "5bc28ec73acde70001f24905"


# ─────────────────────────── fixtures ───────────────────────────

@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    """把 CreatorMemory 落盘隔离到 tmp_path。"""
    monkeypatch.setattr(store, "MEMORY_ROOT", tmp_path / "creator_memory")
    yield


@pytest.fixture
def ds_store(tmp_path, monkeypatch):
    """把 Dataset / Analysis 落盘隔离到 tmp_path，并提供写盘助手。"""
    from app.services import module_b_analysis_store as analysis_store
    from app.services import own_account_store as own_store

    monkeypatch.setattr(own_store, "OWN_DATASETS_DIR", tmp_path / "own")
    monkeypatch.setattr(own_store, "EXTERNAL_DATASETS_DIR", tmp_path / "ext")
    monkeypatch.setattr(own_store, "DEMO_DATASETS_DIR", tmp_path / "demo")
    monkeypatch.setattr(analysis_store, "ANALYSIS_DIR", tmp_path / "analysis")

    class Writer:
        @staticmethod
        def dataset(ds) -> None:
            own_store.save_dataset(ds)

        @staticmethod
        def analysis(run) -> None:
            analysis_store.save_analysis(run)

    return Writer


def _analysis_run(
    *,
    analysis_id: str = "an_1",
    dataset_id: str = "ds_own",
    account_role: str = "own",
):
    from app.models.module_b_analysis import ModuleBAnalysisRun

    return ModuleBAnalysisRun(
        analysis_id=analysis_id,
        dataset_id=dataset_id,
        account_role=account_role,
        status="completed",
    )


EXCERPT = "读者反复询问人物动机"


def _work(
    note_id: str,
    title: str = "标题内容足够长",
    content: str = "正文内容足够长用于测试",
    *,
    with_comment: bool = True,
) -> OwnWorkRecord:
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
        title=title,
        content=content,
        author="a",
        body_status="success",
        comments_status="success",
        comments=comments,
    )


def _dataset(
    *,
    dataset_id: str = "ds_own",
    uid: str = UID,
    role: str = "own",
    works=None,
    homepage: str | None = None,
) -> AccountPerformanceDataset:
    return AccountPerformanceDataset(
        dataset_id=dataset_id,
        run_id="run_1",
        account_user_id=uid,
        account_role=role,
        homepage_url=homepage or f"https://www.xiaohongshu.com/user/profile/{uid}",
        status="completed",
        works=works or [_work("n1"), _work("n2")],
    )


def _evidence(note_id: str = "n1", excerpt: str = EXCERPT) -> EvidenceRef:
    return EvidenceRef(
        note_id=note_id,
        kind="comment",
        comment_id=f"c_{note_id}",
        excerpt=excerpt,
        source="opencli_comments",
    )


def _experiment(
    *,
    analysis_id: str = "an_1",
    dataset_id: str = "ds_own",
    uid: str = UID,
    role: str = "own",
    status: str = "evaluated",
    conclusion: str = "effective",
    followups=None,
    direction_ids=None,
    counter=None,
) -> CreationExperiment:
    return CreationExperiment(
        experiment_id="exp_1",
        analysis_id=analysis_id,
        dataset_id=dataset_id,
        account_role=role,
        account_user_id=uid,
        title="在剧情分析中先讲人物动机",
        scope_level="direction",
        direction_ids=direction_ids if direction_ids is not None else ["dir_a"],
        direction_names=["剧情分析"],
        hypothesis="先讲人物动机能提升读者追问意愿",
        supporting_evidence=[_evidence()],
        counter_evidence=counter or [],
        evidence_coverage=2,
        evidence_work_ids=["n1", "n2"],
        confidence="medium",
        limitations=["样本量有限"],
        metric_state="content_only",
        status=status,
        execution=ExperimentExecution(
            adopted_change="把动机前置",
            followup_note_ids=list(followups if followups is not None else ["f1"]),
            conclusion=conclusion,
            observed_metrics=[],
        ),
    )


# ───────────────────── 切片 4.1：账号键 ─────────────────────

class TestOwnerAccountKey:
    def test_valid_own_id(self):
        assert store.build_owner_account_key(UID, "own") == KEY

    def test_uppercase_normalized(self):
        assert store.build_owner_account_key(UID.upper(), "own") == KEY

    @pytest.mark.parametrize("role", ["demo_account", "external_public", "", "OWN"])
    def test_non_own_roles_rejected(self, role):
        assert store.build_owner_account_key(UID, role) == ""

    @pytest.mark.parametrize("uid", ["", "u_test", "short", "69115cd90000000037030b6", "z" * 24, UID + "00"])
    def test_invalid_uid_rejected(self, uid):
        assert store.build_owner_account_key(uid, "own") == ""

    def test_no_lossy_collision(self):
        """不同原始 id 不得映射到同一目录名。"""
        a = store.build_owner_account_key("a" * 24, "own")
        b = store.build_owner_account_key("b" * 24, "own")
        assert a != b

    def test_invalid_key_paths_rejected(self):
        with pytest.raises(store.CreatorMemoryError):
            store.account_dir("own_xxx")
        with pytest.raises(store.CreatorMemoryError):
            store.account_dir("../etc")

    def test_save_entry_requires_matching_key(self):
        entry = CreatorMemoryEntry(memory_id="mem_aaaaaaaaaaaa", owner_account_key=KEY, conclusion="x")
        with pytest.raises(store.CreatorMemoryError):
            store.save_entry("own_bbbbbbbbbbbbbb", entry)

    def test_save_entry_rejects_non_own_role(self):
        entry = CreatorMemoryEntry(
            memory_id="mem_aaaaaaaaaaaa", owner_account_key=KEY,
            account_role="demo_account", conclusion="x",
        )
        with pytest.raises(store.CreatorMemoryError):
            store.save_entry(KEY, entry)

    def test_load_entry_blocks_cross_account(self):
        entry = CreatorMemoryEntry(memory_id="mem_aaaaaaaaaaaa", owner_account_key=KEY, conclusion="x")
        store.save_entry(KEY, entry)
        # 用别的账号键读不到
        assert store.load_entry("own_bbbbbbbbbbbbbb", "mem_aaaaaaaaaaaa") is None
        assert store.load_entry(KEY, "mem_aaaaaaaaaaaa") is not None


class TestDatasetIdentity:
    def test_homepage_uid_matches(self):
        assert parse_homepage_uid(f"https://www.xiaohongshu.com/user/profile/{UID}") == UID

    def test_homepage_uid_mismatch_rejected(self):
        ds = _dataset(uid=UID, homepage=f"https://www.xiaohongshu.com/user/profile/{DEMO_UID}")
        key, reason = check_dataset_identity(ds)
        assert key == ""
        assert "不一致" in reason

    def test_homepage_unparsable_rejected(self):
        ds = _dataset(homepage="https://www.xiaohongshu.com/explore/abc")
        key, reason = check_dataset_identity(ds)
        assert key == ""
        assert "无法解析" in reason

    def test_non_own_role_rejected(self):
        ds = _dataset(role="demo_account")
        key, reason = check_dataset_identity(ds)
        assert key == ""
        assert "own" in reason

    def test_yaml_binding_mismatch_rejected(self, monkeypatch, ds_store):
        ds_store.dataset(_dataset(dataset_id="ds_x"))
        # YAML 未绑定 → 拒绝
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda account_id: "",
        )
        k2, r2 = resolve_owner_account_key_from_dataset("ds_x", yaml_account_id="a")
        assert k2 == ""
        assert "未绑定" in r2

    def test_yaml_binding_match_ok(self, monkeypatch, ds_store):
        ds_store.dataset(_dataset(dataset_id="ds_x"))
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda account_id: KEY,
        )
        k, reason = resolve_owner_account_key_from_dataset("ds_x", yaml_account_id="a")
        assert k == KEY, reason

    def test_yaml_binding_conflict_rejected(self, monkeypatch, ds_store):
        ds_store.dataset(_dataset(dataset_id="ds_x"))
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda account_id: "own_bbbbbbbbbbbbbb",
        )
        k, reason = resolve_owner_account_key_from_dataset("ds_x", yaml_account_id="a")
        assert k == ""
        assert "不一致" in reason

    def test_missing_dataset_rejected(self):
        k, reason = resolve_owner_account_key_from_dataset("ds_missing")
        assert k == ""
        assert "不存在" in reason

    def test_yaml_unbound_returns_empty(self):
        assert resolve_owner_account_key_from_yaml("dragon_anime_account") == ""
        assert resolve_owner_account_key_from_yaml("") == ""
        assert resolve_owner_account_key_from_yaml("nonexistent") == ""


# ───────────────────── 切片 4.2：候选生成 ─────────────────────

class TestCandidateGeneration:
    def test_experiment_not_evaluated_rejected(self):
        exp = _experiment(status="in_progress")
        entry, reason = build_candidate_from_experiment(exp)
        assert entry is None
        assert "evaluated" in reason

    def test_non_effective_conclusion_rejected(self):
        exp = _experiment(conclusion="ineffective")
        entry, reason = build_candidate_from_experiment(exp)
        assert entry is None
        assert "effective" in reason

    def test_missing_followup_rejected(self):
        exp = _experiment(followups=[])
        exp.execution.followup_note_ids = []
        entry, reason = build_candidate_from_experiment(exp)
        assert entry is None
        assert "后续作品" in reason

    def test_broken_trace_rejected(self):
        """analysis_id 断链 → 拒绝。"""
        exp = _experiment(analysis_id="an_missing")
        entry, reason = build_candidate_from_experiment(exp)
        assert entry is None
        assert "分析记录" in reason

    def test_trace_rejects_dataset_mismatch(self, ds_store):
        ds_store.dataset(_dataset(dataset_id="ds_own"))
        ds_store.analysis(_analysis_run(dataset_id="ds_own"))
        exp = _experiment(dataset_id="ds_other")
        key, reason = trace_experiment_owner_key(exp)
        assert key == ""
        assert "不一致" in reason

    def test_trace_rejects_uid_mismatch(self, ds_store):
        ds_store.dataset(_dataset(dataset_id="ds_own"))
        ds_store.analysis(_analysis_run(dataset_id="ds_own"))
        exp = _experiment(uid=DEMO_UID)
        key, reason = trace_experiment_owner_key(exp)
        assert key == ""
        assert "account_user_id" in reason

    def test_trace_rejects_role_mismatch(self, ds_store):
        ds_store.dataset(_dataset(dataset_id="ds_own"))
        ds_store.analysis(_analysis_run(dataset_id="ds_own"))
        exp = _experiment(role="demo_account")
        key, reason = trace_experiment_owner_key(exp)
        assert key == ""
        assert "account_role" in reason

    def test_candidate_from_experiment_ok(self, ds_store):
        ds_store.dataset(_dataset(dataset_id="ds_own"))
        ds_store.analysis(_analysis_run(dataset_id="ds_own"))
        entry, reason = build_candidate_from_experiment(_experiment())
        assert entry is not None, reason
        assert entry.owner_account_key == KEY
        assert entry.account_role == "own"
        assert entry.status == "candidate"
        # 一次 effective → assessed，不得 established
        assert entry.assertion_level == "assessed"
        assert entry.sources[0].source_kind == "experiment"
        assert entry.sources[0].experiment_status == "evaluated"
        assert entry.sources[0].followup_note_ids == ["f1"]

    def test_candidate_from_demo_dataset_rejected(self, ds_store):
        ds_store.dataset(
            _dataset(dataset_id="ds_demo", uid=DEMO_UID, role="demo_account")
        )
        ds_store.analysis(_analysis_run(dataset_id="ds_demo", account_role="demo_account"))
        exp = _experiment(dataset_id="ds_demo", uid=DEMO_UID, role="demo_account")
        entry, reason = build_candidate_from_experiment(exp)
        assert entry is None
        assert "own" in reason

    def test_creator_candidate_requires_rationale(self):
        entry, reason = build_candidate_from_creator(
            owner_account_key=KEY, conclusion="经验", scope_note="范围",
        )
        assert entry is None
        assert "creator_rationale" in reason

    def test_creator_candidate_marked_as_asserted(self):
        entry, reason = build_candidate_from_creator(
            owner_account_key=KEY, conclusion="经验", scope_note="范围",
            creator_rationale="我复盘了 3 篇", now="2026-01-01T00:00:00+00:00",
        )
        assert entry is not None, reason
        assert entry.is_creator_asserted is True
        assert entry.assertion_level == "observation"
        assert entry.status == "candidate"
        assert entry.sources[0].source_kind == "creator_confirmed"

    def test_creator_candidate_invalid_key_rejected(self):
        entry, reason = build_candidate_from_creator(
            owner_account_key="own_bad", conclusion="经验", scope_note="范围",
            creator_rationale="理由",
        )
        assert entry is None
        assert "owner_account_key" in reason


# ───────────────────── 切片 4.2：数据质量门槛 ─────────────────────

class TestQualityGate:
    def test_placeholder_detected(self):
        assert quality.is_placeholder_text("t-9e70") is True
        assert quality.is_placeholder_text("body-9e70") is True
        assert quality.is_placeholder_text("真实的正文内容足够长") is False

    def test_fixture_dataset_rejected(self):
        ds = _dataset(works=[_work("n1", "t-9e70", "body-9e70")])
        ok, reason = quality.check_dataset_quality(ds)
        assert ok is False
        assert "夹具" in reason

    def test_real_dataset_ok(self):
        ds = _dataset(works=[_work("n1"), _work("n2")])
        ok, reason = quality.check_dataset_quality(ds)
        assert ok is True, reason
    def test_majority_fixture_rejected(self):
        works = [_work("a", "t-1111", "body-1111"), _work("b", "t-2222", "body-2222"), _work("c")]
        ds = _dataset(works=works)
        ok, reason = quality.check_dataset_quality(ds)
        assert ok is False
        assert "样本质量不足" in reason

    def test_placeholder_evidence_rejected(self):
        ok, reason = quality.check_evidence_quality([_evidence("n1", "body-9e70")])
        assert ok is False
        assert "占位" in reason

    def test_candidate_blocked_by_fixture_dataset(self, ds_store):
        """夹具 Dataset 即使身份合法也不得生成候选。"""
        ds_store.dataset(
            _dataset(
                dataset_id="ds_fix",
                works=[_work("n1", "t-9e70", "body-9e70")],
            )
        )
        ds_store.analysis(_analysis_run(dataset_id="ds_fix"))
        exp = _experiment(dataset_id="ds_fix")
        entry, reason = build_candidate_from_experiment(exp)
        assert entry is None
        assert "数据质量" in reason or "夹具" in reason


# ───────────────────── 切片 4.3：审核与状态机 ─────────────────────

def _entry(
    *,
    status: str = "candidate",
    assertion_level: str = "observation",
    direction_ids=None,
    counter=None,
    sources=None,
    limitations=None,
    evidence=True,
) -> CreatorMemoryEntry:
    return CreatorMemoryEntry(
        memory_id="mem_aaaaaaaaaaaa",
        owner_account_key=KEY,
        account_user_id=UID,
        account_role="own",
        conclusion="先讲人物动机能提升追问意愿",
        scope_note="仅适用于剧情分析方向",
        scope_level="direction",
        direction_ids=list(direction_ids if direction_ids is not None else ["dir_a"]),
        direction_names=["剧情分析"],
        sources=list(sources or []),
        evidence_refs=[_evidence()] if evidence else [],
        counter_evidence=list(counter or []),
        limitations=list(limitations if limitations is not None else ["样本量有限"]),
        status=status,
        assertion_level=assertion_level,
    )


def _exp_source(exp_id: str, followups, conclusion="effective", dirs=("dir_a",)) -> MemorySource:
    return MemorySource(
        source_kind="experiment",
        source_id=exp_id,
        experiment_status="evaluated",
        experiment_conclusion=conclusion,
        direction_ids=list(dirs),
        followup_note_ids=list(followups),
    )


class TestReviewStateMachine:
    def test_promote_requires_limitations(self):
        e = _entry(limitations=[])
        with pytest.raises(ReviewError):
            apply_review(e, action="promote")

    def test_promote_requires_scope_note(self):
        e = _entry()
        e.scope_note = ""
        with pytest.raises(ReviewError):
            apply_review(e, action="promote")

    def test_promote_requires_evidence(self):
        e = _entry(evidence=False)
        with pytest.raises(ReviewError):
            apply_review(e, action="promote")

    def test_promote_sets_assessed_not_established(self):
        e = _entry()
        out = apply_review(e, action="promote")
        assert out.status == "confirmed"
        assert out.assertion_level == "assessed"

    def test_creator_asserted_promote_stays_observation(self):
        e = _entry(evidence=False)
        e.is_creator_asserted = True
        e.creator_rationale = "我的判断"
        out = apply_review(e, action="promote")
        assert out.status == "confirmed"
        assert out.assertion_level == "observation"

    # --- 自述经验的审核约束：后端强制，不只靠 UI 隐藏按钮 ---

    @pytest.mark.parametrize("level", ["assessed"])
    def test_creator_asserted_cannot_bypass_via_set_assertion(self, level):
        """自述经验不得经 set_assertion 升到 assessed（绕过 promote 的限制）。

        ⚠️ 此前后端 set_assertion **不检查 is_creator_asserted**，
        所以只要绕过管理页 UI 直接调接口，就能把自述经验升到 assessed
        ⇒ 绕过了「自述 ≠ 评估结论」这条原则，且该条经验会进入正文注入。
        """
        e = _entry(evidence=False)
        e.is_creator_asserted = True
        e.creator_rationale = "我的判断"
        e.status = "confirmed"
        e.assertion_level = "observation"
        with pytest.raises(ReviewError):
            apply_review(e, action="set_assertion", assertion_level=level)
        assert e.assertion_level == "observation", "拒绝后强度不应被修改"

    def test_creator_asserted_can_keep_observation(self):
        """自述经验允许显式保持 observation（不报错）。"""
        e = _entry(evidence=False)
        e.is_creator_asserted = True
        e.status = "confirmed"
        e.assertion_level = "observation"
        out = apply_review(e, action="set_assertion", assertion_level="observation")
        assert out.assertion_level == "observation"

    def test_non_creator_asserted_set_assertion_not_blocked_by_source_guard(self):
        """非自述来源**不**被新的自述守卫拦住（既有规则照旧）。

        ⚠️ 这里的 established 仍需满足 eligibility 条件（可能抛错），
        但错误原因必须是 eligibility，而不是「自述来源」。
        """
        e = _entry()
        e.is_creator_asserted = False
        e.status = "confirmed"
        e.assertion_level = "assessed"
        try:
            out = apply_review(e, action="set_assertion", assertion_level="established")
        except ReviewError as ex:
            assert "自述" not in str(ex), f"非自述来源被自述守卫误拦：{ex}"
        else:
            assert out.assertion_level == "established"

    def test_creator_asserted_with_experiment_evidence_can_reach_established(self):
        """自述来源**积累到真实实验评估证据后**仍可升到 established。

        ⚠️ 判据是**证据基础**而非「最初来自哪里」：
          established 的既有 eligibility 已要求「≥2 个独立且已评估的实验来源」，
          能通过就说明已不再是纯自述 ⇒ 不违反原则，也不放宽既有门槛。
        """
        from app.models.creator_memory import MemorySource

        e = _entry(evidence=False)
        e.is_creator_asserted = True
        e.creator_rationale = "我的判断"
        e.scope_level = "direction"
        e.direction_ids = ["dir_plot"]
        e.sources = [
            MemorySource(
                source_kind="experiment",
                source_id="exp_1",
                experiment_status="evaluated",
                experiment_conclusion="effective",
                direction_ids=["dir_plot"],
                followup_note_ids=["f1"],
            ),
            MemorySource(
                source_kind="experiment",
                source_id="exp_2",
                experiment_status="evaluated",
                experiment_conclusion="effective",
                direction_ids=["dir_plot"],
                followup_note_ids=["f2"],
            ),
        ]
        e.status = "confirmed"
        e.assertion_level = "assessed"
        out = apply_review(e, action="set_assertion", assertion_level="established")
        assert out.assertion_level == "established"

    def test_illegal_transition_rejected(self):
        e = _entry(status="retired")
        with pytest.raises(ReviewError):
            apply_review(e, action="promote")

    def test_terminal_states(self):
        for term in ("retired", "rejected"):
            e = _entry(status=term)
            with pytest.raises(ReviewError):
                apply_review(e, action="promote")

    def test_counter_evidence_cannot_be_removed(self):
        e = _entry(counter=[_evidence("n2", "反例")])
        with pytest.raises(ReviewError):
            apply_review(e, action="promote", counter_evidence=[])

    def test_weaken_to_provisional(self):
        e = _entry(status="confirmed", assertion_level="assessed")
        out = apply_review(e, action="weaken")
        assert out.status == "provisional"


class TestEstablishedEligibility:
    def test_single_source_insufficient(self):
        e = _entry(sources=[_exp_source("exp_1", ["f1"])])
        ok, reason = check_established_eligibility(e)
        assert ok is False
        assert "≥2" in reason

    def test_same_experiment_twice_insufficient(self):
        e = _entry(sources=[_exp_source("exp_1", ["f1"]), _exp_source("exp_1", ["f2"])])
        ok, reason = check_established_eligibility(e)
        assert ok is False
        assert "≥2" in reason

    def test_identical_followups_insufficient(self):
        e = _entry(sources=[_exp_source("exp_1", ["f1", "f2"]), _exp_source("exp_2", ["f1", "f2"])])
        ok, reason = check_established_eligibility(e)
        assert ok is False
        assert "双向独立" in reason

    def test_one_sided_subset_insufficient(self):
        """A={n1,n2,n3}，B={n1,n2,n3,n4} → 双向差集不成立。"""
        e = _entry(sources=[
            _exp_source("exp_1", ["n1", "n2", "n3"]),
            _exp_source("exp_2", ["n1", "n2", "n3", "n4"]),
        ])
        ok, reason = check_established_eligibility(e)
        assert ok is False
        assert "双向独立" in reason

    def test_two_sided_difference_ok(self):
        e = _entry(sources=[
            _exp_source("exp_1", ["n1", "n2"]),
            _exp_source("exp_2", ["n2", "n3"]),
        ])
        ok, reason = check_established_eligibility(e)
        assert ok is True, reason

    def test_direction_mismatch_insufficient(self):
        e = _entry(sources=[
            _exp_source("exp_1", ["n1"], dirs=("dir_a",)),
            _exp_source("exp_2", ["n2"], dirs=("dir_b",)),
        ])
        ok, reason = check_established_eligibility(e)
        assert ok is False
        assert "交集" in reason

    def test_creator_confirmed_alone_insufficient(self):
        e = _entry(sources=[
            MemorySource(source_kind="creator_confirmed", source_id="", experiment_conclusion=""),
        ])
        ok, reason = check_established_eligibility(e)
        assert ok is False

    def test_non_effective_source_not_counted(self):
        e = _entry(sources=[
            _exp_source("exp_1", ["n1"], conclusion="ineffective"),
            _exp_source("exp_2", ["n2"]),
        ])
        ok, reason = check_established_eligibility(e)
        assert ok is False

    def test_conflicting_counter_evidence_blocks(self):
        e = _entry(
            counter=[_evidence("n1", "反例")],  # n1 在证据作品集合内
            sources=[_exp_source("exp_1", ["n1"]), _exp_source("exp_2", ["n2"])],
        )
        ok, reason = check_established_eligibility(e)
        assert ok is False
        assert "冲突" in reason

    def test_unexplainable_counter_evidence_blocks(self):
        e = _entry(
            counter=[_evidence("zzz", "无法解释的反例")],
            sources=[_exp_source("exp_1", ["n1"]), _exp_source("exp_2", ["n2"])],
        )
        ok, reason = check_established_eligibility(e)
        assert ok is False
        assert "无法解释" in reason

    def test_set_assertion_established_requires_eligibility(self):
        e = _entry(status="confirmed", assertion_level="assessed")
        with pytest.raises(ReviewError):
            apply_review(e, action="set_assertion", assertion_level="established")

    def test_set_assertion_established_ok(self):
        e = _entry(
            status="confirmed",
            assertion_level="assessed",
            sources=[_exp_source("exp_1", ["n1"]), _exp_source("exp_2", ["n2"])],
        )
        out = apply_review(e, action="set_assertion", assertion_level="established")
        assert out.assertion_level == "established"

    def test_set_assertion_requires_confirmed_status(self):
        e = _entry(
            status="candidate",
            sources=[_exp_source("exp_1", ["n1"]), _exp_source("exp_2", ["n2"])],
        )
        with pytest.raises(ReviewError):
            apply_review(e, action="set_assertion", assertion_level="established")

    def test_established_only_programmatic(self):
        """前端/请求不得直接指定 assertion_level —— store 层只有审核动作能改。"""
        e = _entry(status="confirmed", assertion_level="assessed")
        # 直接构造时 assertion_level 可被设置，但状态流转校验会拦住升级
        with pytest.raises(ReviewError):
            apply_review(e, action="set_assertion", assertion_level="established")


# ───────────────────── 切片 4.5：注入门槛 ─────────────────────

class TestInjection:
    def _confirmed(self, **kw) -> CreatorMemoryEntry:
        e = _entry(**kw)
        e.status = "confirmed"
        e.assertion_level = "assessed"
        store.save_entry(KEY, e)
        return e

    def test_is_injectable_matrix(self):
        e = _entry()
        assert is_injectable(e) is False
        e.status = "confirmed"
        e.assertion_level = "assessed"
        assert is_injectable(e) is True
        e.assertion_level = "established"
        assert is_injectable(e) is True
        e.assertion_level = "observation"
        assert is_injectable(e) is False
        e.status = "provisional"
        e.assertion_level = "assessed"
        assert is_injectable(e) is False
        for st in ("candidate", "rejected", "retired"):
            e.status = st
            assert is_injectable(e) is False

    def test_candidate_not_injected(self):
        e = _entry()
        store.save_entry(KEY, e)
        got = load_injectable_memories(KEY, topic="剧情分析 人物动机")
        assert got == []

    def test_provisional_not_injected(self):
        e = _entry()
        e.status = "provisional"
        e.assertion_level = "assessed"
        store.save_entry(KEY, e)
        got = load_injectable_memories(KEY, topic="剧情分析 人物动机")
        assert got == []

    def test_confirmed_assessed_injected(self):
        self._confirmed()
        got = load_injectable_memories(
            KEY, topic="剧情分析 人物动机", direction_ids=["dir_a"]
        )
        assert len(got) == 1

    def test_direction_level_not_injected_without_direction(self):
        """方向级经验在当前方向未知时不注入。"""
        self._confirmed()
        assert load_injectable_memories(KEY, topic="剧情分析 人物动机") == []

    def test_direction_level_requires_matching_direction(self):
        self._confirmed(direction_ids=["dir_a"])
        # 无当前方向 → 不注入
        assert load_injectable_memories(KEY, topic="剧情分析 人物动机") == []
        # 方向不匹配 → 不注入
        assert load_injectable_memories(KEY, topic="剧情分析 人物动机", direction_ids=["dir_z"]) == []
        # 方向匹配 → 注入
        assert len(load_injectable_memories(KEY, topic="剧情分析 人物动机", direction_ids=["dir_a"])) == 1

    def test_account_level_not_direction_restricted(self):
        e = _entry()
        e.scope_level = "account"
        e.direction_ids = []
        e.status = "confirmed"
        e.assertion_level = "assessed"
        store.save_entry(KEY, e)
        assert len(load_injectable_memories(KEY, topic="剧情分析 人物动机")) == 1

    def test_selected_ids_limits_loading(self):
        self._confirmed()
        e2 = _entry()
        e2.memory_id = "mem_bbbbbbbbbbbb"
        e2.conclusion = "另一条经验 人物动机"
        e2.status = "confirmed"
        e2.assertion_level = "assessed"
        store.save_entry(KEY, e2)
        got = load_injectable_memories(
            KEY,
            topic="剧情分析 人物动机",
            direction_ids=["dir_a"],
            selected_memory_ids=["mem_bbbbbbbbbbbb"],
        )
        assert len(got) == 1
        assert got[0].memory_id == "mem_bbbbbbbbbbbb"

    def test_no_topic_no_injection(self):
        self._confirmed()
        assert load_injectable_memories(KEY, topic="") == []

    def test_no_account_key_no_injection(self):
        assert load_injectable_memories("", topic="剧情分析") == []

    def test_build_memory_context_requires_opt_in(self, monkeypatch):
        self._confirmed()
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: KEY,
        )
        # 默认不开启 → 空
        assert build_memory_context("acct", research_subject="剧情分析 人物动机") == ""
        assert build_memory_context(
            "acct", use_creator_memory=False, research_subject="剧情分析 人物动机"
        ) == ""
        # 开启后注入
        ctx = build_memory_context(
            "acct",
            use_creator_memory=True,
            research_subject="剧情分析 人物动机",
            direction_ids=["dir_a"],
        )
        assert "我的创作经验" in ctx

    def test_research_context_differs_from_writer(self, monkeypatch):
        self._confirmed()
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: KEY,
        )
        w = build_memory_context(
            "acct",
            use_creator_memory=True,
            research_subject="剧情分析 人物动机",
            direction_ids=["dir_a"],
        )
        r = build_research_memory_context(
            "acct",
            use_creator_memory=True,
            research_subject="剧情分析 人物动机",
            direction_ids=["dir_a"],
        )
        assert w != r
        assert "供选题判断参考" in r
        assert "供选题判断参考" not in w

    def test_format_block_empty(self):
        assert format_memory_block([]) == ""


# ───────────────────── 切片 4.8：注入渲染的置信度与反例边界 ─────────────────────
# 覆盖本次 A/B 实验前置修正：
#   ① confidence（证据置信度）必须与 assertion_level（审核强度）分开呈现；
#   ② 反例不得重复注入，也不得因截断而丢失 —— 判断对象是**实际渲染文本**；
#   ③ 限制文本按句边界截断，不切在半句中间。


class TestRenderConfidenceAndCounter:
    """注入渲染：置信度呈现 + 反例查重。"""

    def _entry(self, **kw):
        from app.models.creator_memory import CreatorMemoryEntry, EvidenceRef

        params = dict(
            memory_id="mem_render_001",
            owner_account_key=KEY,
            account_user_id=UID,
            conclusion="某条经验",
            scope_note="适用范围",
            status="confirmed",
            assertion_level="assessed",
            confidence="medium",
            evidence_refs=[
                EvidenceRef(
                    note_id="n1",
                    kind="comment",
                    comment_id="c1",
                    excerpt="读者反复询问",
                    source="opencli_comments",
                    verified=True,
                )
            ],
        )
        params.update(kw)
        return CreatorMemoryEntry(**params)

    def test_confidence_rendered_separately_from_assertion_level(self):
        """置信度必须出现，且与审核强度是不同维度。"""
        from app.services.creator_memory_injection import format_memory_block

        out = format_memory_block([self._entry(confidence="medium")])
        assert "置信度：medium" in out
        assert "强度：assessed" in out
        # 两者不能混为一谈
        assert "置信度：assessed" not in out

    def test_confidence_unknown_not_rendered(self):
        """confidence=unknown 时不渲染该片段（避免输出无意义的 unknown）。"""
        from app.services.creator_memory_injection import format_memory_block

        out = format_memory_block([self._entry(confidence="unknown")])
        assert "置信度" not in out

    def test_counter_not_duplicated_when_limit_already_states_it(self):
        """限制文本已表达反例 → 不再重复渲染 counter_evidence。"""
        from app.services.creator_memory_injection import format_memory_block

        e = self._entry(
            limitations=["样本与采集限制：反例为对特定书作为历史读物的质疑，说明选书判断存在分歧。"],
            counter_evidence=[
                EvidenceRef(
                    note_id="n2",
                    kind="comment",
                    comment_id="c2",
                    excerpt="只能作为史学史，不能作为历史读物",
                    source="opencli_comments",
                    verified=True,
                )
            ],
        )
        out = format_memory_block([e])
        # 限制里已说明反例 → 不应再出现「反例：」独立片段
        assert out.count("反例") == 1
        assert "反例：" not in out

    def test_counter_appended_when_limit_does_not_state_it(self):
        """限制文本未表达反例 → 补出反例摘要（不丢失边界信息）。"""
        from app.services.creator_memory_injection import format_memory_block

        e = self._entry(
            limitations=["样本量有限。"],
            counter_evidence=[
                EvidenceRef(
                    note_id="n2",
                    kind="comment",
                    comment_id="c2",
                    excerpt="只能作为史学史，不能作为历史读物",
                    source="opencli_comments",
                    verified=True,
                )
            ],
        )
        out = format_memory_block([e])
        assert "反例：只能作为史学史，不能作为历史读物" in out

    def test_counter_appended_when_truncation_cuts_counter_mention(self):
        """关键词落在截断窗口外 → 必须补反例。

        这是本次修正的核心场景：判断对象是**渲染后的文本**，
        不是原始字段（原始字段含「反例」二字，但渲染时被切掉了）。
        """
        from app.services.creator_memory_injection import format_memory_block

        # 「反例」二字落在 90 字窗口之外（"样本与采集限制：" + 80 个甲 = 87 字起）
        long_limit = "样本与采集限制：" + "甲" * 80 + "；反例为读者读不下去。"
        e = self._entry(
            limitations=[long_limit],
            counter_evidence=[
                EvidenceRef(
                    note_id="n2",
                    kind="comment",
                    comment_id="c2",
                    excerpt="确实读不下去",
                    source="opencli_comments",
                    verified=True,
                )
            ],
        )
        out = format_memory_block([e])
        assert "反例：确实读不下去" in out

    def test_limit_truncated_at_sentence_boundary(self):
        """限制文本超长时按句边界截断，不切在半句中间。"""
        from app.services.creator_memory_injection import _render_limit

        # 句边界（；）在索引 68，落在 90 字窗口内 → 截断应停在这里
        text = "样本与采集限制：" + "甲" * 60 + "；该需求为读者对具体书目的难度反馈，置信度应降低。"
        out = _render_limit(text)
        # 不应超过上限
        assert len(out) <= 90
        # 截断点应在句边界上：既不超长，也不切在半句中间
        assert len(out) == text.find("；")
        # 第二个分句在窗口外，应被截掉
        assert "置信度应降低" not in out

    def test_limit_keeps_counter_sentence_when_marker_outside_window(self):
        """「反例」标记在窗口外 → 向后延伸到该句末，不得丢失反例语义。"""
        from app.services.creator_memory_injection import _render_limit

        # 句边界在 88（「；」），但「反例」标记在 89 —— 落在截断点之后
        text = "样本与采集限制：" + "甲" * 80 + "；反例为读者读不下去。"
        out = _render_limit(text, keep_markers=("反例",))
        assert "反例" in out
        # 反例所在句子被完整保留
        assert out.endswith("反例为读者读不下去")
        # 允许为保住关键句而适度超长，但不得无节制
        assert len(out) <= 120

    def test_limit_truncation_preserves_confidence_impact_tail(self):
        """实测场景：need_2cdb1c7c2e 的「置信度应降低」必须保住。

        原始 60 字截断恰好切在这句之前，导致反例如何影响置信度的信息丢失。
        """
        from app.services.creator_memory_injection import _render_limit

        text = (
            "样本与采集限制：反例显示同一本书（如《叫魂》）有读者读不下去也有读者渐入佳境，"
            "说明个体差异大；该需求为读者对具体书目的难度反馈，非统一诉求，置信度应降低。"
        )
        out = _render_limit(text, keep_markers=("反例",))
        assert "置信度应降低" in out
        assert len(out) <= 120  # 允许为保住关键句而适度延长
        # 且不应以半句结尾（不以「该需求为读者对具体」这类残句收尾）
        assert not out.endswith("该需求为读者对具体")
