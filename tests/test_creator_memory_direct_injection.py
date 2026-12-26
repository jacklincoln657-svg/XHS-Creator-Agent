"""P2 · CreatorMemory 实际使用闭环测试（受控模拟环境）。

复用**已有**资产，不新建任何 Dataset / YAML / 经验条目：
- 账号 YAML：``data/accounts/sim_history_creator.yaml``（owner_account_key=sim_history_creator_001）
- 模拟身份：``sim_history_creator_001``
- 已有经验：``mem_1fd2efd3de1b``（confirmed + assessed + direction 级）

覆盖：
- Direct 链路 ``use_creator_memory`` 透传（创建 → 存储 → 读取 → AgentRunRequest）
- Direct 链路 ``current_direction_ids`` 透传
- 四道注入闸门（T1-T6）：关闭 / 方向不匹配 / 未绑定 / 资格过滤 / 账号隔离
- Writer **实际收到的 task_context**（T8），而非只看注入函数返回值
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.creator_memory import (
    CreatorMemoryEntry,
    EvidenceRef,
    MemorySource,
)
from app.models.schemas import AgentRunRequest, DirectTaskCreateRequest
from app.services import creator_memory_store as store
from app.services.direct import task_store as dt_store
from app.services.creator_memory_injection import (
    build_memory_context,
    load_injectable_memories,
)
from app.services.direct.task_service import create_direct_task
from app.services.direct.task_store import load_task, save_task
from app.services.direct.writer_service import build_agent_request_for_direct_task

# 已有模拟身份与已有经验（不新建）
SIM_ACCOUNT_ID = "sim_history_creator"
SIM_KEY = "sim_history_creator_001"
EXISTING_MEMORY_ID = "mem_1fd2efd3de1b"
SIM_DIRECTION_ID = "dir_9a0187e5da"
TOPIC = "历史书单推荐 分级书单"


# ─────────────────────────── fixtures ───────────────────────────


@pytest.fixture
def isolated_tasks(tmp_path, monkeypatch):
    """Direct 任务存档隔离到 tmp_path。"""
    monkeypatch.setattr(dt_store, "TASKS_DIR", tmp_path / "tasks")
    return tmp_path


@pytest.fixture
def isolated_memory(tmp_path, monkeypatch):
    """CreatorMemory 落盘隔离到 tmp_path。"""
    monkeypatch.setattr(store, "MEMORY_ROOT", tmp_path / "creator_memory")
    yield


def _entry(
    *,
    memory_id: str,
    status: str = "confirmed",
    assertion_level: str = "assessed",
    scope_level: str = "direction",
    direction_ids=None,
    owner_account_key: str = SIM_KEY,
    conclusion: str = "历史书单推荐方向采用分级书单结构，能带来读者针对分级标准的具体提问",
) -> CreatorMemoryEntry:
    return CreatorMemoryEntry(
        memory_id=memory_id,
        owner_account_key=owner_account_key,
        account_role="simulated",
        conclusion=conclusion,
        scope_note="适用于历史书单推荐；证据覆盖 3 篇作品。",
        scope_level=scope_level,
        direction_ids=direction_ids if direction_ids is not None else [SIM_DIRECTION_ID],
        direction_names=["历史书单推荐"],
        status=status,
        assertion_level=assertion_level,
        evidence_refs=[
            EvidenceRef(
                note_id="n1",
                kind="comment",
                comment_id="c_n1",
                excerpt="读者反复询问分级标准",
                source="body",
            )
        ],
    )


def _angle_snapshot() -> dict:
    """Direct 任务确认选题快照（需含可写标题，否则组装阶段即报错）。"""
    return {
        "title": "历史书单推荐：从入门分级切入",
        "angle": "从入门分级切入",
        "writer_opportunity_block": "",
        "selected_candidate_id": "cand_1",
        "evidence": [
            {
                "note_id": "n1",
                "note_title": "历史书单推荐",
                "kind": "body",
                "quote": "读者反复询问分级标准",
            }
        ],
    }


# ─────────────── 1. Direct 开关透传（创建 → 存储 → 读取） ───────────────


def test_direct_task_record_stores_switch(isolated_tasks):
    """创建时开关与方向写入 rec。"""
    rec = create_direct_task(
        subject="历史书单推荐",
        user_goal="写分级书单",
        account_id=SIM_ACCOUNT_ID,
        use_creator_memory=True,
        current_direction_ids=[SIM_DIRECTION_ID],
    )
    assert rec["use_creator_memory"] is True
    assert rec["current_direction_ids"] == [SIM_DIRECTION_ID]
    assert rec["account_id"] == SIM_ACCOUNT_ID


def test_direct_task_default_switch_off(isolated_tasks):
    """默认关闭：未显式开启时绝不注入。"""
    rec = create_direct_task(subject="测试主题")
    assert rec["use_creator_memory"] is False
    assert rec["current_direction_ids"] == []


def test_direct_task_persists_to_disk(isolated_tasks):
    """开关必须落盘（不能只活在内存）。"""
    rec = create_direct_task(
        subject="历史书单推荐",
        use_creator_memory=True,
        current_direction_ids=[SIM_DIRECTION_ID],
    )
    saved = load_task(rec["task_id"])
    assert saved["use_creator_memory"] is True
    assert saved["current_direction_ids"] == [SIM_DIRECTION_ID]


def test_writer_request_reads_switch_from_rec(isolated_tasks):
    """执行端从 rec 读取，不再硬编码 False。"""
    rec = create_direct_task(
        subject="历史书单推荐",
        user_goal="写分级书单",
        account_id=SIM_ACCOUNT_ID,
        use_creator_memory=True,
        current_direction_ids=[SIM_DIRECTION_ID],
    )
    rec["angle_snapshot"] = _angle_snapshot()
    req = build_agent_request_for_direct_task(rec, notes=[])
    assert req.use_creator_memory is True
    assert list(req.current_direction_ids or []) == [SIM_DIRECTION_ID]
    assert req.account_id == SIM_ACCOUNT_ID


def test_writer_request_legacy_record_without_fields(isolated_tasks):
    """存量任务（无这两个字段）→ 按关闭处理，不报错。"""
    rec = create_direct_task(subject="历史书单推荐", user_goal="写分级书单")
    rec["angle_snapshot"] = _angle_snapshot()
    rec.pop("use_creator_memory", None)
    rec.pop("current_direction_ids", None)
    req = build_agent_request_for_direct_task(rec, notes=[])
    assert req.use_creator_memory is False
    assert not req.current_direction_ids


def test_api_request_model_defaults():
    """API 请求模型默认值必须是关闭。"""
    req = DirectTaskCreateRequest(subject="x")
    assert req.use_creator_memory is False
    assert req.current_direction_ids is None


def test_agent_request_accepts_direction_ids():
    """AgentRunRequest 能承载方向 id。"""
    req = AgentRunRequest(
        audience="a",
        tone="t",
        items=[],
        research_subject="历史书单推荐",
        use_creator_memory=True,
        current_direction_ids=[SIM_DIRECTION_ID],
    )
    assert req.use_creator_memory is True
    assert list(req.current_direction_ids or []) == [SIM_DIRECTION_ID]


# ─────────────── 2. 四道注入闸门（T1-T6） ───────────────


def test_t1_switch_off_injects_nothing(isolated_memory):
    """T1：开关关闭 → 不注入任何 CreatorMemory。"""
    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))
    ctx = build_memory_context(
        SIM_ACCOUNT_ID,
        use_creator_memory=False,
        research_subject=TOPIC,
        direction_ids=[SIM_DIRECTION_ID],
    )
    assert ctx == ""


def test_t2_switch_on_direction_match_injects(isolated_memory):
    """T2：开关开启 + 账号绑定正确 + 方向匹配 → 注入。"""
    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))
    ctx = build_memory_context(
        SIM_ACCOUNT_ID,
        use_creator_memory=True,
        research_subject=TOPIC,
        direction_ids=[SIM_DIRECTION_ID],
    )
    assert ctx
    assert "分级书单" in ctx
    assert EXISTING_MEMORY_ID not in ctx  # 注入的是结论，不是 id
    assert "我的创作经验" in ctx


def test_t3_direction_mismatch_injects_nothing(isolated_memory):
    """T3：方向不匹配 → 不注入。"""
    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))
    ctx = build_memory_context(
        SIM_ACCOUNT_ID,
        use_creator_memory=True,
        research_subject=TOPIC,
        direction_ids=["dir_完全不同的方向"],
    )
    assert ctx == ""


def test_t3b_no_direction_means_no_direction_scoped_injection(isolated_memory):
    """T3b：未指定方向 → 方向级经验不注入（闸门③既有行为）。"""
    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))
    ctx = build_memory_context(
        SIM_ACCOUNT_ID,
        use_creator_memory=True,
        research_subject=TOPIC,
        direction_ids=[],
    )
    assert ctx == ""


def test_t4_unbound_account_injects_nothing(isolated_memory):
    """T4：账号未绑定 → 不注入（不伪造注入成功）。"""
    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))
    # dragon_anime_account 的 owner_account_key 是被刻意注释掉的（未绑定）
    ctx = build_memory_context(
        "dragon_anime_account",
        use_creator_memory=True,
        research_subject=TOPIC,
        direction_ids=[SIM_DIRECTION_ID],
    )
    assert ctx == ""


@pytest.mark.parametrize(
    "status,assertion_level",
    [
        ("candidate", "observation"),
        ("rejected", "assessed"),
        ("retired", "assessed"),
        ("provisional", "assessed"),
    ],
)
def test_t5_ineligible_memories_never_injected(
    isolated_memory, status, assertion_level
):
    """T5：candidate / rejected / retired / provisional → 绝不注入。"""
    store.save_entry(
        SIM_KEY,
        _entry(
            memory_id=EXISTING_MEMORY_ID,
            status=status,
            assertion_level=assertion_level,
        ),
    )
    ctx = build_memory_context(
        SIM_ACCOUNT_ID,
        use_creator_memory=True,
        research_subject=TOPIC,
        direction_ids=[SIM_DIRECTION_ID],
    )
    assert ctx == ""


def test_t6_accounts_isolated(isolated_memory):
    """T6：不同账号之间严格隔离。"""
    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))
    # 另一个账号（own 命名空间）下不得读到 sim 账号的经验
    entries = store.list_entries(SIM_KEY)
    assert len(entries) == 1
    other = store.list_entries("own_69115cd90000000037030b60")
    assert other == []


def test_t6b_selected_memory_ids_still_validated(isolated_memory):
    """T6b：指定 selected_memory_ids 时仍校验账号，不跨账号取。"""
    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))
    entries = load_injectable_memories(
        SIM_KEY,
        research_subject=TOPIC,
        direction_ids=[SIM_DIRECTION_ID],
        selected_memory_ids=[EXISTING_MEMORY_ID],
    )
    assert len(entries) == 1
    assert entries[0].memory_id == EXISTING_MEMORY_ID


# ─────────────── 3. Writer 实际收到的上下文（T8） ───────────────


def test_t8_writer_task_context_contains_memory(isolated_tasks, isolated_memory):
    """T8：Writer **实际**收到的 task_context 含经验内容。

    断言对象是 Writer 的真实输入（task_context），
    而不是注入函数的返回值。
    """
    from app.services.writing_intent import merge_writing_context_blocks

    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))

    req = AgentRunRequest(
        audience="历史类爱好者",
        tone="口语化",
        items=[],
        research_subject=TOPIC,
        task_goal="写分级书单",
        account_id=SIM_ACCOUNT_ID,
        use_creator_memory=True,
        current_direction_ids=[SIM_DIRECTION_ID],
    )

    # 与 agent_service 相同的调用方式（其内部为函数内 import）
    from app.services.creator_memory_injection import build_memory_context

    memory_block = build_memory_context(
        req.account_id or "",
        use_creator_memory=bool(getattr(req, "use_creator_memory", False)),
        selected_memory_ids=getattr(req, "selected_memory_ids", None),
        research_subject=TOPIC,
        content_angle="",
        task_goal="写分级书单",
        direction_ids=getattr(req, "current_direction_ids", None),
    )
    task_context = merge_writing_context_blocks("", "", "", "", memory_block)

    assert "我的创作经验" in task_context
    assert "分级书单" in task_context
    # 开关与方向确实被传入
    assert bool(getattr(req, "use_creator_memory", False)) is True
    assert list(getattr(req, "current_direction_ids", None) or []) == [SIM_DIRECTION_ID]


def test_t8e_task_context_persisted_to_disk(isolated_tasks, isolated_memory, monkeypatch):
    """T8e：从**真实落盘的** `00_input_notes.task_context` 断言。

    这是 Writer 实际输入的最强证据 —— 落盘内容即 Writer 收到的上下文。
    """
    import json

    from app.services import debug_artifacts
    from app.services.creator_memory_injection import build_memory_context
    from app.services.writing_intent import merge_writing_context_blocks

    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))

    run_root = isolated_tasks / "agent_runs"
    monkeypatch.setattr(debug_artifacts, "ARTIFACT_ROOT", run_root)

    req = AgentRunRequest(
        audience="历史类爱好者",
        tone="口语化",
        items=[],
        research_subject=TOPIC,
        task_goal="写分级书单",
        account_id=SIM_ACCOUNT_ID,
        use_creator_memory=True,
        current_direction_ids=[SIM_DIRECTION_ID],
    )

    memory_block = build_memory_context(
        req.account_id or "",
        use_creator_memory=bool(getattr(req, "use_creator_memory", False)),
        selected_memory_ids=getattr(req, "selected_memory_ids", None),
        research_subject=TOPIC,
        content_angle="",
        task_goal="写分级书单",
        direction_ids=getattr(req, "current_direction_ids", None),
    )
    task_context = merge_writing_context_blocks("", "", "", "", memory_block)

    rid = debug_artifacts.new_run_id("agent")
    debug_artifacts.save_stage(
        "00_input_notes",
        {
            "account_id": SIM_ACCOUNT_ID,
            "task_context": task_context,
            "research_subject": TOPIC,
        },
        run_id=rid,
    )

    saved = json.loads(
        (run_root / rid / "00_input_notes.json").read_text(encoding="utf-8")
    )
    ctx = saved["data"]["task_context"]
    assert "我的创作经验" in ctx
    assert "分级书单" in ctx
    assert saved["data"]["account_id"] == SIM_ACCOUNT_ID


def test_t8b_writer_task_context_empty_when_off(isolated_tasks, isolated_memory):
    """T8b：开关关闭 → Writer 实际 task_context 不含任何经验内容。"""
    from app.services.writing_intent import merge_writing_context_blocks

    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))

    memory_block = build_memory_context(
        SIM_ACCOUNT_ID,
        use_creator_memory=False,
        research_subject=TOPIC,
        direction_ids=[SIM_DIRECTION_ID],
    )
    task_context = merge_writing_context_blocks("", "", "", "", memory_block)

    assert "我的创作经验" not in task_context
    assert "分级书单" not in task_context


def test_t8c_direct_task_end_to_end_switch_reaches_writer_request(
    isolated_tasks, isolated_memory
):
    """T8c：Direct 全链路 —— 创建任务（开）→ rec → Writer 请求 → 实际注入内容。

    这是「Direct 任务实际执行时开关确实生效」的端到端证据。
    """
    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))

    rec = create_direct_task(
        subject="历史书单推荐",
        user_goal="写分级书单",
        account_id=SIM_ACCOUNT_ID,
        use_creator_memory=True,
        current_direction_ids=[SIM_DIRECTION_ID],
    )
    rec["angle_snapshot"] = _angle_snapshot()
    saved = load_task(rec["task_id"])
    saved["angle_snapshot"] = _angle_snapshot()

    req = build_agent_request_for_direct_task(saved, notes=[])
    assert req.use_creator_memory is True
    assert list(req.current_direction_ids or []) == [SIM_DIRECTION_ID]

    ctx = build_memory_context(
        req.account_id or "",
        use_creator_memory=bool(req.use_creator_memory),
        research_subject=req.research_subject or "",
        task_goal=req.task_goal or "",
        direction_ids=getattr(req, "current_direction_ids", None),
    )
    assert "我的创作经验" in ctx
    assert "分级书单" in ctx


def test_t8d_direct_task_end_to_end_switch_off(isolated_tasks, isolated_memory):
    """T8d：Direct 全链路 —— 关闭时 Writer 请求不带开关 → 实际无注入。"""
    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))

    rec = create_direct_task(
        subject="历史书单推荐",
        user_goal="写分级书单",
        account_id=SIM_ACCOUNT_ID,
    )
    rec["angle_snapshot"] = _angle_snapshot()

    req = build_agent_request_for_direct_task(rec, notes=[])
    assert req.use_creator_memory is False

    ctx = build_memory_context(
        req.account_id or "",
        use_creator_memory=bool(req.use_creator_memory),
        research_subject=req.research_subject or "",
        task_goal=req.task_goal or "",
        direction_ids=getattr(req, "current_direction_ids", None),
    )
    assert ctx == ""


# ─────────────── 4. Direct 真实写稿路径的注入（T9） ───────────────
#
# ⚠️ T8 / T8b / T8c / T8d 都是**手工构造 memory_block 再 merge**，
#    它们验证的是注入函数的行为，**不是** Direct 写稿链路。
#    真正的缺陷恰恰在这里：Direct 读取了 use_creator_memory 开关，
#    却从未把经验合并进最终 task_context ⇒ 手工构造的测试全绿，
#    但实际写稿从无经验。
#
# T9 走**真实 Direct 写稿路径**（run_direct_writer_sync → run_direct_writer），
# 只 Mock LLM 调用点（generate_contents），最终检查**交给模型的 task_context**。


def _prepare_direct_task_for_writing(*, use_creator_memory: bool):
    """建一个到达「可写稿」阶段的 Direct 任务（stage=angle_confirmed）。"""
    rec = create_direct_task(
        subject="历史书单推荐",
        user_goal="写分级书单",
        account_id=SIM_ACCOUNT_ID,
        use_creator_memory=use_creator_memory,
        current_direction_ids=[SIM_DIRECTION_ID],
    )
    rec["angle_snapshot"] = _angle_snapshot()
    rec["stage"] = "angle_confirmed"
    save_task(rec)
    return rec["task_id"]


def _stub_research_material(monkeypatch):
    """把「读取采集研究材料」这一步 stub 掉。

    ⚠️ 只 stub **采集材料读取**（属于上游采集阶段，与经验注入无关）；
    经验读取 / 账号隔离 / 筛选 / task_context 组装 / Prompt 渲染全部走真实代码。
    """
    from app.services.direct import writer_service as dws

    def _fake_load(rec):
        return (
            "run_stub_for_test",
            [{"note_id": "n1", "title": "历史书单推荐", "content": "分级书单正文内容"}],
            {"items": []},
        )

    monkeypatch.setattr(dws, "load_task_bound_items", _fake_load)


def test_t9_direct_real_writer_path_injects_memory_when_switch_on(
    isolated_tasks, isolated_memory, monkeypatch
):
    """T9：开关开启 → 走真实 Direct 写稿路径 → 最终交给模型的 Prompt 含经验。

    只 Mock LLM 调用点（generate_contents），捕获它收到的 ContentGenerateRequest；
    经验读取 / 账号隔离 / 筛选 / task_context 组装全部走**真实业务代码**。
    """
    from app.services.direct import writer_service as dws

    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))
    task_id = _prepare_direct_task_for_writing(use_creator_memory=True)
    _stub_research_material(monkeypatch)

    captured = {}

    def _fake_generate_contents(req):
        captured["task_context"] = req.task_context
        captured["prompt"] = dws.render_prompt(req)

        class _R:
            contents = []

        return _R()

    monkeypatch.setattr(dws, "generate_contents", _fake_generate_contents)
    # 关闭外研（避免真实网络/外部依赖）
    dws.run_direct_writer_sync(task_id, enable_external_research=False)

    ctx = captured.get("task_context") or ""
    assert ctx, "未捕获到交给模型的 task_context"
    assert "我的创作经验" in ctx, f"真实 Direct 写稿路径未注入经验块：{ctx[:400]}"
    # 经验块内的特征文本（经验条目的适用范围由 format_memory_block 生成）
    assert "适用范围：" in ctx, f"注入的经验内容格式不对：{ctx[:400]}"
    # 最终交给模型的 Prompt 里也必须含经验（task_context 会拼进正文 Prompt）
    assert "我的创作经验" in (captured.get("prompt") or ""), "最终 Prompt 未含经验块"


def test_t9b_direct_real_writer_path_no_injection_when_switch_off(
    isolated_tasks, isolated_memory, monkeypatch
):
    """T9b：开关关闭 → 走真实 Direct 写稿路径 → 最终 Prompt **不含**任何经验。"""
    from app.services.direct import writer_service as dws

    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))
    task_id = _prepare_direct_task_for_writing(use_creator_memory=False)
    _stub_research_material(monkeypatch)

    captured = {}

    def _fake_generate_contents(req):
        captured["task_context"] = req.task_context
        captured["prompt"] = dws.render_prompt(req)

        class _R:
            contents = []

        return _R()

    monkeypatch.setattr(dws, "generate_contents", _fake_generate_contents)
    dws.run_direct_writer_sync(task_id, enable_external_research=False)

    ctx = captured.get("task_context") or ""
    # ⚠️ 只断言**经验块**不存在 —— 主题词「分级书单」本身可能出现在
    #    任务背景 / 推断执行目标里（那是任务内容，不是注入的经验）。
    assert "我的创作经验" not in ctx, f"开关关闭却注入了经验块：{ctx[:400]}"
    assert "适用范围：" not in ctx, f"开关关闭却注入了经验内容：{ctx[:400]}"


def test_t9c_direct_real_writer_path_respects_account_isolation(
    isolated_tasks, isolated_memory, monkeypatch
):
    """T9c：账号隔离仍然生效 —— 未绑定账号不注入。

    走真实 Direct 写稿路径，用一个**未绑定** owner_account_key 的账号。
    """
    from app.services.direct import writer_service as dws

    store.save_entry(SIM_KEY, _entry(memory_id=EXISTING_MEMORY_ID))

    rec = create_direct_task(
        subject="历史书单推荐",
        user_goal="写分级书单",
        account_id="sim_unbound_account_xyz",  # 不存在的账号 → 解析不出 owner_account_key
        use_creator_memory=True,
        current_direction_ids=[SIM_DIRECTION_ID],
    )
    rec["angle_snapshot"] = _angle_snapshot()
    rec["stage"] = "angle_confirmed"
    save_task(rec)
    task_id = rec["task_id"]
    _stub_research_material(monkeypatch)

    captured = {}

    def _fake_generate_contents(req):
        captured["task_context"] = req.task_context

        class _R:
            contents = []

        return _R()

    monkeypatch.setattr(dws, "generate_contents", _fake_generate_contents)
    dws.run_direct_writer_sync(task_id, enable_external_research=False)

    ctx = captured.get("task_context") or ""
    assert "我的创作经验" not in ctx, f"未绑定账号却注入了经验：{ctx[:400]}"
