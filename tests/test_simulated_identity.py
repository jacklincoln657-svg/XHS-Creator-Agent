"""模拟创作者身份（account_role=simulated）单元测试。

本文件验证 Phase A 的全部硬约束：

1. `own` 命名空间规则**完全不变**（24 位十六进制 + `own_` 前缀）。
2. `sim_` 命名空间独立存在，格式受控、无前缀重复。
3. **前缀 ↔ 角色交叉校验**：own 键不得写 simulated 角色，反之亦然。
4. **跨身份隔离**：sim 读不到 own，own 读不到 sim。
5. 身份解析：`check_dataset_identity` 的 simulated 独立分支。
6. 候选追溯：Experiment → AnalysisRun → Dataset 全链路支持 simulated。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.creator_memory import CreatorMemoryEntry, MemorySource
from app.models.module_b_analysis import EvidenceRef
from app.models.module_b_experiment import CreationExperiment, ExperimentExecution
from app.models.own_account import (
    AccountPerformanceDataset,
    OwnCommentRecord,
    OwnWorkRecord,
    SimulatedCreatorIdentity,
)
from app.services import creator_memory_store as store
from app.services.creator_memory_account import (
    check_dataset_identity,
    list_bound_accounts,
    resolve_owner_account_key_from_yaml,
)
from app.services.creator_memory_candidates import (
    build_candidate_from_creator,
    build_candidate_from_experiment,
    trace_experiment_owner_key,
)

OWN_UID = "69115cd90000000037030b60"
OWN_KEY = f"own_{OWN_UID}"

PROTO_UID = "5bc28ec73acde70001f24905"
SIM_UID = "sim_history_creator_001"
SIM_KEY = SIM_UID


# ─────────────────────────── fixtures ───────────────────────────


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "MEMORY_ROOT", tmp_path / "creator_memory")
    yield


@pytest.fixture
def ds_store(tmp_path, monkeypatch):
    from app.services import module_b_analysis_store as analysis_store
    from app.services import own_account_store as own_store

    monkeypatch.setattr(own_store, "OWN_DATASETS_DIR", tmp_path / "own")
    monkeypatch.setattr(own_store, "EXTERNAL_DATASETS_DIR", tmp_path / "ext")
    monkeypatch.setattr(own_store, "DEMO_DATASETS_DIR", tmp_path / "demo")
    monkeypatch.setattr(own_store, "SIMULATED_DATASETS_DIR", tmp_path / "sim")
    monkeypatch.setattr(analysis_store, "ANALYSIS_DIR", tmp_path / "analysis")

    class Writer:
        @staticmethod
        def dataset(ds) -> None:
            own_store.save_dataset(ds)

        @staticmethod
        def analysis(run) -> None:
            analysis_store.save_analysis(run)

    return Writer


def _sim_dataset(
    *,
    account_user_id: str = SIM_UID,
    homepage_uid: str = PROTO_UID,
    with_identity: bool = True,
    identity_uid: str = SIM_UID,
    identity_src_uid: str = PROTO_UID,
) -> AccountPerformanceDataset:
    sim_identity = None
    if with_identity:
        sim_identity = SimulatedCreatorIdentity(
            sim_creator_id="history_creator_001",
            display_name="ruc猫猫",
            source_platform_user_id=identity_src_uid,
            source_homepage_url=f"https://www.xiaohongshu.com/user/profile/{identity_src_uid}",
            account_user_id=identity_uid,
        )
    return AccountPerformanceDataset(
        dataset_id="simds_x",
        run_id="run_x",
        account_user_id=account_user_id,
        account_role="simulated",
        display_label="模拟创作者语料",
        homepage_url=f"https://www.xiaohongshu.com/user/profile/{homepage_uid}",
        status="completed",
        works=[
            OwnWorkRecord(
                note_id="n1",
                title="历史书单推荐",
                content="这是用于验证证据定位的正文内容，长度足够",
                body_status="success",
                comments_status="success",
                comments=[
                    OwnCommentRecord(
                        note_id="n1",
                        comment_id="c_n1",
                        author="reader1",
                        text="想问通史该从哪本读起",
                        likes=5,
                    )
                ],
            )
        ],
        simulated_identity=sim_identity,
    )


# ─────────────────── 1. own 命名空间规则未变 ───────────────────


class TestOwnNamespaceUnchanged:
    def test_own_key_still_requires_24_hex(self):
        assert store.build_owner_account_key(OWN_UID, "own") == OWN_KEY
        assert store.build_owner_account_key("69115cd9", "own") == ""
        assert store.build_owner_account_key("", "own") == ""
        # own 分支沿用既有行为：UID 先小写化再校验（行为未改动）
        assert store.build_owner_account_key(OWN_UID.upper(), "own") == OWN_KEY
        assert store.build_owner_account_key("69115CD90000000037030B60", "own") == OWN_KEY

    def test_own_key_rejects_non_own_roles(self):
        for role in ("demo_account", "external_public", "", "simulated"):
            # simulated 只接受 sim_* 形式；24 hex 不是 sim 形式
            assert store.build_owner_account_key(OWN_UID, role) == ""

    def test_own_key_validation_unchanged(self):
        assert store.is_valid_owner_account_key(OWN_KEY)
        assert not store.is_valid_owner_account_key("own_69115cd9")
        assert not store.is_valid_owner_account_key(OWN_UID)

    def test_own_identity_check_unchanged(self):
        ds = AccountPerformanceDataset(
            dataset_id="ds_own",
            run_id="run_1",
            account_user_id=OWN_UID,
            account_role="own",
            homepage_url=f"https://www.xiaohongshu.com/user/profile/{OWN_UID}",
            status="completed",
        )
        key, reason = check_dataset_identity(ds)
        assert key == OWN_KEY
        assert reason == ""

    def test_own_identity_rejects_mismatched_homepage(self):
        ds = AccountPerformanceDataset(
            dataset_id="ds_own",
            run_id="run_1",
            account_user_id=OWN_UID,
            account_role="own",
            homepage_url=f"https://www.xiaohongshu.com/user/profile/{PROTO_UID}",
            status="completed",
        )
        key, reason = check_dataset_identity(ds)
        assert key == ""
        assert "不一致" in reason


# ─────────────────── 2. sim 命名空间 ───────────────────


class TestSimulatedKeyspace:
    def test_sim_key_generated_without_prefix_duplication(self):
        assert store.build_owner_account_key(SIM_UID, "simulated") == SIM_KEY
        # 不产生 sim_sim_* 重复前缀
        assert not SIM_KEY.startswith("sim_sim_")

    def test_sim_key_rejects_bad_formats(self):
        for bad in (
            "history_creator_001",
            "sim_",
            "sim_a",
            "sim_Bad_ID",
            "SIM_x",
            "sim_x" * 40,
        ):
            assert store.build_owner_account_key(bad, "simulated") == ""

    def test_sim_key_is_case_sensitive(self):
        """模拟键**不做大小写折叠**：必须逐字节一致，否则 YAML 与 Dataset 会脱节。"""
        assert store.build_owner_account_key("SIM_history_creator_001", "simulated") == ""
        assert store.build_owner_account_key("sim_History_Creator_001", "simulated") == ""
        assert store.build_owner_account_key(SIM_UID, "simulated") == SIM_UID

    def test_sim_key_validation(self):
        assert store.is_valid_owner_account_key(SIM_KEY)
        assert store.is_simulated_owner_key(SIM_KEY)
        assert not store.is_simulated_owner_key(OWN_KEY)

    def test_expected_role_mapping(self):
        assert store.expected_role_for_key(OWN_KEY) == "own"
        assert store.expected_role_for_key(SIM_KEY) == "simulated"
        assert store.expected_role_for_key("garbage") == ""


# ─────────────────── 3. 前缀 ↔ 角色交叉校验 ───────────────────


class TestPrefixRoleCrossCheck:
    def _entry(self, key: str, role: str) -> CreatorMemoryEntry:
        return CreatorMemoryEntry(
            memory_id="mem_aaaaaaaaaaaa",
            owner_account_key=key,
            account_user_id="x",
            account_role=role,
            conclusion="结论",
            scope_note="范围",
            limitations=["限制"],
            sources=[
                MemorySource(
                    source_kind="experiment",
                    source_id="exp_1",
                    experiment_conclusion="effective",
                )
            ],
            evidence_refs=[],
        )

    def test_sim_key_rejects_own_role(self):
        with pytest.raises(store.CreatorMemoryError):
            store.save_entry(SIM_KEY, self._entry(SIM_KEY, "own"))

    def test_own_key_rejects_simulated_role(self):
        with pytest.raises(store.CreatorMemoryError):
            store.save_entry(OWN_KEY, self._entry(OWN_KEY, "simulated"))

    def test_demo_role_still_rejected(self):
        with pytest.raises(store.CreatorMemoryError):
            store.save_entry(OWN_KEY, self._entry(OWN_KEY, "demo_account"))

    def test_matching_pair_accepted(self):
        rec = store.save_entry(SIM_KEY, self._entry(SIM_KEY, "simulated"))
        assert rec.owner_account_key == SIM_KEY


# ─────────────────── 4. 跨身份隔离 ───────────────────


class TestCrossIdentityIsolation:
    def _entry(self, key: str, role: str) -> CreatorMemoryEntry:
        return CreatorMemoryEntry(
            memory_id="mem_bbbbbbbbbbbb",
            owner_account_key=key,
            account_user_id="x",
            account_role=role,
            conclusion="只属于本身份的经验",
            scope_note="范围",
            limitations=["限制"],
            status="confirmed",
            assertion_level="assessed",
            sources=[
                MemorySource(
                    source_kind="experiment",
                    source_id="exp_1",
                    experiment_conclusion="effective",
                )
            ],
        )

    def test_sim_cannot_read_own(self):
        store.save_entry(OWN_KEY, self._entry(OWN_KEY, "own"))
        assert store.list_entries(SIM_KEY) == []
        assert store.load_entry(SIM_KEY, "mem_bbbbbbbbbbbb") is None

    def test_own_cannot_read_sim(self):
        store.save_entry(SIM_KEY, self._entry(SIM_KEY, "simulated"))
        assert store.list_entries(OWN_KEY) == []
        assert store.load_entry(OWN_KEY, "mem_bbbbbbbbbbbb") is None

    def test_entry_key_mismatch_rejected(self):
        with pytest.raises(store.CreatorMemoryError):
            store.save_entry(SIM_KEY, self._entry(OWN_KEY, "own"))

    def test_role_mismatch_on_disk_not_readable(self):
        # 手工伪造：sim 目录里放一条 account_role=own 的文件
        store.save_entry(SIM_KEY, self._entry(SIM_KEY, "simulated"))
        p = store.entry_path(SIM_KEY, "mem_bbbbbbbbbbbb")
        import json

        data = json.loads(p.read_text(encoding="utf-8"))
        data["account_role"] = "own"
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        # 三次校验拦下
        assert store.load_entry(SIM_KEY, "mem_bbbbbbbbbbbb") is None
        assert store.list_entries(SIM_KEY) == []


# ─────────────────── 5. 身份解析：simulated 独立分支 ───────────────────


class TestSimulatedDatasetIdentity:
    def test_sim_identity_resolves(self):
        key, reason = check_dataset_identity(_sim_dataset())
        assert key == SIM_KEY
        assert reason == ""

    def test_sim_requires_identity_block(self):
        key, reason = check_dataset_identity(_sim_dataset(with_identity=False))
        assert key == ""
        assert "simulated_identity" in reason

    def test_sim_identity_uid_must_match(self):
        key, reason = check_dataset_identity(_sim_dataset(identity_uid="sim_other"))
        assert key == ""
        assert "不一致" in reason

    def test_sim_source_uid_must_match_homepage(self):
        key, reason = check_dataset_identity(_sim_dataset(identity_src_uid=OWN_UID))
        assert key == ""
        assert "不一致" in reason

    def test_sim_account_user_id_must_be_sim_form(self):
        key, reason = check_dataset_identity(_sim_dataset(account_user_id="history_creator_001"))
        assert key == ""
        assert "sim_*" in reason

    def test_demo_role_still_rejected_by_identity_check(self):
        ds = AccountPerformanceDataset(
            dataset_id="ds_demo",
            run_id="run_1",
            account_user_id=PROTO_UID,
            account_role="demo_account",
            homepage_url=f"https://www.xiaohongshu.com/user/profile/{PROTO_UID}",
            status="completed",
        )
        key, reason = check_dataset_identity(ds)
        assert key == ""
        assert "只允许自有账号" in reason


# ─────────────────── 6. 候选追溯支持 simulated ───────────────────


EXCERPT = "想问通史该从哪本读起"


def _experiment(
    experiment_id: str,
    *,
    analysis_id: str,
    dataset_id: str,
    account_role: str,
    account_user_id: str,
    followups,
) -> CreationExperiment:
    return CreationExperiment(
        experiment_id=experiment_id,
        analysis_id=analysis_id,
        dataset_id=dataset_id,
        account_role=account_role,
        account_user_id=account_user_id,
        title="书单按难度分层",
        scope_level="direction",
        direction_ids=["dir_books"],
        direction_names=["书单推荐"],
        hypothesis="按难度分层能减少读者选书成本",
        change_plan="书单按兴趣培养/入门/进阶三段排布",
        pass_condition="评论里出现更多关于选书顺序的追问",
        fail_condition="评论仍集中在单本书推荐",
        supporting_evidence=[
            EvidenceRef(
                note_id="n1",
                kind="comment",
                comment_id="c_n1",
                excerpt=EXCERPT,
                source="opencli_comments",
            )
        ],
        counter_evidence=[],
        evidence_coverage=1,
        evidence_work_ids=["n1"],
        confidence="medium",
        confidence_reason="一次实验，样本有限",
        limitations=["仅一次实验，尚未独立复现"],
        metric_state="synthetic_simulation",
        status="evaluated",
        execution=ExperimentExecution(
            adopted_change="书单按三段分层",
            followup_note_ids=list(followups),
            conclusion="effective",
            conclusion_note="评论里出现了更多选书顺序类追问",
            observed_metrics=[],
            recorded_by="me",
        ),
    )


class TestSimulatedCandidateTracing:
    def _prepare(self, ds_store, *, role: str, uid: str, key: str):
        from app.models.module_b_analysis import ModuleBAnalysisRun

        if role == "simulated":
            ds = _sim_dataset(account_user_id=uid)
        else:
            ds = AccountPerformanceDataset(
                dataset_id="ds_own",
                run_id="run_1",
                account_user_id=uid,
                account_role=role,
                homepage_url=f"https://www.xiaohongshu.com/user/profile/{uid}",
                status="completed",
                works=[
                    OwnWorkRecord(
                        note_id="n1",
                        title="t-9e70",
                        content="这是用于验证证据定位的正文内容，长度足够",
                        body_status="success",
                        comments_status="success",
                        comments=[
                            OwnCommentRecord(
                                note_id="n1",
                                comment_id="c_n1",
                                author="reader1",
                                text=EXCERPT,
                                likes=5,
                            )
                        ],
                    )
                ],
            )
        ds_store.dataset(ds)
        ds_store.analysis(
            ModuleBAnalysisRun(
                analysis_id="an_sim_1",
                dataset_id=ds.dataset_id,
                account_role=role,
                status="completed",
            )
        )
        return ds

    def test_trace_returns_sim_key(self, ds_store):
        self._prepare(
            ds_store, role="simulated", uid=SIM_UID, key=SIM_KEY
        )
        exp = _experiment(
            "exp_sim_1",
            analysis_id="an_sim_1",
            dataset_id="simds_x",
            account_role="simulated",
            account_user_id=SIM_UID,
            followups=["f1"],
        )
        key, reason = trace_experiment_owner_key(exp)
        assert key == SIM_KEY, reason

    def test_candidate_from_simulated_experiment(self, ds_store):
        self._prepare(ds_store, role="simulated", uid=SIM_UID, key=SIM_KEY)
        exp = _experiment(
            "exp_sim_2",
            analysis_id="an_sim_1",
            dataset_id="simds_x",
            account_role="simulated",
            account_user_id=SIM_UID,
            followups=["f1"],
        )
        entry, reason = build_candidate_from_experiment(exp)
        assert entry is not None, reason
        assert entry.owner_account_key == SIM_KEY
        assert entry.account_role == "simulated"
        assert entry.status == "candidate"
        # 一次实验评估 → assessed（不是 established）
        assert entry.assertion_level == "assessed"
        # synthetic 表现基线必须在 limitations 里标注
        assert any("模拟数据" in lim for lim in entry.limitations)

    def test_cross_role_experiment_is_rejected(self, ds_store):
        """实验记录 simulated 但 Dataset 是 own → 拒绝。"""
        self._prepare(ds_store, role="own", uid=OWN_UID, key=OWN_KEY)
        exp = _experiment(
            "exp_sim_3",
            analysis_id="an_sim_1",
            dataset_id="ds_own",
            account_role="simulated",
            account_user_id=SIM_UID,
            followups=["f1"],
        )
        key, reason = trace_experiment_owner_key(exp)
        assert key == ""
        assert "不一致" in reason

    def test_creator_entry_role_follows_key(self):
        entry, reason = build_candidate_from_creator(
            owner_account_key=SIM_KEY,
            conclusion="模拟环境里的经验",
            scope_note="仅模拟环境",
            creator_rationale="依据模拟语料的评论归纳",
        )
        assert entry is not None, reason
        assert entry.account_role == "simulated"

    def test_creator_entry_own_role_unchanged(self):
        entry, reason = build_candidate_from_creator(
            owner_account_key=OWN_KEY,
            conclusion="真实账号的经验",
            scope_note="仅该账号",
            creator_rationale="依据自有语料归纳",
        )
        assert entry is not None, reason
        assert entry.account_role == "own"


# ─────────────────── 7. YAML 绑定与 UI 标记 ───────────────────


class TestYamlBindingAndUiMarker:
    def test_yaml_binding_marks_simulated(self, tmp_path, monkeypatch):
        accounts = tmp_path / "accounts"
        accounts.mkdir()
        (accounts / "sim_history_creator.yaml").write_text(
            "account_id: sim_history_creator\n"
            f"owner_account_key: {SIM_KEY}\n"
            "profile:\n  niche: 历史读书\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "app.services.creator_memory_account._accounts_dir", lambda: accounts
        )
        assert resolve_owner_account_key_from_yaml("sim_history_creator") == SIM_KEY
        rows = list_bound_accounts()
        assert len(rows) == 1
        assert rows[0]["bound"] is True
        assert rows[0]["simulated"] is True

    def test_own_yaml_binding_not_marked_simulated(self, tmp_path, monkeypatch):
        accounts = tmp_path / "accounts"
        accounts.mkdir()
        (accounts / "real.yaml").write_text(
            "account_id: real\n"
            f"owner_account_key: {OWN_KEY}\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            "app.services.creator_memory_account._accounts_dir", lambda: accounts
        )
        rows = list_bound_accounts()
        assert rows[0]["bound"] is True
        assert rows[0]["simulated"] is False

    def test_example_yaml_shadowed_by_formal_yaml_not_listed(self, tmp_path, monkeypatch):
        accounts = tmp_path / "accounts"
        accounts.mkdir()
        content = "account_id: dragon_anime_account\nprofile:\n  niche: 龙珠\n"
        (accounts / "dragon_anime_account.example.yaml").write_text(content, encoding="utf-8")
        (accounts / "dragon_anime_account.yaml").write_text(content, encoding="utf-8")
        (accounts / "reading_account.example.yaml").write_text(
            "account_id: reading_account\nprofile:\n  niche: 读书\n", encoding="utf-8"
        )
        monkeypatch.setattr(
            "app.services.creator_memory_account._accounts_dir", lambda: accounts
        )
        rows = list_bound_accounts()
        assert [(r["account_id"], r["file"]) for r in rows] == [
            ("dragon_anime_account", "dragon_anime_account.yaml"),
            ("reading_account", "reading_account.example.yaml"),
        ]
