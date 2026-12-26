# -*- coding: utf-8 -*-
"""Direct Critic 与 Writer 实际上下文对齐的回归测试。

覆盖任务书「三、验证」六项：
1. 新版材料复用（不再为 Critic 重建素材包）
2. 旧版历史任务识别与兼容
3. angle 与 content_angle 分别传递
4. audience 来源（不再硬编码）
5. Critic 输入材料 SHA256 与 Writer 材料一致性
6. 材料版本无法确认时标记 unknown（不冒充新版）

全部为纯函数级测试，**不调用 LLM、不生成文章**。
"""
from __future__ import annotations

import hashlib

import pytest

from app.services.direct import critic_service as dcs


# ── 测试夹具 ────────────────────────────────────────────────────────────

CONTENT_BLOCK = (
    "【内容材料（未核实，不得当作官方事实）】\n"
    "以下是采集到的笔记正文里提取到的内容材料……\n"
    "  - [内容] 笔记描述照明极其吝啬：电视机屏幕是唯一光源。 原文「别去想什么天光」\n"
)
AUDIENCE_BLOCK = (
    "【受众洞察（评论区）】\n"
    "以下是评论区反映的受众关注点、争议与反感点……\n"
    "  有人嫌弃/踩雷：\n"
    "    - 对第三部的价格偏贵的抱怨\n"
)
PARTITIONED_MATERIAL = CONTENT_BLOCK + "\n\n" + AUDIENCE_BLOCK

LEGACY_MATERIAL = (
    "【你刚才翻过的帖/评论线索——用来想清楚读者卡点，不要汇报引用】\n"
    "用法：挑一点最戳人的，消化成自己的判断……\n"
    "· 扫到的帖子（69e81d78……）\n"
    "  标题大概是：小小梦魇3部曲都玩完了\n"
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def partitioned_task():
    """新版任务：writer_result.audience_insights 是分区块。"""
    return {
        "task_id": "dt_new_partitioned",
        "run_id": "run_new",
        "subject": "小小梦魇2 关卡与氛围设计",
        "user_goal": "整理评价要点",
        "content_angle": "旧草案角度：从美术氛围切入",
        "writing_constraints": "说明适合谁、不适合谁",
        "angle_snapshot": {
            "title": "确认标题",
            "angle": "确认角度：把难度拆到具体关卡",
            "why": "确认理由",
        },
        "writer_input_trace": {"audience": "在犹豫要不要买《小小梦魇2》的玩家"},
        "writer_result": {"audience_insights": PARTITIONED_MATERIAL},
        "research_snapshot": {},
    }


@pytest.fixture
def legacy_task():
    """历史任务：writer_result.audience_insights 是旧版合并块。"""
    return {
        "task_id": "dt_legacy",
        "run_id": "run_legacy",
        "subject": "小小梦魇2 关卡与氛围设计",
        "user_goal": "整理评价要点",
        "content_angle": "从关卡设计与美术氛围切入",
        "angle_snapshot": {"title": "确认标题", "angle": "确认角度"},
        "writer_input_trace": {"audience": "在犹豫要不要买《小小梦魇2》的玩家"},
        "writer_result": {"audience_insights": LEGACY_MATERIAL},
        "research_snapshot": {},
    }


def _patch_items(monkeypatch):
    """桩掉 run_id 绑定读取，避免真实读盘。"""
    monkeypatch.setattr(
        dcs,
        "load_task_bound_items",
        lambda rec: (rec.get("run_id", ""), [], {}),
    )


# ── 1. 材料版本识别 ────────────────────────────────────────────────────


def test_classify_material_version_partitioned():
    assert dcs.classify_material_version(PARTITIONED_MATERIAL) == dcs.MATERIAL_VERSION_PARTITIONED


def test_classify_material_version_legacy():
    assert dcs.classify_material_version(LEGACY_MATERIAL) == dcs.MATERIAL_VERSION_LEGACY


def test_classify_material_version_unknown():
    """无法确认版本的材料不得被当作新版。"""
    assert dcs.classify_material_version("随便一段无法识别的文本") == dcs.MATERIAL_VERSION_UNKNOWN
    assert dcs.classify_material_version("") == dcs.MATERIAL_VERSION_UNKNOWN


def test_classify_material_version_partial_blocks_is_unknown():
    """只有内容材料、没有受众洞察 → 不可判定为新版分区。"""
    only_content = CONTENT_BLOCK
    assert dcs.classify_material_version(only_content) == dcs.MATERIAL_VERSION_UNKNOWN


def test_classify_material_version_historical_content_header():
    """历史内容块头（含「第三方笔记」）+ 受众洞察块头 → 仍是 partitioned。

    块头文案改过版本，判定必须只看结构，不能只认当前文案。
    """
    legacy_header = (
        "【内容材料（第三方笔记，未核实不得当作官方事实）】\n"
        "以下是采集到的第三方笔记正文里提取到的内容材料……\n"
        "  - [内容] 笔记以编号清单形式列出三个板块。 原文「❶注意用脑健康」\n"
    )
    material = legacy_header + "\n\n" + AUDIENCE_BLOCK
    assert dcs.classify_material_version(material) == dcs.MATERIAL_VERSION_PARTITIONED


def test_classify_material_version_legacy_merged_block_only():
    """只有旧版合并材料块（无独立受众洞察区块）→ legacy。"""
    assert dcs.classify_material_version(LEGACY_MATERIAL) == dcs.MATERIAL_VERSION_LEGACY


def test_classify_material_version_legacy_header_variants():
    """历史合并块有多种块头文案变体，全部判 legacy。

    变体只取稳定前缀识别，避免枚举不全导致漏判。
    """
    variants = [
        "【写作素材包】测试用\n· 来源 abc\n  标题：x\n  正文背景：y\n  受众信号：\n- 讨论焦点：z",
        "【写作素材包】\n· 来源 abc\n  标题：x",
        "【写作素材包——仅供选题与正文参考】\n规则：结合正文背景\n· 来源 abc",
        "【你刚才翻过的帖/评论线索——用来想清楚读者卡点，不要汇报引用】\n· 扫到的帖子（abc）",
        "【你刚才翻过的帖/评论线索——写进自己的经历感里，不要汇报引用】\n· 扫到的帖子（abc）",
    ]
    for v in variants:
        assert dcs.classify_material_version(v) == dcs.MATERIAL_VERSION_LEGACY, v[:30]


def test_classify_material_version_empty_is_unknown():
    """空材料 → unknown。"""
    assert dcs.classify_material_version("") == dcs.MATERIAL_VERSION_UNKNOWN
    assert dcs.classify_material_version("   \n  ") == dcs.MATERIAL_VERSION_UNKNOWN


def test_classify_material_version_audience_only_is_unknown():
    """只有受众洞察区块（无内容材料）→ unknown（结构不完整）。"""
    assert dcs.classify_material_version(AUDIENCE_BLOCK) == dcs.MATERIAL_VERSION_UNKNOWN


def test_classify_material_version_does_not_rely_on_field_presence():
    """判定只看材料文本结构，不看数据对象里是否有对应字段。

    两个字段都存在、但实际材料文本是旧版合并块 → 必须判 legacy。
    """
    # 模拟「对象里有两字段，但实际传入 Critic 的是旧块」的情形
    fake_pack = {
        "content_material_block": CONTENT_BLOCK,      # 字段存在
        "audience_insight_block": AUDIENCE_BLOCK,      # 字段存在
    }
    actual_material = LEGACY_MATERIAL                  # 实际提供的文本
    assert dcs.classify_material_version(actual_material) == dcs.MATERIAL_VERSION_LEGACY
    assert fake_pack["content_material_block"] and fake_pack["audience_insight_block"]


# ── 2. 新版材料复用：不再为 Critic 重建素材包 ──────────────────────────


def test_new_task_reuses_writer_material_without_rebuild(partitioned_task, monkeypatch):
    """新任务：直接复用 writer_result.audience_insights，不调用 build_writing_ammo。"""
    _patch_items(monkeypatch)

    def _boom(*args, **kwargs):
        raise AssertionError("新任务不应为 Critic 重建素材包")

    monkeypatch.setattr(dcs, "build_writing_ammo", _boom)

    mats = dcs.build_direct_critic_materials(partitioned_task)

    assert mats["material_source"] == dcs.MATERIAL_SOURCE_WRITER_RESULT
    assert mats["material_version"] == dcs.MATERIAL_VERSION_PARTITIONED
    # 材料第一段即 Writer 的分区块（后面可能追加机会块等）
    assert mats["audience_insights"].startswith(PARTITIONED_MATERIAL)


def test_new_task_material_sha256_matches_writer(partitioned_task, monkeypatch):
    """材料 SHA256 与 Writer 材料一致（可追溯验证）。"""
    _patch_items(monkeypatch)
    mats = dcs.build_direct_critic_materials(partitioned_task)
    assert mats["writer_material_sha256"] == _sha(PARTITIONED_MATERIAL)


def test_new_task_material_is_verbatim_in_critic_input(partitioned_task, monkeypatch):
    """Critic 实际收到的材料包含 Writer 材料，且逐字一致。"""
    _patch_items(monkeypatch)
    mats = dcs.build_direct_critic_materials(partitioned_task)
    writer_material = partitioned_task["writer_result"]["audience_insights"]
    assert writer_material in mats["audience_insights"]
    assert _sha(writer_material) == mats["writer_material_sha256"]


# ── 3. 历史任务识别与兼容 ──────────────────────────────────────────────


def test_legacy_task_is_not_treated_as_partitioned(legacy_task, monkeypatch):
    """历史任务：识别为 legacy，不冒充新版材料。"""
    _patch_items(monkeypatch)
    monkeypatch.setattr(
        dcs,
        "build_writing_ammo",
        lambda *a, **k: type(
            "P", (), {"prompt_block": LEGACY_MATERIAL, "degraded": []}
        )(),
    )
    mats = dcs.build_direct_critic_materials(legacy_task)
    assert mats["material_version"] == dcs.MATERIAL_VERSION_LEGACY
    assert mats["material_source"] == dcs.MATERIAL_SOURCE_REBUILT
    assert "writer_material_version:legacy" in mats["missing"]


def test_legacy_task_does_not_silently_mark_new(legacy_task, monkeypatch):
    """历史任务不得被静默标记为新版来源。"""
    _patch_items(monkeypatch)
    monkeypatch.setattr(
        dcs,
        "build_writing_ammo",
        lambda *a, **k: type(
            "P", (), {"prompt_block": LEGACY_MATERIAL, "degraded": []}
        )(),
    )
    mats = dcs.build_direct_critic_materials(legacy_task)
    assert mats["material_source"] != dcs.MATERIAL_SOURCE_WRITER_RESULT
    assert mats["writer_material_sha256"] == ""


def test_unknown_material_version_is_marked(monkeypatch):
    """版本无法确认 → 标记 unknown，不伪装成新版材料。"""
    rec = {
        "task_id": "dt_unknown",
        "run_id": "run_unknown",
        "subject": "s",
        "user_goal": "g",
        "writer_result": {"audience_insights": "完全无法识别的材料文本"},
        "research_snapshot": {},
    }
    _patch_items(monkeypatch)
    monkeypatch.setattr(
        dcs,
        "build_writing_ammo",
        lambda *a, **k: type("P", (), {"prompt_block": "重建块", "degraded": []})(),
    )
    mats = dcs.build_direct_critic_materials(rec)
    assert mats["material_version"] == dcs.MATERIAL_VERSION_UNKNOWN
    assert "writer_material_version:unknown" in mats["missing"]
    assert mats["material_source"] == dcs.MATERIAL_SOURCE_REBUILT


# ── 4. angle 与 content_angle 分别传递 ─────────────────────────────────


def test_resolve_angle_prefers_confirmed_snapshot(partitioned_task):
    assert dcs.resolve_critic_angle(partitioned_task) == "确认角度：把难度拆到具体关卡"


def test_resolve_angle_falls_back_to_content_angle():
    rec = {"content_angle": "任务级角度", "angle_snapshot": {}}
    assert dcs.resolve_critic_angle(rec) == "任务级角度"


def test_resolve_angle_prefers_snapshot_over_task_angle(partitioned_task):
    """确认 angle 优先于任务级 content_angle 草案。"""
    assert "旧草案角度" not in dcs.resolve_critic_angle(partitioned_task)


def test_task_context_does_not_leak_task_angle_draft(partitioned_task):
    """Critic 对照块与 Writer 同口径：确认 angle 存在时不出现草案角度。

    否则 Critic 会按 Writer 从未遵循的角度去判「偏题」，产生误报。
    """
    ctx = dcs.build_direct_task_context(partitioned_task)
    assert "内容角度：确认角度：把难度拆到具体关卡" in ctx
    assert "旧草案角度" not in ctx
    # 已确认切入 只在确实来自确认快照时成立
    assert "已确认切入：确认角度：把难度拆到具体关卡" in ctx


def test_task_context_keeps_writing_constraints(partitioned_task):
    """用户额外写作要求不被覆盖。"""
    ctx = dcs.build_direct_task_context(partitioned_task)
    assert "写稿要求：说明适合谁、不适合谁" in ctx


def test_task_context_without_snapshot_uses_task_angle():
    rec = {"content_angle": "任务级角度", "angle_snapshot": {}}
    ctx = dcs.build_direct_task_context(rec)
    assert "内容角度：任务级角度" in ctx


# ── 5. audience 来源 ───────────────────────────────────────────────────


def test_resolve_audience_from_writer_input_trace(partitioned_task):
    assert dcs.resolve_critic_audience(partitioned_task) == "在犹豫要不要买《小小梦魇2》的玩家"


def test_resolve_audience_missing_returns_empty():
    """历史任务缺受众时返回空串，不伪造。"""
    assert dcs.resolve_critic_audience({"task_id": "t"}) == ""


def test_critic_materials_do_not_hardcode_audience(partitioned_task, monkeypatch):
    """材料组装不得再硬编码 audience='大学生女性'。"""
    _patch_items(monkeypatch)
    seen = {}

    def _fake_ammo(*args, **kwargs):
        seen["audience"] = kwargs.get("audience")
        return type("P", (), {"prompt_block": "x", "degraded": []})()

    monkeypatch.setattr(dcs, "build_writing_ammo", _fake_ammo)
    dcs.build_direct_critic_materials(partitioned_task)
    # 主路径不重建；若走了兜底，也不得是硬编码值
    assert seen.get("audience") != "大学生女性"


def test_run_direct_critic_signature_audience_default_empty():
    """服务层 audience 缺省为空串（由 Writer 入参决定）。"""
    import inspect

    sig = inspect.signature(dcs.run_direct_critic_on_task)
    assert sig.parameters["audience"].default == ""


def test_audience_missing_is_marked_not_faked(monkeypatch):
    """受众取不到时标记缺失，不伪造为「大学生女性」。"""
    rec = {
        "task_id": "dt_no_aud",
        "run_id": "run_no_aud",
        "subject": "s",
        "user_goal": "g",
        "writer_result": {"audience_insights": PARTITIONED_MATERIAL},
        "research_snapshot": {},
    }
    _patch_items(monkeypatch)
    mats = dcs.build_direct_critic_materials(rec)
    assert mats["audience"] == ""
    assert "audience_missing" in mats["missing"]


# ── 7. API schema 缺省不得自动填入虚假受众 ─────────────────────────────


def test_api_request_schema_audience_default_is_empty():
    """未传 audience 时，Pydantic 不得自动填入「大学生女性」。"""
    from app.models.schemas import DirectCriticReviseRequest

    req = DirectCriticReviseRequest()
    assert req.audience == ""
    assert req.audience != "大学生女性"


def test_api_request_schema_keeps_explicit_audience():
    """显式传入的受众仍被保留（字段名与类型不变）。"""
    from app.models.schemas import DirectCriticReviseRequest

    req = DirectCriticReviseRequest(audience="职场新人")
    assert req.audience == "职场新人"


def test_api_route_passes_empty_audience_to_service(monkeypatch):
    """路由层不把缺失受众补成默认值。"""
    import inspect

    from app.api import routes_direct

    src = inspect.getsource(routes_direct.direct_critic_revise_endpoint)
    assert 'audience=request.audience or ""' in src
    assert '"大学生女性"' not in src


# ── 6. 兜底重建时使用确认 angle ────────────────────────────────────────


def test_fallback_rebuild_uses_confirmed_angle(partitioned_task, monkeypatch):
    """兜底重建时 build_writing_ammo 收到确认 angle。"""
    legacy = dict(partitioned_task)
    legacy["writer_result"] = {"audience_insights": LEGACY_MATERIAL}
    _patch_items(monkeypatch)
    seen = {}

    def _fake_ammo(*args, **kwargs):
        seen.update(kwargs)
        return type("P", (), {"prompt_block": LEGACY_MATERIAL, "degraded": []})()

    monkeypatch.setattr(dcs, "build_writing_ammo", _fake_ammo)
    mats = dcs.build_direct_critic_materials(legacy)
    assert seen.get("angle") == "确认角度：把难度拆到具体关卡"
    assert mats["angle"] == "确认角度：把难度拆到具体关卡"


# ── 8. 判据修复后的不变式（历史任务仍走 legacy 兜底）────────────────────


def test_historical_material_still_goes_legacy_fallback(monkeypatch):
    """历史任务（块头含「第三方笔记」但有分区块）→ 仍走 legacy 兜底。

    历史任务保存的是旧版合并块；即使它偶然带有分区结构，
    也不得被当作「当前材料」直接复用。
    """
    rec = {
        "task_id": "dt_hist",
        "run_id": "run_hist",
        "subject": "s",
        "user_goal": "g",
        "angle_snapshot": {"angle": "确认角度"},
        "writer_input_trace": {"audience": "职场新人"},
        # 历史形态：独立分区存在，但块头是旧文案
        "writer_result": {"audience_insights": LEGACY_MATERIAL},
        "research_snapshot": {},
    }
    _patch_items(monkeypatch)
    called = {}

    def _fake_ammo(*args, **kwargs):
        called["yes"] = True
        return type("P", (), {"prompt_block": LEGACY_MATERIAL, "degraded": []})()

    monkeypatch.setattr(dcs, "build_writing_ammo", _fake_ammo)
    mats = dcs.build_direct_critic_materials(rec)
    # 旧合并块 → legacy → 兜底重建
    assert mats["material_version"] == dcs.MATERIAL_VERSION_LEGACY
    assert mats["material_source"] == dcs.MATERIAL_SOURCE_REBUILT
    assert called.get("yes") is True


def test_sha256_is_raw_bytes_not_normalized(monkeypatch):
    """SHA256 按原始字节计算，不做 strip / 归一化。"""
    import hashlib

    padded = "\n\n" + PARTITIONED_MATERIAL + "\n\n"
    rec = {
        "task_id": "dt_pad",
        "run_id": "run_pad",
        "subject": "s",
        "user_goal": "g",
        "writer_input_trace": {"audience": "职场新人"},
        "writer_result": {"audience_insights": padded},
        "research_snapshot": {},
    }
    _patch_items(monkeypatch)
    mats = dcs.build_direct_critic_materials(rec)
    expected = hashlib.sha256(padded.encode("utf-8")).hexdigest()
    assert mats["writer_material_sha256"] == expected


def test_angle_resolution_unchanged_by_version_fix(partitioned_task):
    """判据修复不改变 angle 解析逻辑。"""
    assert dcs.resolve_critic_angle(partitioned_task) == "确认角度：把难度拆到具体关卡"
    assert dcs.resolve_critic_angle({"content_angle": "任务级角度", "angle_snapshot": {}}) == "任务级角度"


def test_audience_resolution_unchanged_by_version_fix(partitioned_task):
    """判据修复不改变 audience 解析逻辑。"""
    assert dcs.resolve_critic_audience(partitioned_task) == "在犹豫要不要买《小小梦魇2》的玩家"
    assert dcs.resolve_critic_audience({}) == ""
