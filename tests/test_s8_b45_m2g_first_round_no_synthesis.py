# -*- coding: utf-8 -*-
"""S8 批次 4.5 · M2-g：第一轮**不产生**正式 Findings。

## 新产品流程

| 轮次 | 做什么 | 有正式 Findings 吗？ |
|---|---|---|
| **第一轮（摸底与方向选择）** | 摸底采集 → 分析素材 → **Agent 给方向** → 用户选方向 | ❌ **不产生** |
| **第二轮（定向研究）** | Agent 派生方向性检索词 → 用户确认 → 定向采集 → 正式 Findings | ✅ 产生 |

## 本文件覆盖

- 后端守卫：无方向 ⇒ `run_research` **不综合**（不产生 `research_topics`）
- 后端守卫：**有方向** ⇒ 正常综合
- 第一轮**不写** `deep_dive` 标记（无写稿资格）
- **老会话豁免**（批次 2 之前创建的会话不被新守卫拦死）
- ⚠️ **新会话豁免漏洞**（批次 2 之后创建但未授权的新会话**不得**豁免）
- 「用户显式选择仅用已选样本去写稿」路径不被误伤
- ⚠️ **判据边界**（2026-12-01 修正守卫后新增）：
  - `stage='evidence_ready'` 但**无 targeted 材料** ⇒ 仍是第一轮 ⇒ **拦截**
  - 第二轮**零新增笔记**（成功但无新 targeted 材料）⇒ **不得误拦**

## ⚠️ 与 M2-a 的边界

M2-a 只做「两个状态的判定」；M2-g 只做「第一轮不综合」。
两者通过 `creation_commit` 共享口径。
"""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path

import pytest

from app.services.research import creation_commit as cc
from app.services.research import research_topics_service as rts
from app.services.research import session_store


# ══ ① 老会话 vs 新会话的判据 ══════════════════════════════════════════


def test_legacy_session_detection():
    """⚠️ 老会话 = **没有** `research_authorization` 这个键。"""
    legacy = {"research_brief": {"subject": "x"}, "material_refs": {"note_ids": ["n1"]}}
    assert cc.is_legacy_session(legacy) is True


def test_new_session_with_null_auth_is_not_legacy():
    """⚠️ **关键**：新会话的 `research_authorization` 值是 `None`，
    但**键存在** ⇒ **不是**老会话。

    ⇒ 这是「老会话豁免」不误伤新会话的根本保证。
    """
    new_sess = {"research_authorization": None, "research_task_id": None}
    assert cc.is_legacy_session(new_sess) is False


def test_real_new_session_is_not_legacy():
    """真实 `create_session` 产出的会话 ⇒ 不是老会话。"""
    sess = session_store.create_session(user_goal_raw="写小王子")
    assert cc.is_legacy_session(sess) is False


def test_legacy_session_exempt_from_write_readiness():
    """老会话 ⇒ 豁免写稿就绪门禁（批次 4 既定原则）。"""
    legacy = {
        "research_brief": {"subject": "x", "creation_goal": "写一篇"},
        "intent_pack": {"confirmed_title": "旧标题"},
        "material_refs": {"note_ids": ["n1"]},
    }
    ok, reason = cc.resolve_write_readiness(legacy)
    assert ok is True
    assert reason == "ok"


def test_new_session_not_exempt_from_write_readiness():
    """⚠️ **回归防护**：新会话（未授权）**不得**被当成老会话豁免。

    这是 M2-a 引入的真实漏洞：
    判据曾是「没有任务身份」，但新会话在授权之前也没有任务身份
    ⇒ 新会话会绕过全部写稿门禁。
    """
    sess = session_store.create_session(user_goal_raw="写小王子")
    sess["research_brief"] = {"subject": "x", "creation_goal": "写一篇"}
    sess["intent_pack"] = {"confirmed_title": "角色动机"}
    sess["material_refs"] = {"note_ids": ["n1"]}

    assert cc.is_legacy_session(sess) is False
    ok, reason = cc.resolve_write_readiness(sess)
    assert ok is False, "新会话不得被豁免"
    assert reason in ("no_direction", "unknown_task", "stale_commitment")


# ══ ② 用户显式跳过第二轮 ═════════════════════════════════════════════


def test_allow_write_with_samples_bypasses_second_round():
    """⚠️ **回归防护**：用户显式选「仅用已选样本去写稿」⇒ 不得被拦死。

    用户已主动放弃第二轮 ⇒ 强迫他跑第二轮是在违背他的明确选择。
    """
    sess = {
        "research_authorization": {"granted": True, "task_id": "T1"},
        "research_task_id": "T1",
        "research_brief": {"subject": "x", "creation_goal": "写一篇"},
        "intent_pack": {
            "confirmed_title": "角色动机",
            "creation_commit_task_id": "T1",
            "allow_write_with_samples": True,
        },
        "material_refs": {"note_ids": ["n1"]},
    }
    ok, reason = cc.resolve_write_readiness(sess)
    assert ok is True
    assert reason == "ok"


# ══ ③ 后端守卫：第一轮不综合 ═══════════════════════════════════════════


def _research_session(
    monkeypatch,
    *,
    direction: str,
    task_id: str = "T1",
    legacy: bool = False,
    stage: str = "",
    notes: list | None = None,
    first_round: bool | None = None,
):
    """造一个可跑 `run_research` 的 session（stub 掉落盘）。

    ⚠️ **不用** `create_session` —— `run_research` 只调 `load_session` / `patch_session`。
    ⇒ 必须**直接**把 session 放进 stub 存储，否则 `load_session` 返回空 dict。

    ⚠️ `notes` 用于构造 `material_refs.notes`（含 `crawl_phase`）——
    这是 M2-g 守卫「肯定法」的判据依据。
    """
    sid = "testsession01"
    rec = {
        "research_session_id": sid,
        "research_brief": {
            "status": "ready",
            "subject": "小王子",
            "domain": "读书",
            "task_goal": "写一篇",
            "content_angle": "",
            "search_keywords": ["小王子"],
            "material_mode": "reuse",
        },
        "stage": "materials_ready",
        "research_authorization": {"granted": True, "task_id": task_id},
        "research_task_id": task_id,
        "material_refs": {"note_ids": ["n1", "n2"], "notes": notes if notes is not None else []},
        "intent_pack": {},
        "run_ids": [],
        "active_run_id": None,
        "messages": [],
    }
    if direction:
        rec["intent_pack"] = {
            "confirmed_title": direction,
            "creation_commit_task_id": task_id,
        }
        # ⚠️ **第二轮**：定向采集完成后 stage 是 `evidence_ready`
        rec["stage"] = "evidence_ready"
    else:
        # ⚠️ **第一轮**：摸底采集完成后，后端写的 stage 是 `sample_ready`
        #    （见 `routes_research_session.sync_run_materials`：
        #      `next_stage = "evidence_ready" if phase == "targeted" else "sample_ready"`）
        #    ⇒ 这是 M2-g 守卫的**权威判据**。
        rec["stage"] = "sample_ready"
    if stage:
        rec["stage"] = stage
    # ⚠️ 「第一轮」标记（后端在摸底采集完成时写入）
    if first_round is not None:
        rec["first_round"] = first_round
    if legacy:
        # ⚠️ 模拟**老会话**（批次 2 之前创建）⇒ **删掉** `research_authorization` 键
        rec.pop("research_authorization", None)
        rec["research_task_id"] = None

    sessions = {sid: rec}

    def _fake_load(session_id):
        return dict(sessions.get(session_id) or {})

    def _fake_patch(session_id, patch):
        rec2 = sessions.setdefault(session_id, {})
        rec2.update(patch or {})
        return dict(rec2)

    monkeypatch.setattr(session_store, "load_session", _fake_load)
    monkeypatch.setattr(session_store, "patch_session", _fake_patch)
    return sessions


def test_first_round_no_synthesis_without_direction(monkeypatch):
    """⚠️ **核心**：无方向（第一轮）⇒ **不产生**正式 Findings。"""
    sessions = _research_session(
        monkeypatch,
        direction="",
        first_round=True,   # ⚠️ 后端在摸底采集完成时写入的标记
    )
    sid = "testsession01"

    out = asyncio.run(rts.run_research(sid, task_id="T1"))

    assert out["status"] == "first_round_no_synthesis"
    assert out["research_topics"] is None, "第一轮不得产生研究结果"
    # ⚠️ 第一轮**不写** deep_dive ⇒ 没有写稿资格
    assert "deep_dive" not in sessions[sid]
    # ⚠️ 第一轮**不写** research_topics
    assert "research_topics" not in sessions[sid]


def test_second_round_synthesizes_with_direction(monkeypatch):
    """⚠️ **核心**：有方向（第二轮）⇒ 正常进入综合流程（不被守卫拦下）。"""
    sessions = _research_session(monkeypatch, direction="角色动机分析")
    sid = "testsession01"

    out = asyncio.run(rts.run_research(sid, task_id="T1"))

    # ⚠️ 不应被守卫拦下（可能因缺材料/LLM 而失败，但**不是** first_round_no_synthesis）
    assert out["status"] != "first_round_no_synthesis"


def test_legacy_session_not_blocked_by_first_round_guard(monkeypatch):
    """⚠️ **老会话豁免**：批次 2 之前创建的会话不该被第一轮守卫拦死。"""
    sessions = _research_session(monkeypatch, direction="", legacy=True)
    sid = "testsession01"

    out = asyncio.run(rts.run_research(sid, task_id=""))

    assert out["status"] != "first_round_no_synthesis", "老会话不得被第一轮守卫拦下"


# ══ ④ 判据边界（2026-12-01 守卫修正）═════════════════════════════════


def test_first_round_blocked_when_evidence_ready_without_targeted_material(monkeypatch):
    """⚠️ **关键边界**：`stage='evidence_ready'` 但**没有 targeted 材料**。

    ⚠️ `evidence_ready` **不是**「第二轮做完了」的可靠信号 ——
    `allow_write_with_samples` 路径也会写这个 stage。

    ⇒ 第一轮（无方向、无定向材料）**必须被拦**。
    """
    sessions = _research_session(
        monkeypatch,
        direction="",
        stage="evidence_ready",
        notes=[{"note_id": "n1", "crawl_phase": "exploratory"}],
        first_round=True,
    )
    sid = "testsession01"

    out = asyncio.run(rts.run_research(sid, task_id="T1"))

    assert out["status"] == "first_round_no_synthesis", (
        "仍在第一轮 ⇒ 必须拦截"
    )


def test_second_round_with_zero_new_notes_not_blocked(monkeypatch):
    """⚠️ **关键边界**：第二轮**零新增笔记**（成功但没采到新东西）。

    ⚠️ 不能因为「找不到新增 targeted 笔记」就把**成功的第二轮**误拦
    ⇒ 否则用户会以为研究失败、重复采集。

    ⚠️ **本场景 `notes` 里完全没有 targeted 条目** ——
    这正是「第二轮采不到新东西」的形态：
    定向采集成功执行了，但没新增笔记
    ⇒ `material_refs` 里不会留下新的 targeted 标记。

    ⇒ 靠判据④（**有已确认方向**）放行，而不是靠「有 targeted 材料」。
    """
    sessions = _research_session(
        monkeypatch,
        direction="角色动机分析",
        stage="evidence_ready",
        notes=[{"note_id": "n1", "crawl_phase": "exploratory"}],
    )
    sid = "testsession01"

    out = asyncio.run(rts.run_research(sid, task_id="T1"))

    assert out["status"] != "first_round_no_synthesis", (
        "第二轮零新增（有方向、无 targeted 条目）⇒ 不得被误拦"
    )



def test_allow_write_with_samples_not_blocked_by_guard(monkeypatch):
    """⚠️ **回归防护**：用户显式「仅用已选样本去写稿」⇒ 守卫不得拦。

    该路径**主动放弃**第二轮 ⇒ 拦它等于无视用户的明确选择。
    """
    sessions = _research_session(
        monkeypatch,
        direction="",
        stage="evidence_ready",
        notes=[{"note_id": "n1", "crawl_phase": "exploratory"}],
    )
    sid = "testsession01"
    sessions[sid]["intent_pack"]["allow_write_with_samples"] = True

    out = asyncio.run(rts.run_research(sid, task_id="T1"))

    assert out["status"] != "first_round_no_synthesis", (
        "用户显式跳过第二轮 ⇒ 守卫不得拦"
    )





def test_is_first_round_reads_marker_only():
    """⚠️ **单元级**：守卫判据 = **只读 `session.first_round` 标记**。"""
    base = {
        "research_authorization": {"granted": True, "task_id": "T1"},
        "stage": "sample_ready",
        "material_refs": {"notes": []},
        "intent_pack": {},
    }
    # 标记为 True ⇒ 第一轮
    sess = dict(base)
    sess["first_round"] = True
    assert cc.is_first_round(sess) is True, "标记 True ⇒ 第一轮"
    # 标记为 False ⇒ 不是第一轮
    sess = dict(base)
    sess["first_round"] = False
    assert cc.is_first_round(sess) is False, "标记 False ⇒ 不是第一轮"
    # ⚠️ **无标记** ⇒ 放行（保守：宁可白花成本，不可拦死用户）
    sess = dict(base)
    assert cc.is_first_round(sess) is False, "无标记 ⇒ 放行"


def test_is_first_round_ignores_other_signals():
    """⚠️ **单元级**：守卫**不**看 stage / 方向 / 材料 —— 只看标记。"""
    sess = {
        "research_authorization": {"granted": True, "task_id": "T1"},
        "stage": "evidence_ready",
        "intent_pack": {"confirmed_title": "某个方向"},
        "material_refs": {"notes": [{"note_id": "n1", "crawl_phase": "targeted"}]},
        "first_round": True,
    }
    assert cc.is_first_round(sess) is True, (
        "标记为 True 时，其他信号不得改变判定"
    )

def test_discovery_brief_does_not_depend_on_findings():
    """⚠️ 方向卡走独立路径，**不读** `research_topics.findings`。

    ⇒ 取消第一轮正式综合**不影响方向卡生成**。
    """
    src = Path(
        "app/services/research/discovery_brief_service.py"
    ).read_text(encoding="utf-8")
    assert "research_topics" not in src, "方向卡不得依赖 research_topics"
    assert "build_run_materials_block" in src, "方向卡基于 run 全量材料块"


def test_content_opportunity_does_not_depend_on_findings():
    """⚠️ 方向卡（机会卡）的数据源是**正文分析**，不是 Findings。"""
    src = Path("app/services/content_opportunity.py").read_text(encoding="utf-8")
    # ⚠️ `build_content_opportunities` 内不得读 `research_topics`
    assert "research_topics" not in src


# ══ ⑥ 前端：只读静态断言 ═══════════════════════════════════════════════


def test_frontend_only_triggers_synthesis_on_targeted_phase():
    """⚠️ 前端：只有 `targeted`（第二轮）才触发正式综合。"""
    html = Path("static/topic_research.html").read_text(encoding="utf-8")
    # ⚠️ `if (phase === 'targeted')` 出现两次：
    #    ① 渲染分支（2803 行）② 触发综合分支（2857 行）
    # ⇒ 用 `rindex` 取**最后一个**（触发综合的那个）。
    idx = html.rindex("if (phase === 'targeted')")
    block = html[idx : idx + 600]
    assert "runResearchAfterSync" in block, "第二轮必须触发正式综合"

    # ⚠️ 第一轮分支（渲染用的那个）里**不得**调用 runResearchAfterSync
    idx1 = html.index("if (phase === 'targeted')")
    block1 = html[idx1:idx]
    assert "runResearchAfterSync" not in block1, "第一轮不得触发正式综合"


def test_frontend_show_research_requires_direction():
    """⚠️ 前端：「开始研究」必须有方向（第二轮）才显示。"""
    js = Path("static/js/topic_research_core.js").read_text(encoding="utf-8")
    idx = js.index("const showResearch =")
    block = js[idx : idx + 700]
    assert "directionCommitted" in block, "「开始研究」必须要求已确认方向"


# ══ ⑦ 标记接线（后端权威点）═══════════════════════════════════════════


def test_sync_run_materials_writes_first_round_marker():
    """⚠️ **关键**：摸底采集完成 ⇒ 写 `first_round=True`。

    ⚠️ 这是守卫判据的**唯一来源** ——
    标记不写 ⇒ 守卫放行 ⇒ 第一轮会白花 LLM 成本。
    """
    from app.api import routes_research_session as rrs

    src = inspect.getsource(rrs.sync_run_materials)
    assert '"first_round"' in src, "sync_run_materials 必须写 first_round 标记"
    # ⚠️ 摸底（exploratory）⇒ True；定向（targeted）⇒ False
    assert 'phase != "targeted"' in src, (
        "标记取值必须按采集轮次区分：摸底=True，定向=False"
    )


def test_session_store_accepts_first_round_field():
    """⚠️ **关键**：`patch_session` 必须接受 `first_round` 字段。

    ⚠️ `patch_session` 是**白名单**机制 ⇒ 字段不在白名单里会被**静默丢弃**。
    """
    from app.services.research import session_store

    src = inspect.getsource(session_store.patch_session)
    assert "FIRST_ROUND_FIELD" in src, "patch_session 必须处理 first_round 字段"


def test_first_round_marker_round_trip():
    """⚠️ **端到端**：标记写入 → 守卫读到 → 第二轮清除 → 守卫放行。"""
    import json
    import tempfile
    from pathlib import Path

    from app.services.research import session_store

    tmp = Path(tempfile.mkdtemp())
    sid = "a1b2c3d4e5f60718"
    (tmp / f"{sid}.json").write_text(
        json.dumps(
            {
                "research_session_id": sid,
                "user_goal_raw": "标记接线",
                "stage": "created",
                "research_authorization": None,
                "research_task_id": None,
                "material_refs": {
                    "run_id": None, "run_ids": [], "note_ids": [], "notes": [],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # ⚠️ 直接验证 `patch_session` 落盘（不改模块级 SESSIONS_DIR ⇒ 不碰真实数据）
    import app.services.research.session_store as ss

    orig = ss.SESSIONS_DIR
    orig_loader = ss._load_session_unlocked
    ss.SESSIONS_DIR = tmp
    try:
        ss.patch_session(sid, {"first_round": True})
        s = ss.load_session(sid)
        assert s.get("first_round") is True, "第一轮标记未落盘"
        assert cc.is_first_round(s) is True, "守卫未读到第一轮标记"

        ss.patch_session(sid, {"first_round": False})
        s = ss.load_session(sid)
        assert s.get("first_round") is False, "第二轮未清除标记"
        assert cc.is_first_round(s) is False, "守卫未放行第二轮"
    finally:
        ss.SESSIONS_DIR = orig
        ss._load_session_unlocked = orig_loader


# ══ ⑧ 第一轮特化 · 后端透传 ═══════════════════════════════════════════


def test_session_schema_exposes_first_round_field():
    """⚠️ **关键**：API 必须把 `first_round` 透传给前端。

    ⚠️ `ResearchSessionRecord` 是 Pydantic 模型 ——
    **未声明的字段会被静默丢弃** ⇒ 不加这一行，前端永远拿不到标记。
    """
    from app.models.schemas import ResearchSessionRecord

    rec = ResearchSessionRecord(
        research_session_id="a1b2c3d4e5f60718",
        stage="created",
        first_round=True,
    )
    dumped = rec.model_dump(mode="json")
    assert "first_round" in dumped, "first_round 必须在 schema 里声明"
    assert dumped["first_round"] is True

    # ⚠️ 缺省 = None（老会话）⇒ 前端按「不特化」处理
    rec2 = ResearchSessionRecord(
        research_session_id="a1b2c3d4e5f60718",
        stage="created",
    )
    assert rec2.model_dump(mode="json").get("first_round") is None


def test_sync_run_materials_response_carries_first_round():
    """⚠️ **关键**：`sync_run_materials` 的响应 session 必须带标记。

    ⚠️ 前端在采集完成后 `session = sync.session` ⇒ 标记即刻生效。
    """
    import inspect

    from app.api import routes_research_session as rrs

    resp_src = inspect.getsource(rrs.SyncRunMaterialsResponse)
    assert "session: ResearchSessionRecord" in resp_src, (
        "响应必须用 ResearchSessionRecord（带 first_round 字段）"
    )


# ══ ⑨ deep_dive 透传（修复「写稿入口永远不亮」）══════════════════════════


def test_session_schema_exposes_deep_dive_field():
    """⚠️ **关键**：API 必须把 `deep_dive` 透传给前端。

    ## 缺陷回顾
    `ResearchSessionRecord` 是 Pydantic 模型 —— **未声明的字段被静默丢弃**
    ⇒ 前端 `session.deep_dive` 永远是 `undefined`
    ⇒ `isWriteReady` 永远判「第二轮没做」
    ⇒ **「准备去写稿」交付卡永远不出现**（跑完第二轮反而不能交稿）。

    ## 修复
    在 schema 里声明 `deep_dive: Optional[Dict[str, Any]] = None`。
    """
    from app.models.schemas import ResearchSessionRecord

    rec = ResearchSessionRecord(
        research_session_id="a1b2c3d4e5f60718",
        stage="created",
        deep_dive={
            "task_id": "T1",
            "direction": "狐狸这个角度",
            "result_version": "v1",
            "completed_at": "2026-12-01T00:00:00",
        },
    )
    dumped = rec.model_dump(mode="json")
    assert "deep_dive" in dumped, "deep_dive 必须在 schema 里声明"
    assert dumped["deep_dive"]["direction"] == "狐狸这个角度"

    # ⚠️ 缺省 = None（还没跑第二轮）⇒ 前端按「不就绪」处理
    rec2 = ResearchSessionRecord(
        research_session_id="a1b2c3d4e5f60718",
        stage="created",
    )
    assert rec2.model_dump(mode="json").get("deep_dive") is None


def test_deep_dive_transparent_enables_write_ready():
    """⚠️ **端到端**：deep_dive 透传后 ⇒ 前后端都判「写稿就绪」。"""
    from app.models.schemas import ResearchSessionRecord
    from app.services.research import creation_commit as cc

    sess = {
        "research_session_id": "a1b2c3d4e5f60718",
        "stage": "confirmed",
        "research_authorization": {"granted": True, "task_id": "T1"},
        "research_task_id": "T1",
        "research_brief": {
            "status": "ready",
            "subject": "小王子",
            "task_goal": "研究小王子里的狐狸形象",
            "search_keywords": ["小王子", "狐狸"],
        },
        "intent_pack": {
            "confirmed_title": "狐狸这个角度",
            "creation_commit_task_id": "T1",
        },
        "material_refs": {"note_ids": ["n1"], "notes": []},
        "first_round": False,
        "deep_dive": cc.mark_deep_dive_done(
            task_id="T1",
            direction="狐狸这个角度",
            result_version="v1",
            completed_at="2026-12-01T00:00:00",
        ),
    }

    # ① 透传后仍在
    api_sess = ResearchSessionRecord.model_validate(sess).model_dump(mode="json")
    assert api_sess.get("deep_dive"), "透传后 deep_dive 不得丢失"

    # ② 后端判就绪
    ok, reason = cc.resolve_write_readiness(api_sess)
    assert ok is True, f"后端应判就绪，实际 reason={reason}"
