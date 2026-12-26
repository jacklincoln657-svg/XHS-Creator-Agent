# -*- coding: utf-8 -*-
"""阶段 2：模块一 session 外研编排 UNIT/mock。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Sequence

import pytest

from app.models.external_facts import (
    DECISION_REQUIRED,
    DECISION_SKIP,
    FACT_STATUS_PARTIAL,
    FACT_STATUS_SUPPORTED,
    FACT_STATUS_UNVERIFIED,
    TASK_STATUS_COMPLETED,
    ContentFinding,
    ExternalFactBlock,
    ExternalFactItem,
    ExternalSource,
    ResearchNeedAssessmentResult,
    ResearchTarget,
)
from app.services.material_blocks import (
    EXTERNAL_BLOCK_HEADER,
    build_content_findings_reference_block,
    build_external_reference_block,
    compose_external_reference_material,
)
from app.services.research.external_research_session import (
    FACT_BLOCK_CONTEXT_FINGERPRINT_KEY,
    STATUS_ASSESSMENT_FAILED,
    STATUS_COMPLETED,
    STATUS_SKIPPED,
    _merge_fact_blocks,
    assess_and_run_for_session,
    build_discussion_external_facts_block,
    compute_research_context_fingerprint,
)

_T3_FACT_BLOCK = (
    Path(__file__).resolve().parents[1]
    / "data"
    / "debug"
    / "baseline"
    / "stage2_content_react_20261110"
    / "real_llm_stage22_step3_t3"
    / "02_fact_block.json"
)


def _base_session(**extra: Any) -> Dict[str, Any]:
    sess = {
        "research_session_id": "sess_test",
        "user_goal_raw": "唱见鹿乃入门",
        "research_brief": {
            "subject": "唱见/虚拟歌手鹿乃",
            "task_goal": "补充代表作清单",
            "content_angle": "翻唱 vs 原创",
            "search_keywords": ["鹿乃 代表作"],
            "relevance_terms": ["鹿乃"],
            "exclude_terms": [],
        },
        "material_refs": {
            "run_id": "run_a",
            "run_ids": ["run_a"],
            "note_ids": ["n1", "n2"],
            "notes": [],
        },
    }
    sess.update(extra)
    return sess


def test_fingerprint_changes_with_materials_or_brief():
    a = _base_session()
    b = _base_session()
    assert compute_research_context_fingerprint(a) == compute_research_context_fingerprint(b)
    b["material_refs"]["note_ids"] = ["n1", "n2", "n3"]
    assert compute_research_context_fingerprint(a) != compute_research_context_fingerprint(b)
    c = _base_session()
    c["research_brief"]["task_goal"] = "改成写演唱会体验"
    assert compute_research_context_fingerprint(a) != compute_research_context_fingerprint(c)


def test_idempotent_hit_skips_llm_and_research(monkeypatch):
    fp_calls = {"assess": 0, "research": 0}
    sess = _base_session(
        external_research_status=STATUS_SKIPPED,
        external_research_context_fingerprint=compute_research_context_fingerprint(
            _base_session()
        ),
        external_research_assessment={"decision": "SKIP"},
        external_fact_block=None,
        external_research_updated_at="2026-01-01T00:00:00+00:00",
    )

    def boom_assess(**kw):
        fp_calls["assess"] += 1
        raise AssertionError("should not assess")

    def boom_research(**kw):
        fp_calls["research"] += 1
        raise AssertionError("should not research")

    monkeypatch.setattr(
        "app.services.research.external_research_session.assess_research_need",
        boom_assess,
    )
    monkeypatch.setattr(
        "app.services.research.external_research_session.run_external_research",
        boom_research,
    )
    out = assess_and_run_for_session(sess, force=False)
    assert out["external_research_idempotent_hit"] is True
    assert out["external_research_status"] == STATUS_SKIPPED
    assert fp_calls["assess"] == 0
    assert fp_calls["research"] == 0


def test_force_bypasses_idempotent(monkeypatch):
    sess = _base_session(
        external_research_status=STATUS_SKIPPED,
        external_research_context_fingerprint=compute_research_context_fingerprint(
            _base_session()
        ),
    )
    called = {"n": 0}

    def fake_assess(**kw):
        called["n"] += 1
        return ResearchNeedAssessmentResult(
            ok=True, decision=DECISION_SKIP, reason="仍主观"
        )

    monkeypatch.setattr(
        "app.services.research.external_research_session.assess_research_need",
        fake_assess,
    )
    monkeypatch.setattr(
        "app.services.research.external_research_session._collect_material_signals",
        lambda s: ([], [], ""),
    )
    out = assess_and_run_for_session(sess, force=True)
    assert called["n"] == 1
    assert out["external_research_idempotent_hit"] is False
    assert out["external_research_status"] == STATUS_SKIPPED


def test_skip_does_not_call_research(monkeypatch):
    called = {"research": 0}

    def fake_assess(**kw):
        return ResearchNeedAssessmentResult(
            ok=True, decision=DECISION_SKIP, reason="主观分享"
        )

    def boom(**kw):
        called["research"] += 1
        raise AssertionError("no research")

    monkeypatch.setattr(
        "app.services.research.external_research_session.assess_research_need",
        fake_assess,
    )
    monkeypatch.setattr(
        "app.services.research.external_research_session.run_external_research",
        boom,
    )
    monkeypatch.setattr(
        "app.services.research.external_research_session._collect_material_signals",
        lambda s: ([], [], ""),
    )
    out = assess_and_run_for_session(_base_session())
    assert called["research"] == 0
    assert out["external_research_status"] == STATUS_SKIPPED


def test_assessment_failed_not_skipped(monkeypatch):
    def fail(**kw):
        return ResearchNeedAssessmentResult(
            ok=False, error="llm_invoke_fail:Timeout", decision=DECISION_SKIP
        )

    monkeypatch.setattr(
        "app.services.research.external_research_session.assess_research_need",
        fail,
    )
    monkeypatch.setattr(
        "app.services.research.external_research_session._collect_material_signals",
        lambda s: ([], [], ""),
    )
    monkeypatch.setattr(
        "app.services.research.external_research_session.run_external_research",
        lambda **kw: (_ for _ in ()).throw(AssertionError("no react")),
    )
    out = assess_and_run_for_session(_base_session())
    assert out["external_research_status"] == STATUS_ASSESSMENT_FAILED
    assert out["external_research_status"] != STATUS_SKIPPED


def test_required_runs_research_and_persists_block(monkeypatch):
    def fake_assess(**kw):
        return ResearchNeedAssessmentResult(
            ok=True,
            decision=DECISION_REQUIRED,
            reason="需核验代表作",
            research_targets=[
                ResearchTarget(claim="鹿乃代表作归属", priority="high")
            ],
        )

    def fake_research(**kw):
        assert kw.get("skip_trigger_gate") is True
        assert kw.get("precomputed_claims")
        return ExternalFactBlock(
            status=TASK_STATUS_COMPLETED,
            items=[
                ExternalFactItem(
                    claim_id="c1",
                    claim="鹿乃代表作归属",
                    status=FACT_STATUS_SUPPORTED,
                    conclusion="已核实",
                )
            ],
        )

    monkeypatch.setattr(
        "app.services.research.external_research_session.assess_research_need",
        fake_assess,
    )
    monkeypatch.setattr(
        "app.services.research.external_research_session.run_external_research",
        fake_research,
    )
    monkeypatch.setattr(
        "app.services.research.external_research_session._collect_material_signals",
        lambda s: (["笔记主张"], [], "标题"),
    )
    monkeypatch.setattr(
        "app.services.research.external_research_session.generate_claims",
        lambda **kw: (_ for _ in ()).throw(AssertionError("no gen")),
    )
    out = assess_and_run_for_session(_base_session())
    assert out["external_research_status"] == STATUS_COMPLETED
    assert out["external_fact_block"]["items"][0]["claim"] == "鹿乃代表作归属"
    assert out["external_research_context_fingerprint"]


def test_merge_keeps_applicable_supported(monkeypatch):
    prev = ExternalFactBlock(
        status=TASK_STATUS_COMPLETED,
        items=[
            ExternalFactItem(
                claim_id="c0",
                claim="鹿乃代表作归属",
                status=FACT_STATUS_SUPPORTED,
                conclusion="旧结论",
            ),
            ExternalFactItem(
                claim_id="c_old",
                claim="完全无关的旧票价规则",
                status=FACT_STATUS_SUPPORTED,
                conclusion="应丢弃",
            ),
            ExternalFactItem(
                claim_id="c_p",
                claim="近况公司名",
                status=FACT_STATUS_PARTIAL,
                conclusion="未完全解决",
            ),
        ],
    )
    sess = _base_session(external_fact_block=prev.model_dump(mode="json"))

    def fake_assess(**kw):
        return ResearchNeedAssessmentResult(
            ok=True,
            decision=DECISION_REQUIRED,
            research_targets=[ResearchTarget(claim="鹿乃代表作归属")],
        )

    def fake_research(**kw):
        return ExternalFactBlock(
            status=TASK_STATUS_COMPLETED,
            items=[
                ExternalFactItem(
                    claim_id="c1",
                    claim="鹿乃代表作归属",
                    status=FACT_STATUS_SUPPORTED,
                    conclusion="新结论",
                )
            ],
        )

    monkeypatch.setattr(
        "app.services.research.external_research_session.assess_research_need",
        fake_assess,
    )
    monkeypatch.setattr(
        "app.services.research.external_research_session.run_external_research",
        fake_research,
    )
    monkeypatch.setattr(
        "app.services.research.external_research_session._collect_material_signals",
        lambda s: ([], [], ""),
    )
    out = assess_and_run_for_session(sess)
    claims = [i["claim"] for i in out["external_fact_block"]["items"]]
    assert "鹿乃代表作归属" in claims
    assert "完全无关的旧票价规则" not in claims
    # 同主张以新结论覆盖
    item = next(
        i for i in out["external_fact_block"]["items"] if i["claim"] == "鹿乃代表作归属"
    )
    assert item["conclusion"] == "新结论"


def test_discussion_block_marks_partial_not_as_fact():
    block = ExternalFactBlock(
        status=TASK_STATUS_COMPLETED,
        items=[
            ExternalFactItem(
                claim_id="c1",
                claim="代表作清单",
                status=FACT_STATUS_PARTIAL,
                conclusion="仅部分支持",
                limitations=["未穷尽"],
            )
        ],
    )
    text = build_discussion_external_facts_block(block)
    assert "供选题讨论" in text
    assert "不得说成已经核实" in text or "不得" in text
    assert "partial" in text.lower() or "支持程度不足" in text or "partial" in text


def test_old_session_without_fields_compatible(monkeypatch):
    """旧 session 无外研字段也能跑；缺省不炸。"""
    monkeypatch.setattr(
        "app.services.research.external_research_session.assess_research_need",
        lambda **kw: ResearchNeedAssessmentResult(
            ok=True, decision=DECISION_SKIP, reason="ok"
        ),
    )
    monkeypatch.setattr(
        "app.services.research.external_research_session._collect_material_signals",
        lambda s: ([], [], ""),
    )
    bare = {
        "research_session_id": "old",
        "user_goal_raw": "x",
        "research_brief": {"subject": "x", "task_goal": "y", "content_angle": ""},
        "material_refs": {"note_ids": [], "run_ids": []},
    }
    out = assess_and_run_for_session(bare)
    assert out["external_research_status"] == STATUS_SKIPPED
    assert "external_research_context_fingerprint" in out


def test_material_chat_injection_helper_read_only():
    """模拟 material-chat 注入路径：只读 FactBlock，拼进 materials_block。"""
    materials_block = "【笔记】样例"
    raw_block = ExternalFactBlock(
        status=TASK_STATUS_COMPLETED,
        items=[
            ExternalFactItem(
                claim_id="c1",
                claim="发行信息",
                status=FACT_STATUS_SUPPORTED,
                conclusion="已核实发行年",
            )
        ],
    ).model_dump(mode="json")
    fact = ExternalFactBlock.model_validate(raw_block)
    ext_text = build_discussion_external_facts_block(fact)
    assert ext_text
    merged = (materials_block.rstrip() + "\n\n" + ext_text).strip()
    assert "【笔记】样例" in merged
    assert "供选题讨论" in merged
    assert "发行信息" in merged


def test_session_patch_persists_external_fields(tmp_path, monkeypatch):
    """旧 session 无外研字段；patch 后可读回。"""
    import app.services.research.session_store as ss

    monkeypatch.setattr(ss, "SESSIONS_DIR", tmp_path)
    # bypass id validation for test id format if needed
    sid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    rec = {
        "research_session_id": sid,
        "user_goal_raw": "g",
        "research_brief": None,
        "stage": "created",
        "run_ids": [],
        "active_run_id": None,
        "material_refs": {"run_id": None, "run_ids": [], "note_ids": [], "notes": []},
        "messages": [],
        "created_at": "t0",
        "updated_at": "t0",
    }
    ss.atomic_write_json(ss.session_path(sid), rec)
    updated = ss.patch_session(
        sid,
        {
            "external_research_status": STATUS_SKIPPED,
            "external_research_assessment": {"decision": "SKIP"},
            "external_fact_block": None,
            "external_research_updated_at": "t1",
            "external_research_context_fingerprint": "fp1",
        },
    )
    assert updated["external_research_status"] == STATUS_SKIPPED
    assert updated["external_research_context_fingerprint"] == "fp1"
    loaded = ss.load_session(sid)
    assert loaded["external_research_status"] == STATUS_SKIPPED


# ── 下游消费最小补丁 · 离线验收（冻结稿 §7）─────────────────────────────


def _load_t3_block() -> ExternalFactBlock:
    raw = json.loads(_T3_FACT_BLOCK.read_text(encoding="utf-8"))
    return ExternalFactBlock.model_validate(raw)


def test_accept_01_merge_keeps_t3_findings_and_advice():
    """验收1：Session merge 保留 T3 findings 5→5 与 advice。"""
    prev = _load_t3_block()
    # 模拟成功写入时已打块戳
    prev.research_meta = dict(prev.research_meta or {})
    prev.research_meta[FACT_BLOCK_CONTEXT_FINGERPRINT_KEY] = "fp_t3"
    fresh = ExternalFactBlock(
        status=TASK_STATUS_COMPLETED,
        items=[],
        content_findings=[],
        research_advice="",
        research_meta={},
    )
    merged = _merge_fact_blocks(
        previous=prev,
        fresh=fresh,
        active_claims=[],
        same_context=True,
        context_fingerprint="fp_t3",
    )
    assert len(merged.content_findings) == 5
    assert (merged.research_advice or "").strip()
    assert merged.research_meta.get(FACT_BLOCK_CONTEXT_FINGERPRINT_KEY) == "fp_t3"

    # fresh 非空 findings 优先
    one = ContentFinding(
        direction_id="d9",
        finding="新发现",
        support_status=FACT_STATUS_SUPPORTED,
        sources=[
            ExternalSource(
                title="t",
                url="https://example.com/x",
                kind="page_excerpt",
                relevant_excerpt="正文摘录",
            )
        ],
    )
    merged2 = _merge_fact_blocks(
        previous=prev,
        fresh=ExternalFactBlock(
            status=TASK_STATUS_COMPLETED,
            content_findings=[one],
            research_advice="新建议",
        ),
        active_claims=[],
        same_context=True,
        context_fingerprint="fp_t3",
    )
    assert len(merged2.content_findings) == 1
    assert merged2.content_findings[0].direction_id == "d9"
    assert merged2.research_advice == "新建议"


def test_accept_02_compose_supported_has_url_and_excerpt():
    """验收2：有效 supported Finding 材料含 URL 与摘录。"""
    block = _load_t3_block()
    text = compose_external_reference_material(block, for_writer=True)
    assert "https://ja.wikipedia.org/wiki/" in text
    assert "原文：" in text or "別名" in text
    assert "可作事实依据" in text


def test_accept_03_weak_findings_not_written_as_facts():
    """验收3：partial/unverified（含 sanctuary、Hiraeth）不得包装成可靠事实。"""
    block = _load_t3_block()
    text = compose_external_reference_material(block, for_writer=True)
    assert "sanctuary" in text
    assert "Hiraeth" in text
    # 使用边界必须明确：不得直接当成确定事实 / 不得写成已确认事实
    assert (
        "不得直接当成确定事实" in text
        or "不得写成已确认事实" in text
        or "不得作为正文事实" in text
    )
    # sanctuary/Hiraeth 不得出现在「可作事实依据」强段
    if "【可直接陈述】" in text:
        strong = text.split("【可直接陈述】", 1)[0]
        assert "sanctuary" not in strong
        assert "Hiraeth" not in strong
    # 三态分段必须在位
    assert "【线索性参考】" in text or "【冲突或不可用】" in text
    assert "可改写草稿：【原创】sanctuary" not in text
    assert "可改写草稿：【鹿乃】原创单曲MV《Hiraeth》" not in text


def test_accept_04_discussion_findings_only_nonempty():
    """验收4：仅 findings、无 items 时讨论材料仍非空。"""
    finding = ContentFinding(
        direction_id="d1",
        subject_label="仅发现",
        finding="有正文支撑的发现",
        support_status=FACT_STATUS_SUPPORTED,
        sources=[
            ExternalSource(
                title="页",
                url="https://example.com/a",
                kind="page_excerpt",
                relevant_excerpt="可核对摘录",
            )
        ],
    )
    block = ExternalFactBlock(
        status=TASK_STATUS_COMPLETED,
        items=[],
        content_findings=[finding],
        research_advice="可从人物档案切入",
    )
    text = build_discussion_external_facts_block(block)
    assert text
    assert "供选题讨论" in text
    assert "内容发现" in text
    assert "https://example.com/a" in text
    assert "研究建议" in text


def test_accept_05_material_excludes_research_meta_keys():
    """验收5：材料字符串不含 finish_observability / agent_tail 等 meta。"""
    block = _load_t3_block()
    # 故意把危险键塞进 advice / finding 旁路，compose 仍应清洗键名
    block.research_advice = "建议 finish_observability 勿入稿 agent_tail_messages"
    text_w = compose_external_reference_material(block, for_writer=True)
    text_d = compose_external_reference_material(block, for_writer=False)
    for t in (text_w, text_d):
        assert "finish_observability" not in t
        assert "agent_tail_messages" not in t
        assert "fact_block_context_fingerprint" not in t


def test_accept_06_items_builder_unchanged_header():
    """验收6：既有 build_external_reference_block(items) 行为不回退。"""
    items = [
        ExternalFactItem(
            claim_id="c1",
            claim="票务规则",
            status=FACT_STATUS_SUPPORTED,
            conclusion="已核实",
            sources=[
                ExternalSource(
                    title="官方",
                    url="https://help.example.com/x",
                    source_type="official",
                    relevant_excerpt="超出限购",
                )
            ],
        ),
        ExternalFactItem(
            claim_id="c2",
            claim="部分规则",
            status=FACT_STATUS_PARTIAL,
            conclusion="仅部分",
        ),
    ]
    b = build_external_reference_block(items)
    assert EXTERNAL_BLOCK_HEADER in b
    assert "[supported]" in b
    assert "[partial" in b
    assert "https://help.example.com/x" in b
    assert "【线索性参考】" in b
    assert "【可直接陈述】" in b


def test_accept_07_dual_channel_keeps_two_partitions():
    """验收7：同主题 items+findings 并存时保留两个明确分区。"""
    finding = ContentFinding(
        direction_id="d1",
        subject_label="鹿乃",
        finding="维基支持的人物档案",
        support_status=FACT_STATUS_SUPPORTED,
        sources=[
            ExternalSource(
                title="wiki",
                url="https://ja.wikipedia.org/wiki/x",
                kind="page_excerpt",
                relevant_excerpt="生誕 12月24日",
            )
        ],
    )
    item = ExternalFactItem(
        claim_id="c1",
        claim="鹿乃活动起点",
        status=FACT_STATUS_UNVERIFIED,
        conclusion="未核实",
    )
    block = ExternalFactBlock(
        status=TASK_STATUS_COMPLETED,
        items=[item],
        content_findings=[finding],
    )
    text = compose_external_reference_material(block, for_writer=True)
    assert "【内容发现（content_findings）】" in text
    assert "【主张核验（items）】" in text
    assert "可作事实依据" in text
    assert "[unverified" in text
    # 不得因同主题把弱 items 与强 findings 混成单一事实结论块
    assert EXTERNAL_BLOCK_HEADER not in text


def test_accept_08_pseudo_supported_not_in_strong_section():
    """验收8：伪 supported（无来源/无摘录）不得进入可写事实段。"""
    pseudo = ContentFinding(
        direction_id="d1",
        finding="看起来像事实但无来源",
        support_status=FACT_STATUS_SUPPORTED,
        sources=[],
        usable_snippet="不可抄写伪草稿",
    )
    text = build_content_findings_reference_block([pseudo])
    # 伪 supported（状态与证据不一致）必须离开「可直接陈述」段
    assert "【可直接陈述】" not in text
    assert "可作事实依据" not in text
    assert "可改写草稿" not in text
    # 必须落到线索性参考或冲突段
    assert "【线索性参考】" in text or "【冲突或不可用】" in text


def test_accept_09_same_block_fp_retains_empty_fresh_findings():
    """验收9：块戳一致时 empty fresh 保留 previous findings。"""
    prev = ExternalFactBlock(
        status=TASK_STATUS_COMPLETED,
        content_findings=[
            ContentFinding(direction_id="d1", finding="旧发现", support_status="partial")
        ],
        research_advice="旧建议",
        research_meta={FACT_BLOCK_CONTEXT_FINGERPRINT_KEY: "fp_same"},
    )
    fresh = ExternalFactBlock(status=TASK_STATUS_COMPLETED, content_findings=[])
    merged = _merge_fact_blocks(
        previous=prev,
        fresh=fresh,
        active_claims=[],
        same_context=True,
        context_fingerprint="fp_same",
    )
    assert len(merged.content_findings) == 1
    assert merged.content_findings[0].finding == "旧发现"
    assert merged.research_advice == "旧建议"


def test_accept_10_cross_topic_clears_stale_findings():
    """验收10：跨主题（块戳≠当前 fp）empty fresh 不得残留旧 findings。"""
    prev = ExternalFactBlock(
        status=TASK_STATUS_COMPLETED,
        content_findings=[
            ContentFinding(direction_id="d1", finding="旧主题发现", support_status="partial")
        ],
        research_advice="旧主题建议",
        research_meta={FACT_BLOCK_CONTEXT_FINGERPRINT_KEY: "fp_old"},
    )
    fresh = ExternalFactBlock(status=TASK_STATUS_COMPLETED, content_findings=[])
    merged = _merge_fact_blocks(
        previous=prev,
        fresh=fresh,
        active_claims=[],
        same_context=False,  # fp_old != fp_new
        context_fingerprint="fp_new",
    )
    assert merged.content_findings == []
    assert merged.research_advice == ""
    assert merged.research_meta.get(FACT_BLOCK_CONTEXT_FINGERPRINT_KEY) == "fp_new"


def test_accept_11_session_fp_updated_but_block_stamp_old_no_inherit():
    """验收11：SKIP 更新了 session_fp 但块戳仍旧 → 不得用 session_fp 继承。"""
    # 旧块戳仍属旧主题；session_fp 已被 SKIP 写成新 fp（模拟错位）
    prev = ExternalFactBlock(
        status=TASK_STATUS_COMPLETED,
        content_findings=[
            ContentFinding(direction_id="d1", finding="旧块", support_status="partial")
        ],
        research_meta={FACT_BLOCK_CONTEXT_FINGERPRINT_KEY: "fp_old_topic"},
    )
    session_fp = "fp_new_topic"  # SKIP 后已变
    current_fp = "fp_new_topic"
    # 正确：用块戳，不读 session_fp
    prev_block_fp = str(
        (prev.research_meta or {}).get(FACT_BLOCK_CONTEXT_FINGERPRINT_KEY) or ""
    )
    same_context = bool(prev_block_fp) and (prev_block_fp == current_fp)
    # 若误用 session_fp == current_fp 会得到 True
    wrong_same = session_fp == current_fp
    assert wrong_same is True
    assert same_context is False

    merged = _merge_fact_blocks(
        previous=prev,
        fresh=ExternalFactBlock(status=TASK_STATUS_COMPLETED, content_findings=[]),
        active_claims=[],
        same_context=same_context,
        context_fingerprint=current_fp,
    )
    assert merged.content_findings == []


def test_accept_no_stamp_never_inherits():
    """旧块无指纹一律不继承。"""
    prev = ExternalFactBlock(
        status=TASK_STATUS_COMPLETED,
        content_findings=[
            ContentFinding(direction_id="d1", finding="无戳旧块", support_status="partial")
        ],
        research_meta={},
    )
    prev_block_fp = str(
        (prev.research_meta or {}).get(FACT_BLOCK_CONTEXT_FINGERPRINT_KEY) or ""
    )
    same_context = bool(prev_block_fp) and (prev_block_fp == "fp_now")
    assert same_context is False
    merged = _merge_fact_blocks(
        previous=prev,
        fresh=ExternalFactBlock(status=TASK_STATUS_COMPLETED, content_findings=[]),
        active_claims=[],
        same_context=same_context,
        context_fingerprint="fp_now",
    )
    assert merged.content_findings == []


# ── 预算压力补充（只读验证；不改业务代码）──────────────────────────────


def _pressure_supported_finding(idx: int, *, long_body: bool = True) -> ContentFinding:
    """构造可识别的有效 supported：唯一 URL + 唯一摘录标记。"""
    body = (
        f"SUPPORTED_BODY_{idx}_"
        + ("长正文压力填充：" + ("甲乙丙丁戊己庚辛壬癸" * 12))
        if long_body
        else f"短发现{idx}"
    )
    return ContentFinding(
        direction_id=f"d{idx}",
        subject_label=f"对象S{idx}",
        finding=body,
        support_status=FACT_STATUS_SUPPORTED,
        usage_hint=f"HINT_S{idx}_边界说明请保留",
        open_questions=[f"OQ_S{idx}_待核实"],
        usable_snippet=f"SNIPPET_S{idx}_可改写草稿不应优先于证据",
        sources=[
            ExternalSource(
                title=f"来源标题S{idx}",
                url=f"https://evidence.example.com/s{idx}",
                kind="page_excerpt",
                relevant_excerpt=f"EXCERPT_MARKER_S{idx}_核对正文",
            )
        ],
    )


def _pressure_block() -> ExternalFactBlock:
    """多条 supported + 长正文 + 多弱 Finding + items，制造截断压力。"""
    strong = [_pressure_supported_finding(i, long_body=True) for i in range(1, 5)]
    weak = [
        ContentFinding(
            direction_id=f"dw{i}",
            subject_label=f"弱对象W{i}",
            finding=f"弱线索摘要W{i}：" + ("未核实细节" * 8),
            support_status=FACT_STATUS_UNVERIFIED
            if i % 2
            else FACT_STATUS_PARTIAL,
            usable_snippet=f"WEAK_SNIPPET_W{i}_不得出现在弱段",
            sources=[
                ExternalSource(
                    title=f"弱来源W{i}",
                    url=f"https://weak.example.com/w{i}",
                    kind="search_snippet",
                    relevant_excerpt=f"weak_excerpt_w{i}",
                )
            ],
        )
        for i in range(1, 5)
    ]
    # 伪 supported：状态 supported 但无来源
    weak.append(
        ContentFinding(
            direction_id="d_pseudo",
            subject_label="伪supported",
            finding="看起来确定但无证据字段",
            support_status=FACT_STATUS_SUPPORTED,
            sources=[],
            usable_snippet="PSEUDO_SNIPPET_不得进强段",
        )
    )
    items = [
        ExternalFactItem(
            claim_id=f"c{i}",
            claim=f"主张核验条目{i}：" + ("清单细节" * 10),
            status=FACT_STATUS_UNVERIFIED,
            conclusion="未核实",
        )
        for i in range(1, 4)
    ]
    return ExternalFactBlock(
        status=TASK_STATUS_COMPLETED,
        items=items,
        content_findings=strong + weak,
        research_advice="压力测试建议勿当事实",
    )


def _supported_evidence_survival(text: str, idxs: Sequence[int]) -> Dict[str, Any]:
    """对每条 supported：是否仍以强标签出现，以及 URL/摘录是否完整。"""
    rows = []
    # 按「条目」判定：某对象所在的那一行是否带强标签。
    # 不能用「全文含强标签 且 全文含该对象」——那会把被降级的条目误判成强条目。
    item_lines: Dict[str, str] = {}
    for line in text.split("\n"):
        for i in idxs:
            if f"对象S{i}" in line:
                item_lines[f"S{i}"] = line
    for i in idxs:
        label = f"对象S{i}"
        url = f"https://evidence.example.com/s{i}"
        excerpt = f"EXCERPT_MARKER_S{i}_核对正文"
        # 该条目自身所在行带强标签 → 进入可写事实段
        in_strong = "可作事实依据" in item_lines.get(f"S{i}", "")
        has_url = url in text
        has_excerpt = excerpt in text
        # 关键：以强标签呈现却丢失证据 → 截断伤害
        evidence_ok = (not in_strong) or (has_url and has_excerpt)
        rows.append(
            {
                "idx": i,
                "in_strong": in_strong,
                "has_url": has_url,
                "has_excerpt": has_excerpt,
                "evidence_ok": evidence_ok,
            }
        )
    return {
        "rows": rows,
        "strong_count": sum(1 for r in rows if r["in_strong"]),
        "intact_count": sum(
            1 for r in rows if r["in_strong"] and r["has_url"] and r["has_excerpt"]
        ),
        "harmed": [r["idx"] for r in rows if not r["evidence_ok"]],
    }


def test_budget_pressure_multi_supported_without_weak_survives():
    """对照：4 条长正文 supported + items、无弱 Finding 均分时，证据完整存活。"""
    strong = [_pressure_supported_finding(i, long_body=True) for i in range(1, 5)]
    block = ExternalFactBlock(
        status=TASK_STATUS_COMPLETED,
        items=[
            ExternalFactItem(
                claim_id="c1",
                claim="对照主张",
                status=FACT_STATUS_UNVERIFIED,
                conclusion="未核实",
            )
        ],
        content_findings=strong,
    )
    text = compose_external_reference_material(block, for_writer=True)
    report = _supported_evidence_survival(text, [1, 2, 3, 4])
    assert "【内容发现（content_findings）】" in text
    assert "【主张核验（items）】" in text
    assert report["strong_count"] == 4, report
    assert report["harmed"] == [], report


def test_budget_pressure_multi_supported_source_survival():
    """补充压力：4 长 supported + 多弱 Finding + items。

    规则：若某条仍以「可作事实依据」出现，则其唯一 URL 与摘录标记必须同时保留。
    整条被预算丢掉可接受；半截 supported（有标签无证据）不可接受。

    已知残留：弱段占 35% 后强段 per-item 过紧时，会出现「标签+正文在、URL/摘录丢」。
    本用例刻意钉死该边界；失败则讨论最小修复，不在本步改业务代码。
    """
    block = _pressure_block()
    text = compose_external_reference_material(block, for_writer=True)
    report = _supported_evidence_survival(text, [1, 2, 3, 4])

    assert "【内容发现（content_findings）】" in text
    assert "【主张核验（items）】" in text
    assert "PSEUDO_SNIPPET_不得进强段" not in text
    assert "WEAK_SNIPPET_W" not in text
    assert report["strong_count"] >= 1, report
    assert report["harmed"] == [], (
        "supported 半截截断（保留标签但丢失 URL/摘录）："
        f"{report}"
    )


def test_budget_pressure_findings_only_tight_budget():
    """补充压力：仅 4 条长 supported、budget=900。

    对照实测：budget=1400 时 4 条证据完整；900 时易半截。钉死紧预算边界。
    """
    strong = [_pressure_supported_finding(i, long_body=True) for i in range(1, 5)]
    intact = _supported_evidence_survival(
        build_content_findings_reference_block(strong, budget=1400), [1, 2, 3, 4]
    )
    assert intact["harmed"] == [], f"1400 对照应完整：{intact}"

    text = build_content_findings_reference_block(strong, budget=900)
    report = _supported_evidence_survival(text, [1, 2, 3, 4])
    assert report["strong_count"] >= 1, report
    assert report["harmed"] == [], f"紧预算半截截断：{report}"
