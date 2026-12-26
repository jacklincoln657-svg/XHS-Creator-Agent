"""模块 C 隔离地基 · 原有创作研究「行为级不变」断言。

定位
----
本文件**不是**新功能测试，而是**回归参照物**：在模块 C（社区探索）开发**之前**，
把「原有创作研究的行为」钉死，使后续任何改动都能被判定为「行为未变」。

判据口径
--------
- **行为级**：同样的输入 ⇒ 输出**逐字段 / 逐字符相同**。
- **不是签名检查**：只查「函数有没有新参数」**不足以**证明行为未变；
  签名检查仅作为其中一条辅助断言。
- 断言 7–8 额外锁死「研究路径创建后不可变」（决策 13）。

原则
----
- **不发真实 LLM 请求**（全部 stub / 注入）。
- **不为让测试通过而修改业务判定**。
- 只断言「行为未变」，**不**断言新功能存在（新功能属 P1/P2 的测试）。
"""
from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.models.schemas import (  # noqa: E402
    CommentAnalysisSnapshot,
    NoteBundle,
    ResearchFinding,
    ResearchTopicsResult,
)
from app.services.research import session_store  # noqa: E402
from app.services.research.material_gate import _brief_block  # noqa: E402
from app.services.research.research_synthesis import (  # noqa: E402
    build_materials_block,
    build_research_topics_result,
    snapshot_to_single,
    synthesize_findings,
)

# ── fixtures ────────────────────────────────────────────────────────────────


def _bundle(
    note_id: str = "n1",
    *,
    body: str = "正文内容",
    comments: list[str] | None = None,
    snapshot: CommentAnalysisSnapshot | None = None,
) -> NoteBundle:
    return NoteBundle(
        note_id=note_id,
        title="标题",
        raw_content=body,
        comments_raw=list(comments if comments is not None else ["评论一"]),
        comment_snapshot=snapshot,
    )


def _snapshot() -> CommentAnalysisSnapshot:
    """构造一个合法的评论分析快照（用于让材料块进入 success 分支）。"""
    return CommentAnalysisSnapshot(
        discussion_topic="讨论主题",
        consensus="基本共识",
        controversy="主要分歧",
        audience_dislikes="受众雷点",
        core_viewpoints=["补充经验一"],
        sentiment_trend="氛围：友好探讨",
        golden_quotes=[],
    )


def _single(note_id: str = "n1", **kw):
    """构造 `SingleNoteCommentAnalysis`（材料块里 comment 侧字段的来源）。

    ⚠️ `audience_dislikes` / `questions` / `misunderstandings` 属于**这一层**
    （`module_b_analysis.SingleNoteCommentAnalysis`），不是 `CommentAnalysisSnapshot`。
    """
    from app.models.module_b_analysis import SingleNoteCommentAnalysis

    base = dict(
        note_id=note_id,
        title="标题",
        status="success",
        comments_used=2,
        comments_fetched=2,
        discussion_topic="讨论主题",
        agreement="基本共识",
        disagreement="主要分歧",
        audience_dislikes="受众雷点",
        questions="用户问题一",
        misunderstandings="认知误区一",
        core_viewpoints_text="补充经验一",
    )
    base.update(kw)
    return SingleNoteCommentAnalysis(**base)


def _finding(**kw) -> ResearchFinding:
    base = dict(
        finding_id="f1",
        title="T",
        finding="发现了什么",
        why="为什么",
        note_count=1,
        evidence_count=1,
        comment_evidence_count=1,
        kind="observation",
        confidence_phrase="证据相对充分",
        limitations="样本有限",
        next_actions=["可基于此方向进入创作"],
        evidence_strength="medium",
        scope_hint="单篇观察",
    )
    base.update(kw)
    return ResearchFinding(**base)


# ── stub LLM：捕获送进模型的完整 prompt，返回固定 JSON ──────────────────────


class _StubLLM:
    """记录收到的 PromptValue 文本，并返回固定契约 JSON。

    ⚠️ 捕获 prompt 文本是为了**同时锁住「输入侧」** ——
    材料块 + 方向块 + format_instructions 三者拼接后的完整内容。
    后续若有人在 prompt 模板里插入了创作模式专属内容，本断言会失败。
    """

    def __init__(self, out_json: str):
        self.out_json = out_json
        self.captured: list[str] = []

    def invoke(self, prompt):
        self.captured.append(prompt.to_string())
        from langchain_core.messages import AIMessage

        return AIMessage(content=self.out_json)


def _synthesis_out_json() -> str:
    """构造一份合法的 `ResearchSynthesisOut` JSON（供 stub 返回）。"""
    from app.models.research_synthesis_contract import (
        ResearchClaimItem,
        ResearchSynthesisEvidenceItem,
        ResearchSynthesisFinding,
        ResearchSynthesisOut,
    )

    out = ResearchSynthesisOut(
        findings=[
            ResearchSynthesisFinding(
                title="T",
                observation="观察到什么",
                why="为什么",
                kind="observation",
                note_ids=["n1"],
                supporting_evidence=[
                    ResearchSynthesisEvidenceItem(
                        evidence_id="ev_01",
                        note_id="n1",
                        kind="comment",
                        excerpt="评论A",
                        comment_id=None,
                    )
                ],
                counter_evidence=[],
                claims=[
                    ResearchClaimItem(text="断言", evidence_refs=["ev_01"], polarity="neutral")
                ],
                limitations="",
            )
        ],
        summary="总体概括",
    )
    return out.model_dump_json()


# ── 断言 1 · synthesize_findings：无 LLM 时的降级行为逐字段不变 ────────────────


class TestSynthesizeFindingsBehaviorUnchanged:
    def test_no_llm_degradation_is_stable(self):
        """不传 LLM ⇒ findings 空 + 明确的降级标注（字段与取值逐项断言）。"""
        b = _bundle("n1", comments=["评论A"])
        from app.services.research.research_synthesis import bundle_to_work

        findings, obs, summary = synthesize_findings(
            works=[bundle_to_work(b)],
            singles=[snapshot_to_single(b)],
            allowed_note_ids={"n1"},
            created_at="2026-11-25T10:00:00",
            llm=None,
        )
        assert findings == []
        assert summary == ""
        assert obs["llm_called"] is False
        assert obs["parse_error"] == "no_llm_provided"

    def test_empty_input_is_stable(self):
        """空材料 ⇒ 空发现 + 同样标注（不得抛异常、不得产出占位发现）。"""
        findings, obs, summary = synthesize_findings(
            works=[],
            singles=[],
            allowed_note_ids=set(),
            created_at="2026-11-25T10:00:00",
            llm=None,
        )
        assert findings == []
        assert summary == ""
        assert obs["llm_called"] is False
        assert obs["parse_error"] == "no_llm_provided"

    def test_direction_kwarg_default_is_empty(self):
        """`direction` 缺省必须是空串（缺省即老路径）。"""
        import inspect

        sig = inspect.signature(synthesize_findings)
        assert sig.parameters["direction"].default == ""

    def test_created_at_is_required_for_coverage(self):
        """created_at 未显式传 ⇒ 退化状态不得被伪装成 passed。"""
        from app.services.module_b_claims_coverage import classify_claims_coverage

        obs = [{"claims": [], "claims_coverage_passed": True, "claims_coverage_notes": []}]
        # 未执行 ⇒ not_attempted
        assert (
            classify_claims_coverage(obs, created_at=None, step_attempted=False)
            == "not_attempted"
        )
        # 无观察 ⇒ not_applicable（不得因 claims_coverage_passed=True 就判 passed）
        assert (
            classify_claims_coverage([], created_at="2026-11-25T10:00:00", step_attempted=True)
            == "not_applicable"
        )


# ── 断言 1b · synthesize_findings（stub LLM）：输出快照 + 输入 prompt 快照 ────
#
# ⚠️ 这是**最严格**的一条：既锁「输出侧」（findings 序列化逐字段相同），
#    也锁「输入侧」（送进模型的完整 prompt 文本逐字符相同）。
#    ⇒ 后续任何人在 prompt 模板 / 材料块 / 方向块里插内容，都会被这里挡下。


class TestSynthesizeFindingsSnapshotUnchanged:
    def _run(self, **kw):
        """跑一次 stub-LLM 综合，返回 (findings, obs, summary, captured_prompt)。"""
        from app.services.research.research_synthesis import bundle_to_work

        b = _bundle("n1", body="这是正文", comments=["评论A"], snapshot=_snapshot())
        stub = _StubLLM(_synthesis_out_json())
        findings, obs, summary = synthesize_findings(
            works=[bundle_to_work(b)],
            singles=[_single("n1")],
            allowed_note_ids={"n1"},
            created_at="2026-11-25T10:00:00",
            llm=stub,
            **kw,
        )
        assert len(stub.captured) == 1
        return findings, obs, summary, stub.captured[0]

    def test_output_snapshot_is_stable(self):
        """findings / summary / obs 的**关键字段**逐项断言（输出侧）。"""
        findings, obs, summary, _prompt = self._run()

        assert obs["parse_error"] is None
        assert obs["llm_called"] is True
        assert obs["claims_coverage_state"] == "passed"
        assert obs["model_output_findings"] == 1
        assert obs["valid_findings"] == 1
        assert obs["reject_count"] == 0

        assert summary == "总体概括"
        assert len(findings) == 1
        f = findings[0]
        assert f.title == "T"
        assert f.finding == "观察到什么"
        assert f.why == "为什么"
        assert f.kind == "observation"
        assert f.note_count == 1
        assert f.evidence_count == 1
        assert f.comment_evidence_count == 1
        # ⚠️ 证据内容必须原样保留（摘录 = 评论原文）
        assert [e.excerpt for e in f.evidence] == ["评论A"]
        # ⚠️ 置信措辞由**后端按规则生成**，不是模型给的
        assert f.confidence_phrase
        assert f.evidence_strength in ("strong", "medium", "weak")

    def test_output_is_json_serializable_identically(self):
        """findings 序列化结果**逐字段相同**（两次运行完全一致 ⇒ 无隐藏随机性）。"""
        import json

        a, _obs_a, _s_a, _p_a = self._run()
        b, _obs_b, _s_b, _p_b = self._run()
        assert json.dumps(
            [x.model_dump(mode="json") for x in a], ensure_ascii=False, sort_keys=True
        ) == json.dumps(
            [x.model_dump(mode="json") for x in b], ensure_ascii=False, sort_keys=True
        )

    def test_input_prompt_is_stable(self):
        """⚠️ **输入侧**断言：送进模型的完整 prompt 文本逐字符相同。

        捕获内容 = prompt 模板 + materials_block + research_direction_block
                + format_instructions。
        ⇒ 后续若有人插入创作模式专属内容 / 改材料块结构 / 改方向块，
          本断言会失败 ⇒ 「共享输入侧」得到保护。
        """
        _a, _oa, _sa, prompt_a = self._run()
        _b, _ob, _sb, prompt_b = self._run()
        assert prompt_a == prompt_b
        # 材料块确实进去了
        assert "### note_id=n1" in prompt_a
        assert "body=这是正文" in prompt_a
        # ⚠️ 方向块缺省为空 ⇒ 不得凭空出现方向约束
        assert "已确认方向" not in prompt_a

    def test_direction_block_changes_prompt_only_when_given(self):
        """给了 `direction` ⇒ prompt 才带方向块；**不给**时必须为空。

        ⚠️ 这条锁住「`direction` 缺省 = 行为不变」（S8 批次 4.5 的既有约定）。
        """
        _a, _oa, _sa, prompt_no_dir = self._run()
        _b, _ob, _sb, prompt_dir = self._run(direction="职场新人")

        assert prompt_no_dir != prompt_dir
        assert "职场新人" in prompt_dir
        assert "职场新人" not in prompt_no_dir

    def test_no_creation_marker_in_prompt(self):
        """⚠️ prompt **不得**出现「创作」类独占指令（洞察模式将共用此链路）。

        注意：只查明确的创作指令词，不查 `creation_goal` 这类 brief 字段名 ——
        brief 字段名属于共享输入，不是创作独占语义。
        """
        _a, _oa, _sa, prompt = self._run()
        for marker in ("写成能发的小红书", "写稿", "选题价值", "交给 Writer"):
            assert marker not in prompt

    def test_neutrality_guards_are_present(self):
        """⭐ **中立护栏必须留在 prompt 里**（比「查不存在的词」更有价值）。

        本轮实测：现有综合 prompt 本身**已经相当中立** ——
        · 首句是「做**领域讨论发现综合**」，不是「写成能发的小红书」
        · 明确禁止「不得写『建议创作者做 XX』这类行动指令」
        · 明确禁止「不得表述为『多篇笔记共同显示』『跨帖普遍』」

        ⇒ 这三条护栏是**洞察模式可直接复用**的资产
        ⇒ 也是「共享输入侧」最该被锁住的东西（防止后续有人为了创作效果把它删掉）。
        """
        _a, _oa, _sa, prompt = self._run()
        assert "领域讨论发现综合" in prompt
        assert "不得写" in prompt
        assert "不得将当前采集样本中的讨论直接推广为平台整体趋势" in prompt
        # 「跨帖普遍」类共性结论的禁令必须保留（洞察模式同样需要）
        assert "跨帖普遍" in prompt

    def test_prompt_does_not_force_creation_framing(self):
        """prompt 首句不得是创作导向的人设（洞察模式共用此链路）。"""
        _a, _oa, _sa, prompt = self._run()
        head = prompt[:200]
        assert "创作帮手" not in head
        assert "小红书" not in head


# ── 断言 2 · build_materials_block：材料块文本逐字符不变 ──────────────────────


class TestMaterialsBlockUnchanged:
    def test_block_text_is_stable(self):
        """同样输入 ⇒ 材料块文本**逐字符相同**（含两个评论计数的分离口径）。"""
        from app.services.research.research_synthesis import bundle_to_work

        b = _bundle("n1", body="这是正文", comments=["评论A", "评论B"], snapshot=_snapshot())
        block = build_materials_block([bundle_to_work(b)], [_single("n1")])
        assert isinstance(block, str)
        assert block
        # ⚠️ 两个评论计数必须**同时出现且分离**（审查 J-2 口径，防后续改动合并）
        assert "comments_analyzed_lower_bound=" in block
        assert "comments_shown=" in block
        # 不得出现合并后的单一计数
        assert "comments_analyzed=" not in block.replace("comments_analyzed_lower_bound=", "")

    def test_block_has_no_creation_only_marker(self):
        """材料块不得出现「创作」类独占标记（洞察模式将共用此函数）。"""
        from app.services.research.research_synthesis import bundle_to_work

        b = _bundle("n1", comments=["评论A"], snapshot=_snapshot())
        block = build_materials_block([bundle_to_work(b)], [_single("n1")])
        assert "creation_goal" not in block

    def test_block_signature_unchanged(self):
        """材料块函数签名不得新增必填参数（新增必填会破坏旧调用方）。"""
        import inspect

        sig = inspect.signature(build_materials_block)
        required = [
            name
            for name, p in sig.parameters.items()
            if p.default is inspect.Parameter.empty
            and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
        ]
        assert required == ["works", "singles"]


# ── 断言 3 · _brief_block：创作 brief 的占位值逐项不变 ───────────────────────


class TestBriefBlockUnchanged:
    def test_creation_brief_placeholders_are_stable(self):
        from app.models.schemas import ResearchBrief

        brief = ResearchBrief(
            status="ready",
            assistant_reply="好的，我们先看看职场相关内容。",
            task_goal="任务目标",
            creation_goal="创作目的",
            content_angle="内容角度",
            subject="研究主题",
            search_keywords=["关键词一"],
            aliases=["别名A", "别名B"],
        )
        out = _brief_block(brief)
        assert out["task_goal"] == "任务目标"
        assert out["creation_goal"] == "创作目的"
        assert out["content_angle"] == "内容角度"
        assert out["subject"] == "研究主题"
        assert out["aliases"] == "别名A、别名B"

    def test_blank_fields_become_placeholder(self):
        """空字段 ⇒ 占位符（不得变成空串，避免 prompt 出现空洞）。"""
        from app.models.schemas import ResearchBrief

        brief = ResearchBrief(
            status="ready",
            assistant_reply="好的。",
            task_goal="任务目标",
            subject="研究主题",
            search_keywords=["关键词一"],
        )
        out = _brief_block(brief)
        assert out["creation_goal"] == "（空）"
        assert out["content_angle"] == "（空）"
        assert out["aliases"] == "（无）"


# ── 断言 4 · build_research_topics_result：序列化逐字段不变 ──────────────────


class TestTopicsResultUnchanged:
    def test_result_serialization_is_stable(self):
        result = build_research_topics_result(
            findings=[_finding()],
            summary="概括",
            notes_used=2,
            comments_analyzed=5,
            created_at="2026-11-25T10:00:00",
        )
        dumped = result.model_dump(mode="json")
        # scope 口径
        assert dumped["scope"]["sampling"] == "engagement_order"
        assert dumped["scope"]["evidence_attribution_verified"] is False
        # 不得泄露 attribution_ok
        assert "attribution_ok" not in str(dumped)
        # findings 字段原样透传
        assert dumped["findings"][0]["finding"] == "发现了什么"
        assert dumped["findings"][0]["next_actions"] == ["可基于此方向进入创作"]

    def test_limitations_disclose_limits(self):
        result = build_research_topics_result(
            findings=[],
            summary="s",
            notes_used=2,
            comments_analyzed=5,
            created_at="2026-11-25T10:00:00",
        )
        joined = " ".join(result.limitations)
        assert "互动量" in joined
        assert "归属" in joined

    def test_result_type_is_unchanged(self):
        result = build_research_topics_result(
            findings=[], created_at="2026-11-25T10:00:00"
        )
        assert isinstance(result, ResearchTopicsResult)


# ── 断言 5–8 · 会话路径：固化 + 不可变（P1 后启用）──────────────────────────
#
# ⚠️ **断言 7–8 依赖 P1 才引入的 `research_path`**。
#    本文件在阶段 0 建立**基线**，因此这些断言在 P1 落地前必须**跳过**（而非失败），
#    否则会污染基线绿灯。P1 完成后自动启用（不需改测试代码）。

RESEARCH_PATH_SUPPORTED = (
    "research_path" in inspect.signature(session_store.create_session).parameters
)


@pytest.fixture()
def tmp_sessions(tmp_path, monkeypatch):
    """把 session 目录指向临时目录，避免污染 data/raw/research_sessions。"""
    root = tmp_path / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(session_store, "SESSIONS_DIR", root)
    return root


@pytest.mark.skipif(
    not RESEARCH_PATH_SUPPORTED,
    reason="P1 未落地：research_path 尚未引入（阶段 0 基线阶段跳过，P1 后自动启用）",
)
def test_create_session_defaults_to_creation(tmp_sessions):
    """不传 research_path ⇒ 落盘 'creation'（旧调用方不受影响）。"""
    rec = session_store.create_session(user_goal_raw="想写职场内容")
    assert rec.get("research_path") == "creation"


@pytest.mark.skipif(
    not RESEARCH_PATH_SUPPORTED,
    reason="P1 未落地：research_path 尚未引入（阶段 0 基线阶段跳过，P1 后自动启用）",
)
def test_create_session_accepts_insight(tmp_sessions):
    """传 research_path='insight' ⇒ 落盘 'insight'。"""
    rec = session_store.create_session(user_goal_raw="想了解独居生活", research_path="insight")
    assert rec.get("research_path") == "insight"


@pytest.mark.skipif(
    not RESEARCH_PATH_SUPPORTED,
    reason="P1 未落地：research_path 尚未引入（阶段 0 基线阶段跳过，P1 后自动启用）",
)
def test_create_session_rejects_invalid_path(tmp_sessions):
    """非法 research_path ⇒ 拒绝（不得静默落盘一个坏值）。"""
    with pytest.raises(ValueError):
        session_store.create_session(user_goal_raw="x", research_path="bogus")


@pytest.mark.skipif(
    not RESEARCH_PATH_SUPPORTED,
    reason="P1 未落地：research_path 尚未引入（阶段 0 基线阶段跳过，P1 后自动启用）",
)
def test_patch_session_cannot_change_research_path(tmp_sessions):
    """⚠️ 决策 13 的核心断言：路径创建后**不可变**。

    `patch_session` 是白名单机制 ⇒ 白名单不含 research_path ⇒ PATCH 改不了。
    本断言锁死这一行为，防止后续有人「顺手」把它加进白名单。
    """
    rec = session_store.create_session(user_goal_raw="x", research_path="insight")
    sid = rec["research_session_id"]
    out = session_store.patch_session(sid, {"research_path": "creation"})
    assert out.get("research_path") == "insight"
    reloaded = session_store.load_session(sid)
    assert reloaded is not None
    assert reloaded["research_path"] == "insight"


def test_legacy_session_without_path_reads_as_creation(tmp_sessions):
    """旧会话（无 research_path 字段）⇒ 按 'creation' 处理（向后兼容）。"""
    sid = "a1b2c3d4e5f60718"
    record = {
        "research_session_id": sid,
        "stage": "created",
        "created_at": "2026-11-25T00:00:00",
        "updated_at": "2026-11-25T00:00:00",
    }
    (tmp_sessions / f"{sid}.json").write_text(
        json.dumps(record, ensure_ascii=False), encoding="utf-8"
    )
    loaded = session_store.load_session(sid)
    assert loaded is not None
    assert loaded.get("research_path", "creation") == "creation"


@pytest.mark.skipif(
    not RESEARCH_PATH_SUPPORTED,
    reason="P1 未落地：research_path 尚未引入（阶段 0 基线阶段跳过，P1 后自动启用）",
)
def test_session_record_schema_defaults_to_creation(tmp_sessions):
    """ResearchSessionRecord 缺省 ⇒ 'creation'（旧数据反序列化不报错）。"""
    from app.models.schemas import ResearchSessionRecord

    rec = ResearchSessionRecord.model_validate(
        {"research_session_id": "a1b2c3d4e5f60718", "stage": "created"}
    )
    assert rec.research_path == "creation"


def test_session_store_exposes_no_path_patcher(tmp_sessions):
    """⚠️ 白名单不含 research_path ⇒ 不存在改路径的通道（结构性防绕过）。

    直接检查 patch 逻辑源码里是否出现 research_path **赋值**。

    ⚠️ **阶段 3 精化（2026-12-07）**：原断言是「源码里不出现 `research_path`」
    （字符串级过严）。阶段 3 为 `exploration_report` 加**路径隔离守卫**时，
    `patch_session` 需要**读**当前路径（判断能否写洞察报告）⇒ 字符串级断言
    会误报。

    ⇒ 本断言改为**精确语义**：禁止的是**写入** `research_path`，
    **读取**允许（读取不构成改路径通道）。

    ⚠️ 断言的**声明意图不变**：「不存在改路径的通道」。
    ⇒ 另加行为级断言 `test_patch_session_cannot_change_research_path`
      （已在断言 8 中）证明「改路径无效」。

    ⚠️ 本断言**不依赖** P1 —— 阶段 0 即成立，且是「不可变」的结构性保证。
    """
    src = inspect.getsource(session_store.patch_session)
    # ⛔ 禁止**写入** research_path（那才是「改路径通道」）
    assert 'record["research_path"]' not in src
    assert "record['research_path']" not in src
    # ⛔ 也不允许通过 patch 字典直接塞进去
    assert 'patch["research_path"]' not in src


# ── 断言 9 · 路径守卫：创作参考档案的剥离（决策 6）──────────────────────────


class TestResearchPathGuard:
    """洞察路径 ⇒ 服务端强制剥离创作参考档案；创作路径 ⇒ 完全不动。

    ⚠️ 决策 6 的**服务端**防线 —— 前端也会注入
    （`topic_research_core.js` 从 `localStorage['xhs_creator_reference']` 读 profile_id），
    所以只靠前端自律是不够的。
    """

    def _request(self, **kw):
        from app.models.schemas import SearchCrawlRequest

        base = dict(
            user_query="我想了解独居生活",
            keywords=["独居"],
            creator_reference_profile_id="prof_123",
            creator_reference_version=2,
        )
        base.update(kw)
        return SearchCrawlRequest(**base)

    def test_creation_path_keeps_reference(self):
        """创作路径 ⇒ 参考档案**保留**（行为完全不变）。"""
        from app.services.research.research_path_guard import strip_creation_context

        req = self._request()
        strip_creation_context(req)
        assert req.creator_reference_profile_id == "prof_123"
        assert req.creator_reference_version == 2

    def test_insight_path_strips_reference(self):
        """洞察路径 ⇒ 参考档案被**强制清空**（含版本号）。"""
        from app.services.research.research_path_guard import strip_creation_context

        req = self._request(research_path="insight")
        strip_creation_context(req)
        assert req.creator_reference_profile_id is None
        assert req.creator_reference_version is None

    def test_insight_path_strips_creator_memory(self):
        """⭐ 洞察路径 ⇒ CreatorMemory **强制关闭**（P2 · 2.0a）。

        核查结论：`use_creator_memory=True` ⇒ 注入 `brief.creator_memory_context`
        ⇒ 进 `material_gate._brief_block` ⇒ **影响材料筛选**。
        ⇒ 与参考档案同类污染 ⇒ 第一版洞察**默认完全不使用**。
        """
        from app.services.research.research_path_guard import strip_creation_context

        req = self._request(
            research_path="insight",
            use_creator_memory=True,
            selected_memory_ids=["m1", "m2"],
            current_direction_ids=["d1"],
        )
        strip_creation_context(req)
        assert req.use_creator_memory is False
        assert req.selected_memory_ids is None
        assert req.current_direction_ids is None

    def test_creation_path_keeps_creator_memory(self):
        """创作路径 ⇒ CreatorMemory **原样保留**（行为完全不变）。"""
        from app.services.research.research_path_guard import strip_creation_context

        req = self._request(
            use_creator_memory=True,
            selected_memory_ids=["m1"],
            current_direction_ids=["d1"],
        )
        strip_creation_context(req)
        assert req.use_creator_memory is True
        assert req.selected_memory_ids == ["m1"]
        assert req.current_direction_ids == ["d1"]

    def test_insight_strips_injected_memory_from_brief(self):
        """⭐ 洞察路径 ⇒ **已注入**的 `creator_memory_context` 也要清。

        ⚠️ `_brief_of(session)` 读的是**已持久化**的 brief ⇒ 可能已经带着
        注入好的上下文 ⇒ 只清 request 上的开关**不够**。
        """
        from app.services.research.research_path_guard import (
            strip_brief_creation_context,
        )
        from app.models.schemas import ResearchBrief

        brief = ResearchBrief(
            status="ready",
            assistant_reply="好的。",
            subject="独居生活",
            task_goal="了解独居生活",
            search_keywords=["独居"],
            creator_memory_context="本人账号既往经验：写过独居选题",
            creator_memory_ids=["m1"],
        )
        out = strip_brief_creation_context(brief, research_path="insight")
        assert out.creator_memory_context == ""
        assert out.creator_memory_ids == []

    def test_creation_keeps_injected_memory_in_brief(self):
        """创作路径 ⇒ brief 里的 CreatorMemory **原样保留**。"""
        from app.services.research.research_path_guard import (
            strip_brief_creation_context,
        )
        from app.models.schemas import ResearchBrief

        brief = ResearchBrief(
            status="ready",
            assistant_reply="好的。",
            subject="独居生活",
            task_goal="了解独居生活",
            search_keywords=["独居"],
            creator_memory_context="本人账号既往经验",
            creator_memory_ids=["m1"],
        )
        out = strip_brief_creation_context(brief, research_path="creation")
        assert out.creator_memory_context == "本人账号既往经验"
        assert out.creator_memory_ids == ["m1"]

    def test_creation_scope_fingerprint_unchanged(self):
        """⭐ 创作路径的 `scope_fingerprint` **逐字节不变**（零回归硬约束）。

        ⚠️ 若把 `research_path` 加进指纹 payload，创作路径的既有 preview
        全部失配 ⇒ 400 ⇒ 破坏原功能。本断言锁死「指纹与改造前一致」。
        """
        from app.services.research.preview_store import scope_fingerprint

        req = self._request()
        fp_before = scope_fingerprint(req)
        # 显式传 creation（等价于旧行为）与不传，必须得到同一个指纹
        req2 = self._request(research_path="creation")
        assert scope_fingerprint(req2) == fp_before

    def test_insight_scope_fingerprint_differs_only_via_reference(self):
        """洞察路径剥离后，其指纹 = 「无参考档案」的创作指纹（不引入新字段）。"""
        from app.services.research.preview_store import scope_fingerprint
        from app.services.research.research_path_guard import strip_creation_context

        insight_req = self._request(research_path="insight")
        strip_creation_context(insight_req)

        creation_no_ref = self._request()
        creation_no_ref.creator_reference_profile_id = None
        creation_no_ref.creator_reference_version = None

        assert scope_fingerprint(insight_req) == scope_fingerprint(creation_no_ref)


# ── 断言 10 · 预览路径绑定（防跨路径消费 preview）───────────────────────────


class TestPreviewPathBinding:
    """⚠️ preview TTL 1 小时且**指纹不含路径** ⇒ 洞察可能消费创作的 preview。

    ⇒ 修法：在 preview 记录里存路径，消费时校验（**不改指纹** ⇒ 创作零回归）。
    """

    def test_preview_records_path(self, tmp_path, monkeypatch):
        from app.services.research import preview_store

        root = tmp_path / "previews"
        root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(preview_store, "PREVIEWS_DIR", root)

        from app.models.schemas import SearchCrawlRequest

        rec = preview_store.create_preview_record(
            gated_request=SearchCrawlRequest(
                user_query="q", keywords=["k"], research_path="insight"
            ),
            brief={"status": "ready"},
            composed_query="q",
            scope_fp="fp1",
        )
        assert rec.get("research_path") == "insight"

    def test_consume_rejects_path_mismatch(self, tmp_path, monkeypatch):
        from app.services.research import preview_store

        root = tmp_path / "previews"
        root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(preview_store, "PREVIEWS_DIR", root)

        from app.models.schemas import SearchCrawlRequest

        rec = preview_store.create_preview_record(
            gated_request=SearchCrawlRequest(
                user_query="q", keywords=["k"], research_path="creation"
            ),
            brief={"status": "ready"},
            composed_query="q",
            scope_fp="fp1",
        )
        with pytest.raises(preview_store.PreviewError) as ei:
            preview_store.consume_preview(
                rec["preview_id"], scope_fp="fp1", research_path="insight"
            )
        assert ei.value.code == "preview_path_mismatch"

    def test_consume_accepts_matching_path(self, tmp_path, monkeypatch):
        from app.services.research import preview_store

        root = tmp_path / "previews"
        root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(preview_store, "PREVIEWS_DIR", root)

        from app.models.schemas import SearchCrawlRequest

        rec = preview_store.create_preview_record(
            gated_request=SearchCrawlRequest(
                user_query="q", keywords=["k"], research_path="insight"
            ),
            brief={"status": "ready"},
            composed_query="q",
            scope_fp="fp1",
        )
        out = preview_store.consume_preview(
            rec["preview_id"], scope_fp="fp1", research_path="insight"
        )
        assert out["preview_id"] == rec["preview_id"]

    def test_consume_without_path_param_unchanged(self, tmp_path, monkeypatch):
        """⚠️ 不传 `research_path` ⇒ **不校验**（旧调用方行为完全不变）。"""
        from app.services.research import preview_store

        root = tmp_path / "previews"
        root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(preview_store, "PREVIEWS_DIR", root)

        from app.models.schemas import SearchCrawlRequest

        rec = preview_store.create_preview_record(
            gated_request=SearchCrawlRequest(user_query="q", keywords=["k"]),
            brief={"status": "ready"},
            composed_query="q",
            scope_fp="fp1",
        )
        out = preview_store.consume_preview(rec["preview_id"], scope_fp="fp1")
        assert out["preview_id"] == rec["preview_id"]

    def test_legacy_preview_without_path_reads_as_creation(self, tmp_path, monkeypatch):
        """⭐ **旧版 preview 兼容**（P2 · 2.0b 补测）。

        旧 preview 落盘时**没有** `research_path` 字段 ⇒ 必须按 `creation` 处理。
        ⇒ 否则修复「跨路径串用」时，会把**已有的创作预览全部作废**。

        ⚠️ 构造方式：**手工写盘**一份没有 `research_path` 的 preview
        （模拟 P1 之前落盘的旧数据），而不是用 `create_preview_record`
        （那个总会写 `research_path`）。
        """
        from app.services.research import preview_store

        root = tmp_path / "previews"
        root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(preview_store, "PREVIEWS_DIR", root)

        pid = "legacypreview0001"
        (root / f"{pid}.json").write_text(
            json.dumps(
                {
                    "preview_id": pid,
                    "status": "pending",
                    "scope_fingerprint": "fp1",
                    "composed_query": "q",
                    "research_brief": {"status": "ready"},
                    "gated_request": {"user_query": "q", "keywords": ["k"]},
                    "effective_keywords": ["k"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # ① 旧 preview 按 creation 处理 ⇒ 创作路径可正常消费
        out = preview_store.consume_preview(pid, scope_fp="fp1", research_path="creation")
        assert out["preview_id"] == pid

    def test_legacy_preview_rejected_for_insight(self, tmp_path, monkeypatch):
        """⭐ **旧版 preview 兼容**（反向）：旧 preview（按 creation）**不得**被洞察消费。"""
        from app.services.research import preview_store

        root = tmp_path / "previews"
        root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(preview_store, "PREVIEWS_DIR", root)

        pid = "legacypreview0002"
        (root / f"{pid}.json").write_text(
            json.dumps(
                {
                    "preview_id": pid,
                    "status": "pending",
                    "scope_fingerprint": "fp1",
                    "composed_query": "q",
                    "research_brief": {"status": "ready"},
                    "gated_request": {"user_query": "q", "keywords": ["k"]},
                    "effective_keywords": ["k"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        with pytest.raises(preview_store.PreviewError) as ei:
            preview_store.consume_preview(pid, scope_fp="fp1", research_path="insight")
        assert ei.value.code == "preview_path_mismatch"


# ── 断言 11 · 服务端总开关（决策 9）：不能只靠前端禁用 ──────────────────────


class TestInsightServerSideFlag:
    """阶段开关已移除：洞察端点不再因配置返回 404。

    ⚠️ 路径隔离仍在（`assert_insight_session` ⇒ 创作会话调洞察端点 422），
    这里只确认「开放开关」这套机制确实被删干净。
    """

    def test_flag_removed_from_settings(self):
        from app.core.config import settings

        assert not hasattr(settings, "insight_research_enabled")

    def test_flag_not_referenced_in_code(self):
        import inspect

        from app.api import routes_local_site_crawler, routes_research_session
        from app.services.research import insight_research_service

        src = (
            inspect.getsource(routes_research_session)
            + inspect.getsource(routes_local_site_crawler)
            + inspect.getsource(insight_research_service)
        )
        assert "insight_research_enabled" not in src

    def test_insight_session_creation_allowed(self):
        """洞察建会话不再被开关拦下。"""
        from fastapi.testclient import TestClient

        from app.main import app

        client = TestClient(app)
        with TestClient(app) as _c:
            resp = client.post(
                "/research-sessions",
                json={"user_goal_raw": "想了解独居生活", "research_path": "insight"},
            )
        assert resp.status_code == 200
        assert resp.json().get("research_path") == "insight"

    def test_creation_session_creation_unaffected(self):
        """⚠️ 创作路径**完全不受开关影响**（零回归硬约束）。"""
        from fastapi.testclient import TestClient

        from app.main import app
        from app.services.research import session_store

        client = TestClient(app)
        with TestClient(app) as _c:
            resp = client.post(
                "/research-sessions",
                json={"user_goal_raw": "想写职场内容"},
            )
        assert resp.status_code == 200
        assert resp.json().get("research_path") == "creation"

    def test_insight_preview_not_blocked_by_flag(self):
        """洞察采集预览不再被开关拦成 404。

        ⚠️ 与创作预览同理：这里只断言「**不是** 404」，不断言具体状态码
        （预览会走意图门禁，可能 400）。
        """
        from fastapi.testclient import TestClient

        from app.main import app

        client = TestClient(app)
        with TestClient(app) as _c:
            resp = client.post(
                "/local-crawl/previews",
                json={
                    "user_query": "独居生活",
                    "keywords": ["独居"],
                    "research_path": "insight",
                },
            )
        assert resp.status_code != 404

    def test_creation_preview_unaffected_by_flag(self):
        """⚠️ 创作预览**不受开关影响**（零回归硬约束）。

        ⚠️ 这里**不断言**状态码（创作预览会走意图门禁，可能 400），
        只断言「**不是** 404（不是被开关拦下的）」。
        """
        from fastapi.testclient import TestClient

        from app.main import app

        client = TestClient(app)
        with TestClient(app) as _c:
            resp = client.post(
                "/local-crawl/previews",
                json={"user_query": "职场内容", "keywords": ["职场"]},
            )
        assert resp.status_code != 404


# ── 断言 12 · 洞察材料块（P2 · 2.1）──────────────────────────────────────────


class TestInsightMaterialsBlock:
    """洞察材料块的三条硬纪律。

    ① 只用**真实存在**的字段（`questions`/`misunderstandings` 无数据源 ⇒ 不接）
    ② 空字段**不生成虚假内容**（有值才出现）
    ③ 避免「评论摘要 + 原始评论」重复堆叠
    """

    def _work(self, **kw):
        from app.models.own_account import OwnWorkRecord

        base = dict(
            note_id="n1",
            title="独居第三年，我终于学会了做饭",
            content="一个人住两年，最难的不是省钱，是每天面对自己。",
            author="小红薯用户A",
        )
        base.update(kw)
        return OwnWorkRecord(**base)

    def _single(self, **kw):
        from app.models.module_b_analysis import SingleNoteCommentAnalysis

        base = dict(
            note_id="n1",
            title="独居第三年，我终于学会了做饭",
            status="success",
            comments_used=50,
            discussion_topic="独居后如何处理做饭与孤独",
            agreement="普遍认为做饭能缓解孤独",
            disagreement="有人认为做饭反而更孤独",
            core_viewpoints_text="一次做多份能省时间；冷冻菜其实很难吃",
            audience_dislikes="反感「一个人也要精致」的鸡汤",
        )
        base.update(kw)
        return SingleNoteCommentAnalysis(**base)

    def test_uses_only_real_fields(self):
        """⭐ 纪律 ①：**不接** `questions` / `misunderstandings`（无数据源）。"""
        from app.services.material.insight_materials_block import (
            build_insight_materials_block,
        )

        block = build_insight_materials_block([self._work()], [self._single()])
        # 这两个字段在采集层是硬编码空串 ⇒ 接了就是「接一个恒为空的字段」
        assert "questions=" not in block
        assert "misunderstandings=" not in block

    def test_empty_fields_are_omitted(self):
        """⭐ 纪律 ②：空字段**不占位、不补写**。"""
        from app.services.material.insight_materials_block import (
            build_insight_materials_block,
        )

        single = self._single(
            disagreement="无有效信息",
            audience_dislikes="",
            core_viewpoints_text="",
        )
        block = build_insight_materials_block([self._work()], [single])
        assert "controversy=" not in block
        assert "audience_dislikes=" not in block
        assert "core_viewpoints=" not in block
        # ⚠️ 也不该出现占位语
        assert "无有效信息" not in block

    def test_nonempty_fields_are_present(self):
        """纪律 ② 的另一半：有值的字段**必须出现**。"""
        from app.services.material.insight_materials_block import (
            build_insight_materials_block,
        )

        block = build_insight_materials_block([self._work()], [self._single()])
        assert "discussion_topic=" in block
        assert "consensus=" in block
        assert "controversy=" in block
        assert "core_viewpoints=" in block
        assert "audience_dislikes=" in block
    def test_author_is_included_for_independence_disclosure(self):
        """⭐ 作者字段（洞察独有）⇒ 来源独立性披露的数据来源。"""
        from app.services.material.insight_materials_block import (
            build_insight_materials_block,
        )

        block = build_insight_materials_block([self._work()], [self._single()])
        assert "author=小红薯用户A" in block

    def test_author_omitted_when_missing(self):
        """作者缺失 ⇒ **不写空行**（不推断作者）。"""
        from app.services.material.insight_materials_block import (
            build_insight_materials_block,
        )

        block = build_insight_materials_block([self._work(author=None)], [self._single()])
        assert "author=" not in block

    def test_summary_vs_raw_note_present(self):
        """⭐ 纪律 ③：显式标注「摘要 vs 原文」⇒ 防止误判证据密度。"""
        from app.services.material.insight_materials_block import (
            build_insight_materials_block,
        )

        block = build_insight_materials_block([self._work()], [self._single()])
        assert "summary_vs_raw_note=" in block
        assert "以 comments 原文为准" in block

    def test_comment_counts_same_convention_as_creation(self):
        """计数口径与创作路径**一致**（共用既有实现）。"""
        from app.services.material.insight_materials_block import (
            build_insight_materials_block,
        )
        from app.services.research.research_synthesis import build_materials_block

        w = self._work()
        s = self._single()
        ib = build_insight_materials_block([w], [s])
        cb = build_materials_block([w], [s])
        assert "comments_analyzed_lower_bound=50" in ib
        assert "comments_analyzed_lower_bound=50" in cb
        assert "comments_count_note=" in ib
        assert "comments_count_note=" in cb

    def test_empty_singles_still_emit_raw_comments(self):
        """⭐ `singles` 为空（洞察语料无快照）⇒ **评论原文仍在**。

        ⚠️ 这是「如实留空」而不是「静默降级」：汇总字段不出现，
        但 A 层分析的证据主体（评论原文）必须完整保留。
        """
        from app.services.material.insight_materials_block import (
            build_insight_materials_block,
        )
        from app.models.own_account import OwnCommentRecord

        w = self._work(
            comments=[
                OwnCommentRecord(note_id="n1", text="做饭确实能缓解孤独"),
                OwnCommentRecord(note_id="n1", text="一个人也要好好吃饭"),
            ]
        )
        block = build_insight_materials_block([w], [])
        assert "comments:" in block
        for c in w.comments:
            assert c.text in block
        # 无快照 ⇒ 依赖快照的字段/说明一律不出现（不冒充）
        assert "consensus=" not in block
        assert "summary_vs_raw_note=" not in block
        assert "comments_analyzed_lower_bound=" not in block


# ── 断言 13 · material_gate 洞察分支（P2 · 2.4）──────────────────────────────


class TestMaterialGateInsightBranch:
    """⚠️ 2.4：仅在 insight 分支换对标物；创作路径行为**不变**。"""

    def _brief(self):
        from app.models.schemas import ResearchBrief

        return ResearchBrief(
            status="ready",
            assistant_reply="好的，我们看看独居生活。",
            task_goal="了解独居青年的真实困扰",
            creation_goal="写一篇独居生活分享",
            subject="独居生活",
            search_keywords=["独居"],
        )

    def test_insight_prompt_has_no_creation_goal(self):
        """⭐ 洞察 prompt **不含创作目标**（对标物 = 研究问题 + 主题范围）。"""
        from app.services.research.material_gate import INSIGHT_PROMPT_PATH

        text = INSIGHT_PROMPT_PATH.read_text(encoding="utf-8")
        assert "creation_goal" not in text
        assert "{task_goal}" in text
        assert "{subject}" in text

    def test_creation_prompt_unchanged(self):
        """⚠️ 创作 prompt **仍含** `creation_goal`（行为不变）。"""
        from app.services.research.material_gate import PROMPT_PATH

        text = PROMPT_PATH.read_text(encoding="utf-8")
        assert "{creation_goal}" in text

    def test_insight_vars_exclude_creation_goal(self):
        """洞察分支的 prompt 变量**不含** `creation_goal`。"""
        from app.services.research.material_gate import _insight_brief_block

        vars_ = _insight_brief_block(self._brief())
        assert "creation_goal" not in vars_
        assert vars_["task_goal"] == "了解独居青年的真实困扰"
        assert vars_["subject"] == "独居生活"

    def test_creation_vars_include_creation_goal(self):
        """创作分支的 prompt 变量**仍含** `creation_goal`（行为不变）。"""
        from app.services.research.material_gate import _brief_block

        vars_ = _brief_block(self._brief())
        assert vars_["creation_goal"] == "写一篇独居生活分享"

    def test_insight_branch_uses_insight_prompt(self):
        """⭐ 洞察分支 ⇒ **实际使用**洞察 prompt 文件。"""
        from app.services.research.material_gate import evaluate_note_llm

        captured = {}

        def _fake_invoke(vars_):
            captured.update(vars_)
            return {
                "status": "ok",
                "direction_level": "high",
                "reason": "提供了具体经历",
                "evidence": "一个人住两年",
            }

        ev = evaluate_note_llm(
            brief=self._brief(),
            note_id="n1",
            title="独居第三年",
            raw_content="一个人住两年，最难的不是省钱。",
            invoke_fn=_fake_invoke,
            research_path="insight",
        )
        assert ev.status == "ok"
        # 洞察分支的变量里没有 creation_goal
        assert "creation_goal" not in captured
        assert captured["task_goal"] == "了解独居青年的真实困扰"

    def test_creation_branch_uses_creation_prompt(self):
        """⚠️ 创作分支（**不传** research_path）⇒ 变量仍含 `creation_goal`。"""
        from app.services.research.material_gate import evaluate_note_llm

        captured = {}

        def _fake_invoke(vars_):
            captured.update(vars_)
            return {
                "status": "ok",
                "direction_level": "high",
                "reason": "提供了具体经历",
                "evidence": "一个人住两年",
            }

        ev = evaluate_note_llm(
            brief=self._brief(),
            note_id="n1",
            title="独居第三年",
            raw_content="一个人住两年，最难的不是省钱。",
            invoke_fn=_fake_invoke,
        )
        assert ev.status == "ok"
        assert captured["creation_goal"] == "写一篇独居生活分享"

    def test_creation_path_same_as_explicit_creation(self):
        """⚠️ 不传路径 与 显式传 `creation` ⇒ **结果完全相同**（零回归）。"""
        from app.services.research.material_gate import evaluate_note_llm

        def _fake_invoke(vars_):
            return {
                "status": "ok",
                "direction_level": "medium",
                "reason": "r",
                "evidence": "e",
            }

        a = evaluate_note_llm(
            brief=self._brief(),
            note_id="n1",
            title="t",
            raw_content="一个人住两年。",
            invoke_fn=_fake_invoke,
        )
        b = evaluate_note_llm(
            brief=self._brief(),
            note_id="n1",
            title="t",
            raw_content="一个人住两年。",
            invoke_fn=_fake_invoke,
            research_path="creation",
        )
        assert a.direction_level == b.direction_level
        assert a.reason == b.reason


# ── 断言 14 · research_topics_service 旁路的**真实链路**（P2 · 2.0a）───────
#
# ⚠️ 这条路径**绕过** `/local-crawl` 路由 ⇒ 路由层的守卫够不到。
# ⇒ 必须在**服务层**拦截（已修）⇒ 本组断言用**真实链路**（`crawl_fn` 注入）
#    验证「实际构造出的 request」已被剥离。


class TestTopicsServiceBypassRealChain:
    """⚠️ 真实链路验证：洞察会话走 `research_topics_service` 时，
    参考档案与 CreatorMemory **确实**已被剥离。

    ⚠️ 用 `crawl_fn` 注入捕获**真实构造**的 request（不是 mock 掉整个函数）。
    """

    def _session(self, **kw):
        from app.models.schemas import ResearchBrief

        brief = ResearchBrief(
            status="ready",
            assistant_reply="好的。",
            task_goal="了解独居生活",
            creation_goal="写独居内容",
            subject="独居生活",
            search_keywords=["独居"],
        )
        base = {
            "research_session_id": "a1b2c3d4e5f60718",
            "stage": "running",
            "research_brief": brief.model_dump(mode="json"),
            "material_refs": {"run_id": None, "run_ids": [], "note_ids": [], "notes": []},
            "research_path": "insight",
        }
        base.update(kw)
        return base

    async def _capture(self, session):
        """跑一次真实 `_start_crawl`，返回捕获到的 request。"""
        import asyncio

        from app.models.schemas import SearchCrawlResponse
        from app.services.research import research_topics_service as svc

        captured = {}

        async def _crawl_fn(request):
            captured["req"] = request
            return SearchCrawlResponse(
                status="ok",
                target_count=len(request.keywords or []),
                count=0,
                used_keywords=list(request.keywords or []),
                items=[],
                effective_search_keywords=list(request.keywords or []),
            )

        await svc._start_crawl(session, crawl_fn=_crawl_fn)
        # ⚠️ `submit_crawl_run` 用 `asyncio.create_task` 起后台任务 ⇒
        #    `_start_crawl` 返回时任务**还没跑** ⇒ 需让出控制权等它执行。
        for _ in range(50):
            if "req" in captured:
                break
            await asyncio.sleep(0.02)
        return captured.get("req")

    # ⚠️ 项目**没有** pytest-asyncio ⇒ 沿用既有惯例 `asyncio.run`（见
    #    test_creator_reference_stage1.py / test_opencli_deepfetch_limits.py）。

    def test_insight_session_strips_creator_reference(self):
        """⭐ 洞察会话 ⇒ 真实构造的 request 里**没有**参考档案。"""
        import asyncio

        # 在 session 的 brief 里放一个参考档案（模拟历史注入）
        session = self._session()
        brief = dict(session["research_brief"])
        brief["creator_memory_context"] = "本人账号既往经验：写过独居选题"
        brief["creator_memory_ids"] = ["m1"]
        session["research_brief"] = brief

        req = asyncio.run(self._capture(session))
        assert req is not None, "未捕获到 request（链路可能变了）"
        assert req.creator_reference_profile_id is None
        assert req.use_creator_memory is False
        assert req.selected_memory_ids is None
        assert req.current_direction_ids is None

    def test_insight_session_request_carries_path(self):
        """⭐ 真实 request 必须带 `research_path='insight'`（否则守卫识别不出）。"""
        import asyncio

        session = self._session()
        req = asyncio.run(self._capture(session))
        assert req is not None
        assert req.research_path == "insight"

    def test_creation_session_keeps_creator_memory(self):
        """⚠️ 创作会话 ⇒ CreatorMemory **原样保留**（零回归硬约束）。"""
        import asyncio

        session = self._session(research_path="creation")
        brief = dict(session["research_brief"])
        brief["creator_memory_context"] = "本人账号既往经验"
        brief["creator_memory_ids"] = ["m1"]
        session["research_brief"] = brief

        req = asyncio.run(self._capture(session))
        assert req is not None
        # ⚠️ 创作路径 ⇒ brief 里的注入痕迹**不被清除**
        brief_out = req.research_brief
        assert brief_out is not None
        ctx = (
            brief_out.get("creator_memory_context")
            if isinstance(brief_out, dict)
            else getattr(brief_out, "creator_memory_context", "")
        )
        assert ctx == "本人账号既往经验"

    def test_creation_session_defaults_to_creation_path(self):
        """⚠️ **旧会话**（无 `research_path` 字段）⇒ 缺省 `creation`（向后兼容）。"""
        import asyncio

        session = self._session()
        session.pop("research_path", None)
        req = asyncio.run(self._capture(session))
        assert req is not None
        assert req.research_path == "creation"



# ── 断言 16 · 计数与文字一致性（P2 · 2.8 · 额外注意 1）────────────────────


class TestEvidenceCoverageConsistency:
    """⭐ 「结论文字引用了没有证据支撑的笔记」必须被**显式披露**。

    ⚠️ 实测发现：模型在 `why` 里引用了 2 篇笔记，但只给 1 篇提供了证据
    ⇒ 后端重算的 `note_count = 1` ⇒ 与文字自相矛盾。
    """

    def _detect(self, *, declared, covered, fields):
        from app.services.research.research_synthesis import (
            detect_evidence_coverage_mismatch,
        )

        return detect_evidence_coverage_mismatch(
            declared_note_ids=declared,
            evidence_note_ids=covered,
            fields=fields,
        )

    def test_detects_why_referencing_uncovered_note(self):
        """⭐ `why` 提到 n2，但只有 n1 有证据 ⇒ 必须检出。"""
        msg = self._detect(
            declared=["n1", "n2"],
            covered=["n1"],
            fields={"why": "笔记 n1 的正文提到 X；笔记 n2 的评论里也提到了 Y。"},
        )
        assert msg
        assert "n2" in msg

    def test_no_mismatch_when_all_covered(self):
        """全部有证据 ⇒ 不报。"""
        msg = self._detect(
            declared=["n1", "n2"],
            covered=["n1", "n2"],
            fields={"why": "笔记 n1 与笔记 n2 都提到了这件事。"},
        )
        assert msg == ""

    def test_uncovered_but_not_mentioned_no_mismatch(self):
        """⚠️ 声明了但没证据、且**文字没提到** ⇒ 不算文字冲突。"""
        msg = self._detect(
            declared=["n1", "n2"],
            covered=["n1"],
            fields={"why": "笔记 n1 的正文提到 X。"},
        )
        assert msg == ""




# ── 断言 17 · 洞察结果物理隔离 + 证据下钻（P2 · 2.8 / 2.9）──────────────


class TestInsightIsolationAndDrilldown:
    """⭐ 洞察结果与创作结果**物理隔离**；洞察证据能**正确下钻**。"""

    def test_session_stores_exploration_report_separately(self):
        """⭐ `exploration_report` 与 `research_topics` 是**两个独立字段**。"""
        from app.models.schemas import ResearchSessionRecord

        fields = set(ResearchSessionRecord.model_fields)
        assert "exploration_report" in fields
        assert "research_topics" in fields

    def test_drilldown_unsupported_on_insight_path(self):
        """⚠️ 洞察下钻**暂不支持**：明确报错，不返回空结果，也不回退旧报告。"""
        from app.services.research.research_read_service import _result_container

        session = {
            "research_path": "insight",
            "exploration_report": {"findings": [{"finding_id": "ef_01"}]},
        }
        with pytest.raises(KeyError) as exc:
            _result_container(session)
        assert "insight_evidence_drilldown_unsupported" in str(exc.value)

    def test_drilldown_reads_creation_container(self):
        """⚠️ 创作路径 ⇒ 仍读 `research_topics`（行为不变）。"""
        from app.services.research.research_read_service import _result_container

        session = {"research_path": "creation", "research_topics": {"findings": []}}
        container, name = _result_container(session)
        assert name == "research_topics"

    def test_creation_session_cannot_reach_insight_report(self):
        """⭐ 创作会话 ⇒ **看不到**洞察报告（物理隔离）。"""
        from app.services.research.research_read_service import _result_container

        session = {
            "research_path": "creation",
            "research_topics": {"findings": []},
            "exploration_report": {"findings": [{"finding_id": "ef_01"}]},
        }
        container, name = _result_container(session)
        assert name == "research_topics"
        # ⇒ 洞察的 finding_id 不在创作结果里
        ids = {f.get("finding_id") for f in container.get("findings") or []}
        assert "ef_01" not in ids

    def test_insight_session_cannot_reach_creation_topics(self):
        """⭐ 洞察会话 ⇒ **看不到**创作研究结果（即使两者都存在）。"""
        from app.services.research.research_read_service import _result_container

        session = {
            "research_path": "insight",
            "exploration_report": {"findings": [{"finding_id": "ef_01"}]},
            "research_topics": {"findings": [{"finding_id": "rf_01"}]},
        }
        # 洞察路径不返回任何容器 ⇒ 创作结果不可能泄漏进来。
        with pytest.raises(KeyError):
            _result_container(session)

    def test_prompt_version_differs_by_path(self):
        """⭐ 洞察路径 ⇒ 记录**洞察** prompt 版本；创作 ⇒ 创作版本。"""
        from app.services.research.material_gate import (
            INSIGHT_PROMPT_VERSION,
            PROMPT_VERSION,
        )

        assert INSIGHT_PROMPT_VERSION != PROMPT_VERSION
        assert "insight" in INSIGHT_PROMPT_VERSION

    def test_bundle_to_work_maps_author(self):
        """⭐ `bundle_to_work` 必须映射 `author`（否则作者数恒为 0）。"""
        from app.models.schemas import NoteBundle
        from app.services.research.research_synthesis import bundle_to_work

        bundle = NoteBundle.model_validate(
            {
                "note_id": "n1",
                "url": "https://example.com/n1",
                "title": "t",
                "author": "莱茵河畔的咨询师Cheryl",
                "raw_content": "正文内容",
            }
        )
        work = bundle_to_work(bundle)
        assert work.author == "莱茵河畔的咨询师Cheryl"

    def test_bundle_to_work_author_missing_is_none(self):
        """⚠️ Bundle 缺 `author` ⇒ `None`（**不推断**）。"""
        from app.models.schemas import NoteBundle
        from app.services.research.research_synthesis import bundle_to_work

        bundle = NoteBundle.model_validate(
            {
                "note_id": "n1",
                "url": "https://example.com/n1",
                "title": "t",
                "raw_content": "正文内容",
            }
        )
        assert bundle_to_work(bundle).author is None


