"""Stage 4 · CreatorMemory 端到端闭环测试。

模拟产品价值链（用户给出的例子）：

    模块 B 发现某个账号的读者经常询问人物行为动机
      → Stage 3 提出一次实验
      → 创作者完成实验，记录后续作品与观察结果
      → Stage 4 生成 candidate
      → 人工审核 promote → confirmed + assessed
      → 下一次选题研究 / 写作时，在**正确账号 + 正确方向 + 用户明确开启**
        的前提下被正确调用

同时验证**不该发生的事**：
- 未开启开关 → 不注入
- 未绑定账号 → 不注入
- demo / external 账号 → 不能形成长期记忆
- 夹具语料 → 不能形成长期记忆
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.creator_memory import is_injectable
from app.models.module_b_analysis import EvidenceRef
from app.models.module_b_experiment import CreationExperiment, ExperimentExecution
from app.models.own_account import (
    AccountPerformanceDataset,
    OwnCommentRecord,
    OwnWorkRecord,
)
from app.services import creator_memory_store as store
from app.services import module_b_analysis_store as analysis_store
from app.services import own_account_store as own_store
from app.services.creator_memory_candidates import (
    build_candidate_from_creator,
    build_candidate_from_experiment,
)
from app.services.creator_memory_injection import (
    build_memory_context,
    build_research_memory_context,
)
from app.services.creator_memory_review import apply_review
from app.services.creator_memory_store import save_entry

UID = "69115cd90000000037030b60"
KEY = f"own_{UID}"
EXCERPT = "这个角色到底为什么这么做"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "MEMORY_ROOT", tmp_path / "creator_memory")
    monkeypatch.setattr(own_store, "OWN_DATASETS_DIR", tmp_path / "own")
    monkeypatch.setattr(own_store, "EXTERNAL_DATASETS_DIR", tmp_path / "ext")
    monkeypatch.setattr(own_store, "DEMO_DATASETS_DIR", tmp_path / "demo")
    monkeypatch.setattr(analysis_store, "ANALYSIS_DIR", tmp_path / "analysis")
    yield


def _write_dataset(ds):
    own_store.save_dataset(ds)


def _write_analysis(run):
    analysis_store.save_analysis(run)


def _work(note_id: str, title: str, content: str, comment: str) -> OwnWorkRecord:
    return OwnWorkRecord(
        note_id=note_id,
        title=title,
        content=content,
        author="me",
        body_status="success",
        comments_status="success",
        comments=[
            OwnCommentRecord(
                note_id=note_id,
                comment_id=f"c_{note_id}",
                author="reader1",
                text=comment,
                likes=5,
            )
        ],
    )


def _evidence(note_id: str, comment_id: str, excerpt: str) -> EvidenceRef:
    return EvidenceRef(
        note_id=note_id,
        kind="comment",
        comment_id=comment_id,
        excerpt=excerpt,
        source="opencli_comments",
    )


def _experiment(
    experiment_id: str,
    *,
    analysis_id: str,
    dataset_id: str = "ds_own",
    followups,
    conclusion: str = "effective",
    direction_ids=("dir_plot",),
) -> CreationExperiment:
    return CreationExperiment(
        experiment_id=experiment_id,
        analysis_id=analysis_id,
        dataset_id=dataset_id,
        account_role="own",
        account_user_id=UID,
        title="剧情分析中先讲人物动机",
        scope_level="direction",
        direction_ids=list(direction_ids),
        direction_names=["剧情分析"],
        hypothesis="先讲人物动机能提升读者追问意愿",
        change_plan="把动机前置到开头一段",
        pass_condition="评论里出现更多关于动机的问题",
        fail_condition="评论仍集中在剧情走向",
        supporting_evidence=[_evidence("n1", "c_n1", EXCERPT)],
        counter_evidence=[],
        evidence_coverage=2,
        evidence_work_ids=["n1", "n2"],
        confidence="medium",
        confidence_reason="一次实验，样本有限",
        limitations=["仅一次实验，尚未独立复现"],
        metric_state="content_only",
        status="evaluated",
        execution=ExperimentExecution(
            adopted_change="把动机前置到开头一段",
            followup_note_ids=list(followups),
            conclusion=conclusion,
            conclusion_note="评论区确实出现更多动机类提问",
            observed_metrics=[],
            recorded_by="me",
        ),
    )


def _analysis(analysis_id: str, dataset_id: str = "ds_own"):
    from app.models.module_b_analysis import ModuleBAnalysisRun

    return ModuleBAnalysisRun(
        analysis_id=analysis_id,
        dataset_id=dataset_id,
        account_role="own",
        status="completed",
    )


class TestEndToEndLoop:
    def test_full_loop_from_experiment_to_writer(self, monkeypatch):
        """完整闭环：实验 → 候选 → 审核 → 注入。"""
        # --- 1. 模块 B 分析出「读者反复询问人物动机」 ---
        _write_dataset(
            AccountPerformanceDataset(
                dataset_id="ds_own",
                run_id="run_1",
                account_user_id=UID,
                account_role="own",
                homepage_url=f"https://www.xiaohongshu.com/user/profile/{UID}",
                status="completed",
                works=[
                    _work("n1", "剧情分析：角色动机拆解", "正文内容足够长用于验证证据定位", EXCERPT),
                    _work("n2", "剧情分析：伏笔梳理", "另一段正文内容足够长用于验证", "伏笔在哪"),
                ],
            )
        )
        _write_analysis(_analysis("an_1"))

        # --- 2/3. Stage 3 实验完成并记录后续作品 ---
        exp = _experiment("exp_1", analysis_id="an_1", followups=["f1"])

        # --- 4. Stage 4 生成 candidate ---
        entry, reason = build_candidate_from_experiment(exp)
        assert entry is not None, reason
        assert entry.owner_account_key == KEY
        assert entry.status == "candidate"
        # 一次人工评估 → assessed，不是 established
        assert entry.assertion_level == "assessed"
        assert entry.sources[0].experiment_status == "evaluated"
        assert entry.sources[0].followup_note_ids == ["f1"]
        save_entry(entry.owner_account_key, entry)

        # --- 5. 人工审核 promote ---
        reviewed = apply_review(
            entry, action="promote", review_note="确认有效", reviewed_by="me"
        )
        assert reviewed.status == "confirmed"
        assert reviewed.assertion_level == "assessed"
        save_entry(reviewed.owner_account_key, reviewed)

        # --- 6. 下游调用：需用户明确开启 + 方向匹配 ---
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: KEY,
        )
        # 6a. 未开启 → 不注入
        assert build_memory_context(
            "acct", research_subject="剧情分析 人物动机", direction_ids=["dir_plot"]
        ) == ""
        # 6b. 开启 + 方向匹配 → 注入
        ctx = build_memory_context(
            "acct",
            use_creator_memory=True,
            research_subject="剧情分析 人物动机",
            direction_ids=["dir_plot"],
        )
        assert "我的创作经验" in ctx
        assert "先讲人物动机" in ctx
        # 6c. 方向不匹配 → 不注入
        assert build_memory_context(
            "acct",
            use_creator_memory=True,
            research_subject="剧情分析 人物动机",
            direction_ids=["dir_history"],
        ) == ""
        # 6d. 选题研究侧独立措辞
        rctx = build_research_memory_context(
            "acct",
            use_creator_memory=True,
            research_subject="剧情分析 人物动机",
            direction_ids=["dir_plot"],
        )
        assert "供选题判断参考" in rctx
        assert rctx != ctx

    def test_unbound_account_never_injected(self, monkeypatch):
        """未绑定账号 → 绝不注入。"""
        entry, _ = build_candidate_from_creator(
            owner_account_key=KEY,
            conclusion="某条经验",
            scope_note="适用范围",
            creator_rationale="我的判断依据",
        )
        entry.status = "confirmed"
        entry.assertion_level = "assessed"
        save_entry(KEY, entry)
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: "",
        )
        assert build_memory_context(
            "acct", use_creator_memory=True, research_subject="某条经验"
        ) == ""

    def test_provisional_shown_but_not_injected(self, monkeypatch):
        """provisional 在管理页可见，但绝不注入。"""
        from app.models.creator_memory import CreatorMemoryEntry

        entry = CreatorMemoryEntry(
            memory_id="mem_aaaaaaaaaaaa",
            owner_account_key=KEY,
            account_user_id=UID,
            conclusion="某条暂定经验",
            scope_note="适用范围",
            status="provisional",
            assertion_level="assessed",
            limitations=["出现反证"],
        )
        save_entry(KEY, entry)
        # 管理页可见
        rows = store.list_entries(KEY)
        assert len(rows) == 1
        assert rows[0].status == "provisional"
        # 但不可注入
        assert is_injectable(rows[0]) is False
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: KEY,
        )
        assert build_memory_context(
            "acct", use_creator_memory=True, research_subject="某条暂定经验"
        ) == ""

    def test_demo_account_cannot_form_memory(self):
        """demo 账号不得形成长期记忆。"""
        demo_uid = "5bc28ec73acde70001f24905"
        _write_dataset(
            AccountPerformanceDataset(
                dataset_id="ds_demo",
                run_id="run_d",
                account_user_id=demo_uid,
                account_role="demo_account",
                homepage_url=f"https://www.xiaohongshu.com/user/profile/{demo_uid}",
                status="completed",
                works=[
                    _work("dn1", "读书清单", "正文足够长用于通过质量门槛", EXCERPT),
                ],
            )
        )
        _write_analysis(_analysis("an_demo", dataset_id="ds_demo"))
        exp = _experiment(
            "exp_demo",
            analysis_id="an_demo",
            dataset_id="ds_demo",
            followups=["df1"],
        )
        exp.account_role = "demo_account"
        exp.account_user_id = demo_uid
        entry, reason = build_candidate_from_experiment(exp)
        assert entry is None
        assert "own" in reason

    def test_fixture_corpus_cannot_form_memory(self):
        """夹具语料（t-xxxx / body-xxxx）不得作为真实创作经验来源。"""
        _write_dataset(
            AccountPerformanceDataset(
                dataset_id="ds_fix",
                run_id="run_f",
                account_user_id=UID,
                account_role="own",
                homepage_url=f"https://www.xiaohongshu.com/user/profile/{UID}",
                status="completed",
                works=[
                    OwnWorkRecord(
                        note_id="n1",
                        title="t-9e70",
                        content="body-9e70",
                        author="a",
                    )
                ],
            )
        )
        _write_analysis(_analysis("an_fix", dataset_id="ds_fix"))
        exp = _experiment("exp_fix", analysis_id="an_fix", dataset_id="ds_fix", followups=["f1"])
        entry, reason = build_candidate_from_experiment(exp)
        assert entry is None
        assert "夹具" in reason or "质量" in reason

    def test_two_independent_experiments_can_reach_established(self):
        """两个独立实验 + 双向可区分的后续作品 → 可升级 established。"""
        from app.models.creator_memory import MemorySource

        entry = build_candidate_from_creator(
            owner_account_key=KEY,
            conclusion="先讲动机能提升追问",
            scope_note="仅适用于剧情分析方向",
            creator_rationale="复盘 3 篇",
        )[0]
        entry.scope_level = "direction"
        entry.direction_ids = ["dir_plot"]
        entry.evidence_refs = [_evidence("n1", "c_n1", EXCERPT)]
        entry.sources = [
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
        entry.status = "confirmed"
        entry.assertion_level = "assessed"
        out = apply_review(entry, action="set_assertion", assertion_level="established")
        assert out.assertion_level == "established"

    def test_single_experiment_cannot_reach_established(self):
        """一个实验 → 永远到不了 established。"""
        from app.models.creator_memory import MemorySource

        entry = build_candidate_from_creator(
            owner_account_key=KEY,
            conclusion="先讲动机能提升追问",
            scope_note="仅适用于剧情分析方向",
            creator_rationale="复盘 3 篇",
        )[0]
        entry.direction_ids = ["dir_plot"]
        entry.evidence_refs = [_evidence("n1", "c_n1", EXCERPT)]
        entry.sources = [
            MemorySource(
                source_kind="experiment",
                source_id="exp_1",
                experiment_status="evaluated",
                experiment_conclusion="effective",
                direction_ids=["dir_plot"],
                followup_note_ids=["f1"],
            )
        ]
        entry.status = "confirmed"
        entry.assertion_level = "assessed"
        with pytest.raises(Exception):
            apply_review(entry, action="set_assertion", assertion_level="established")


# ───────────────────── API 层 ─────────────────────


class TestCreatorMemoryApi:
    """管理 API 行为：账号隔离、审核动作、候选生成入口。"""

    def _client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def test_accounts_listing(self, monkeypatch):
        monkeypatch.setattr(
            "app.services.creator_memory_account.list_bound_accounts",
            lambda: [
                {"account_id": "a1", "file": "a1.yaml", "owner_account_key": KEY, "bound": True},
                {"account_id": "a2", "file": "a2.yaml", "owner_account_key": "", "bound": False},
            ],
        )
        r = self._client().get("/api/creator-memory/accounts")
        assert r.status_code == 200
        rows = r.json()["accounts"]
        assert len(rows) == 2
        assert rows[0]["bound"] is True
        assert rows[1]["bound"] is False

    def test_entries_empty_when_unbound(self, monkeypatch):
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: "",
        )
        r = self._client().get("/api/creator-memory/entries", params={"account_id": "a1"})
        assert r.status_code == 200
        body = r.json()
        assert body["bound"] is False
        assert body["entries"] == []

    def test_entries_rejects_invalid_status(self, monkeypatch):
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: KEY,
        )
        r = self._client().get(
            "/api/creator-memory/entries", params={"account_id": "a1", "status": "bogus"}
        )
        assert r.status_code == 400

    def test_create_entry_requires_binding(self, monkeypatch):
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: "",
        )
        r = self._client().post(
            "/api/creator-memory/entries",
            json={
                "account_id": "a1",
                "conclusion": "经验",
                "scope_note": "范围",
                "creator_rationale": "理由",
            },
        )
        assert r.status_code == 400
        assert "未绑定" in str(r.json()["detail"])

    def test_create_entry_requires_rationale(self, monkeypatch):
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: KEY,
        )
        r = self._client().post(
            "/api/creator-memory/entries",
            json={"account_id": "a1", "conclusion": "经验", "scope_note": "范围"},
        )
        assert r.status_code == 400
        assert "creator_rationale" in str(r.json()["detail"])

    def test_create_entry_and_review_flow(self, monkeypatch):
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: KEY,
        )
        client = self._client()
        r = client.post(
            "/api/creator-memory/entries",
            json={
                "account_id": "a1",
                "conclusion": "先讲动机能提升追问",
                "scope_note": "仅适用于剧情分析方向",
                "creator_rationale": "复盘 3 篇同类笔记",
            },
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        mid = body["memory_id"]
        assert body["entry"]["status"] == "candidate"
        assert body["entry"]["is_creator_asserted"] is True

        # 列表可见
        lst = client.get("/api/creator-memory/entries", params={"account_id": "a1"})
        assert lst.status_code == 200
        assert lst.json()["count"] == 1

        # 审核 promote
        rev = client.post(
            f"/api/creator-memory/entries/{mid}/review",
            params={"account_id": "a1"},
            json={"action": "promote", "review_note": "确认", "reviewed_by": "me"},
        )
        assert rev.status_code == 200, rev.text
        assert rev.json()["status"] == "confirmed"

        # 升级 established 必须失败（只有一个自述来源）
        bad = client.post(
            f"/api/creator-memory/entries/{mid}/review",
            params={"account_id": "a1"},
            json={"action": "set_assertion", "assertion_level": "established"},
        )
        assert bad.status_code == 400

    def test_creator_asserted_cannot_bypass_review_guard_via_api(self, monkeypatch):
        """自述经验经 **HTTP 接口** 也不得绕过审核约束升到 assessed。

        ⚠️ 管理页已隐藏自述经验的升级按钮，但**接口层**才是真正的护栏 ——
        若后端不校验，任何人直接调接口就能把自述经验升为 assessed，
        该经验随后会被注入正文，违反「自述 ≠ 经评估的结论」这条原则。
        """
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: KEY,
        )
        client = self._client()
        r = client.post(
            "/api/creator-memory/entries",
            json={
                "account_id": "a1",
                "conclusion": "自述经验：先讲动机能提升追问",
                "scope_note": "仅适用于剧情分析方向",
                "creator_rationale": "复盘 3 篇同类笔记",
            },
        )
        assert r.status_code == 200, r.text
        mid = r.json()["memory_id"]

        # 升级到 assessed 必须被后端拒绝
        bad = client.post(
            f"/api/creator-memory/entries/{mid}/review",
            params={"account_id": "a1"},
            json={"action": "set_assertion", "assertion_level": "assessed"},
        )
        assert bad.status_code == 400, f"自述经验被接口放行：{bad.text}"
        assert "自述" in str(bad.json()["detail"]), (
            f"拒绝原因未说明是自述来源：{bad.text}"
        )

        # 确认后仍是 observation，且不可注入
        rev = client.post(
            f"/api/creator-memory/entries/{mid}/review",
            params={"account_id": "a1"},
            json={"action": "promote"},
        )
        assert rev.status_code == 200, rev.text
        assert rev.json()["assertion_level"] == "observation"
        assert rev.json()["is_creator_asserted"] is True

    def test_set_assertion_requires_assertion_level(self, monkeypatch):
        """set_assertion 缺 assertion_level 必须 4xx（不得当成合法请求）。

        ⚠️ 管理页此前就是缺这个参数 ⇒ 按钮 100% 失败。
        """
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: KEY,
        )
        client = self._client()
        r = client.post(
            "/api/creator-memory/entries",
            json={
                "account_id": "a1",
                "conclusion": "自述经验",
                "scope_note": "范围",
                "creator_rationale": "理由",
            },
        )
        mid = r.json()["memory_id"]
        client.post(
            f"/api/creator-memory/entries/{mid}/review",
            params={"account_id": "a1"},
            json={"action": "promote"},
        )
        bad = client.post(
            f"/api/creator-memory/entries/{mid}/review",
            params={"account_id": "a1"},
            json={"action": "set_assertion"},
        )
        assert bad.status_code == 400, f"缺 assertion_level 竟被接受：{bad.text}"

    def test_review_404_for_unknown_id(self, monkeypatch):
        monkeypatch.setattr(
            "app.services.creator_memory_account.resolve_owner_account_key_from_yaml",
            lambda aid: KEY,
        )
        r = self._client().post(
            "/api/creator-memory/entries/mem_aaaaaaaaaaaa/review",
            params={"account_id": "a1"},
            json={"action": "promote"},
        )
        assert r.status_code == 404

    def test_candidate_from_experiment_endpoint_rejects_unknown(self):
        r = self._client().post(
            "/api/creator-memory/candidates/from-experiment",
            json={"experiment_id": "exp_missing"},
        )
        assert r.status_code == 404

    def test_candidate_from_experiment_endpoint_only_accepts_experiment_id(self):
        """前端不得通过该接口声明身份 / 可信程度。"""
        from app.api.routes_creator_memory import CandidateFromExperimentRequest

        with pytest.raises(Exception):
            CandidateFromExperimentRequest(
                experiment_id="exp_1", owner_account_key=KEY
            )
        with pytest.raises(Exception):
            CandidateFromExperimentRequest(experiment_id="exp_1", assertion_level="established")
