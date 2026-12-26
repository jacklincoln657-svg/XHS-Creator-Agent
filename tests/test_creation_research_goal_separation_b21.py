# -*- coding: utf-8 -*-
"""B2.1：空 creation_goal 语义 + 最终确认方向（离线）。"""

from __future__ import annotations

from pathlib import Path

from app.models.schemas import CreationHandoffRecord, NoteItem, ResearchBrief
from app.services.research import handoff_store, session_store
from app.services.research import research_authorization
from app.services.research.creation_commit import bind_creation_commit_task
from app.services.research.run_store import create_run_record, new_run_id, save_result
from app.services.writing_intent import (
    compose_ammo_goal,
    format_intent_pack_block,
    format_task_context,
    infer_execution_goal,
    resolve_final_creation_goal,
)


def test_new_pure_research_does_not_label_task_goal_as_creation():
    block = format_task_context(
        research_subject="小说《萨宁》",
        task_goal="了解读者对《萨宁》的真实评价",
        creation_goal="",
        research_request="梳理读者最常提到的争议点",
    )
    assert "创作目标：" not in block
    assert "任务背景（非自动创作承诺）：了解读者对《萨宁》的真实评价" in block
    assert "研究请求：梳理读者最常提到的争议点" in block
    assert "当前无用户明确提出的交付承诺" in block
    assert "【本次任务上下文】" in block


def test_debunk_creation_goal_still_primary():
    block = format_task_context(
        research_subject="滑翔伞获取",
        task_goal="写辟谣帖并核实说法",
        creation_goal="辨析『时之神殿直接送滑翔伞』是否属实",
        research_request="核实官方获取流程",
    )
    assert "创作目标：辨析『时之神殿直接送滑翔伞』是否属实" in block
    assert "研究请求：核实官方获取流程" in block


def test_resolve_final_prefers_intent_pack_over_brief():
    """P2-A：resolve_final 不再用 IntentPack 覆盖用户明确承诺。"""
    final = resolve_final_creation_goal(
        creation_goal="面向新玩家介绍四项能力",
        intent_pack={
            "confirmed_title": "某项能力的玩家争议分析",
            "confirmed_angle": "争议背后的体验差异",
        },
    )
    assert final == "面向新玩家介绍四项能力"
    inferred = infer_execution_goal(
        confirmed_title="某项能力的玩家争议分析",
        confirmed_angle="争议背后的体验差异",
    )
    assert "争议" in inferred


def test_resolve_final_falls_back_to_brief_when_no_pack():
    assert (
        resolve_final_creation_goal(creation_goal="面向新玩家介绍四项能力")
        == "面向新玩家介绍四项能力"
    )
    assert resolve_final_creation_goal(creation_goal="") == ""


def test_handoff_uses_final_confirmed_not_stale_brief(tmp_path, monkeypatch):
    monkeypatch.setattr(session_store, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", tmp_path / "handoffs")
    monkeypatch.setattr("app.services.research.run_store.RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr("app.services.note_bundle_store.NOTES_DIR", tmp_path / "notes")

    rid = new_run_id()
    brief = {
        "status": "ready",
        "assistant_reply": "ok",
        "subject": "王国之泪",
        "task_goal": "写新玩家入门并核实资料",
        "creation_goal": "面向新玩家介绍四项能力",
        "research_request": "核实官方玩法",
        "search_keywords": ["入门"],
        "confidence": "high",
    }
    create_run_record(run_id=rid, request_payload={}, research_brief=brief)
    save_result(
        rid,
        {
            "target_count": 1,
            "count": 1,
            "used_keywords": [],
            "items": [
                {
                    "title": "n",
                    "content": "c",
                    "url": "https://www.xiaohongshu.com/explore/" + "f" * 24,
                    "likes": 1,
                    "favorites": 0,
                    "comments": 0,
                    "tags": [],
                }
            ],
        },
    )
    sess = session_store.create_session(user_goal_raw="王国之泪")
    sid = sess["research_session_id"]
    session_store.patch_session(
        sid,
        {
            "research_brief": brief,
            "stage": "aligned",
            "append_run_id": rid,
            "material_refs": {
                "run_id": rid,
                "run_ids": [rid],
                "note_ids": ["f" * 24],
                "notes": [
                    {
                        "note_id": "f" * 24,
                        "crawl_phase": "targeted",
                        "selected_for_writing": True,
                        "run_id": rid,
                    }
                ],
            },
            "intent_pack": {
                "confirmed_title": "某项能力的玩家争议分析",
                "confirmed_angle": "争议体验",
                "writing_constraints": "少清单",
            },
        },
    )
    # ── S8 批次 4 / 4.5 门禁对齐（2026-12-03）──────────────────────────
    # ⚠️ 本测试测的是「Handoff 用**最终确认**的 Brief，而非过期 Brief」
    #    ⇒ 必须先过「当前任务创作承诺」门禁才能走到被测逻辑。
    # ⚠️ `intent_pack.confirmed_title` 存在 ⇒ 走 `creation_commit` 的 ②-b 分支
    #    ⇒ **必须**把承诺绑定到当前任务（`creation_commit_task_id`）。
    # ⚠️ 用**生产代码的构造器**，避免手写字段名与真实结构漂移。
    task_id = "task_test_b21"
    direction = "某项能力的玩家争议分析"
    rec = session_store.load_session(sid)
    rec["research_task_id"] = task_id
    rec["research_authorization"] = research_authorization.build_authorization(
        granted=True,
        task_id=task_id,
        run_id=rid,
        material_mode="new_crawl",
        source="test",
    )
    rec["intent_pack"] = bind_creation_commit_task(
        {
            "confirmed_title": direction,
            "confirmed_angle": "争议体验",
            "writing_constraints": "少清单",
        },
        task_id=task_id,
        fresh=True,
    )
    rec["deep_dive"] = {"direction": direction, "task_id": task_id}
    session_store.save_session(rec)

    rec = handoff_store.create_handoff_from_session(sid)
    # P2-A：handoff.creation_goal 保留 Brief 用户承诺，不被 IntentPack 覆盖
    assert rec["creation_goal"] == "面向新玩家介绍四项能力"
    assert rec["research_brief"]["creation_goal"] == "面向新玩家介绍四项能力"
    block = format_intent_pack_block(rec["intent_pack"])
    assert "用户已确认的创作方向" in block
    assert "用户最终确认的创作承诺" not in block
    assert "以本块为准" not in block
    assert "争议" in block


def test_old_direct_write_uses_confirmed_snapshot_as_creation():
    """P2-A：空 creation_goal 保持为空；确认快照只驱动推断执行目标。"""
    from app.services.direct.writer_service import build_agent_request_for_direct_task
    from app.services.writing_intent import infer_execution_goal

    req = build_agent_request_for_direct_task(
        {
            "subject": "萨宁",
            "user_goal": "了解读者评价并整理素材",  # 可能像研究，但用户已确认选题
            "writing_constraints": "少清单",
            "angle_snapshot": {
                "index": 0,
                "title": "萨宁人物弧光分享",
                "angle": "人物弧光",
                "audience_need": "人物解读",
                "novelty": "n",
                "limitations": "",
                "writer_opportunity_block": "w",
            },
            "research_brief": {
                "subject": "萨宁",
                "task_goal": "了解读者评价并整理素材",
                # 无 creation_goal：旧 Direct
            },
        },
        notes=[
            NoteItem(
                title="n",
                content="正文" * 20,
                likes=1,
                url="https://www.xiaohongshu.com/explore/" + "b" * 24,
            )
        ],
    )
    assert req.creation_goal == ""
    inferred = infer_execution_goal(
        confirmed_title="萨宁人物弧光分享",
        confirmed_angle=req.content_angle or "人物弧光",
    )
    assert "人物弧光" in inferred or "萨宁人物弧光" in inferred
    ctx = format_task_context(
        research_subject=req.research_subject,
        task_goal=req.task_goal,
        creation_goal=req.creation_goal,
        content_angle=req.content_angle,
        writing_constraints=req.writing_constraints,
        inferred_execution_goal=inferred,
    )
    assert "创作目标：" not in ctx
    assert "推断执行目标：" in ctx
    assert "创作目标：了解读者评价并整理素材" not in ctx


def test_old_assisted_without_confirmation_no_auto_creation_label():
    """旧 Assisted：无 IntentPack / 无 creation_goal → 不把 task_goal 标成创作目标。"""
    block = format_task_context(
        research_subject="旧主题",
        task_goal="搜集试用期吐槽",
        creation_goal="",
    )
    assert "创作目标：" not in block
    assert "任务背景（非自动创作承诺）：搜集试用期吐槽" in block


def test_old_assisted_with_pack_resolves_creation():
    """P2-A：IntentPack 进入推断执行目标，不填充 creation_goal。"""
    final = resolve_final_creation_goal(
        creation_goal="",
        intent_pack={
            "confirmed_title": "试用期真实吐槽合集",
            "confirmed_angle": "新人视角",
        },
    )
    assert final == ""
    inferred = infer_execution_goal(
        confirmed_title="试用期真实吐槽合集",
        confirmed_angle="新人视角",
    )
    assert "试用期真实吐槽合集" in inferred
    ctx = format_task_context(
        research_subject="职场试用期",
        task_goal="搜集真实吐槽",
        creation_goal=final,
        inferred_execution_goal=inferred,
    )
    assert "创作目标：" not in ctx
    assert "推断执行目标：试用期真实吐槽合集" in ctx


def test_legacy_handoff_empty_creation_still_loads():
    rec = CreationHandoffRecord.model_validate(
        {
            "handoff_id": "a" * 32,
            "research_session_id": "b" * 32,
            "research_brief": {
                "status": "ready",
                "assistant_reply": "ok",
                "subject": "旧",
                "task_goal": "旧任务",
                "search_keywords": ["旧"],
                "confidence": "low",
            },
            "evidence_refs": {},
            "confirmed_at": "t",
            "constraints": "少方法论",
        }
    )
    assert rec.creation_goal == ""
    block = format_task_context(
        research_subject="旧",
        task_goal="旧任务",
        creation_goal=rec.creation_goal,
        writing_constraints=rec.constraints,
    )
    assert "创作目标：旧任务" not in block
    assert "任务背景（非自动创作承诺）：旧任务" in block
    assert "最终创作要求：少方法论" in block


def test_discovery_intent_warns_when_no_creation_goal():
    from app.services.research.discovery_brief_service import build_creator_intent_block

    block = build_creator_intent_block(
        {
            "user_goal_raw": "看看萨宁评价",
            "research_brief": {
                "subject": "萨宁",
                "task_goal": "了解读者真实评价",
                "creation_goal": "",
                "research_request": "梳理争议点",
            },
            "intent_pack": {},
            "messages": [],
        }
    )
    assert "创作目标：" not in block
    assert "兼容任务说明：了解读者真实评价" in block
    # ⚠️ **文案已更新（2026-12-03 对齐生产代码）**
    #    生产实现见 `discovery_brief_service.py:126-131`：
    #    「**当前是研究任务，不是写稿准备** …… 也不得把研究结论提前升级成文章方向。」
    #    旧断言「不得标记为用户已确认的创作承诺」对应的文案已不存在。
    # ⚠️ 语义**更强**（明确禁止把研究结论升级成文章方向）⇒ 契约未被削弱。
    assert "当前是研究任务，不是写稿准备" in block
    assert "不得把研究结论提前升级成文章方向" in block


def test_ammo_goal_may_use_task_text_but_context_does_not_promote():
    """材料排序仍可用 task_goal 文本；上下文不得把它标成创作目标。"""
    ammo = compose_ammo_goal(
        research_subject="萨宁",
        task_goal="了解读者真实评价",
        creation_goal="",
    )
    assert "了解读者真实评价" in ammo
    block = format_task_context(
        research_subject="萨宁",
        task_goal="了解读者真实评价",
        creation_goal="",
    )
    assert "创作目标：" not in block
