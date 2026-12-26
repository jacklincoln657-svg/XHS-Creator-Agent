# -*- coding: utf-8 -*-
"""阶段 A：Direct 吸收模块二机会服务（无 LIVE_LLM / REAL_CRAWL）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.schemas import NoteItem, ResearchBrief
from app.services.direct import insights_service as dis
from app.services.direct import task_service as dts
from app.services.content_opportunity import ContentOpportunity, EvidenceRef, OpportunityPack
from app.services.direct.task_store import load_task, save_task


@pytest.fixture()
def tasks_dir(tmp_path, monkeypatch):
    d = tmp_path / "direct_tasks"
    d.mkdir()
    monkeypatch.setattr("app.services.direct.task_store.TASKS_DIR", d)
    return d


def _ready_brief() -> ResearchBrief:
    return ResearchBrief.model_validate(
        {
            "status": "ready",
            "assistant_reply": "ok",
            "subject": "郴州旅游",
            "domain": "旅游",
            "task_goal": "分享",
            "search_keywords": ["郴州"],
            "exclude_terms": [],
            "clarifying_question": "",
        }
    )


def _bind_results_ready(task_id: str, run_id: str) -> None:
    rec = load_task(task_id)
    assert rec
    rec["stage"] = "results_ready"
    rec["run_id"] = run_id
    rec["preview_id"] = "prev_x"
    rec["scope_fingerprint"] = "fp_x"
    rec["research_brief"] = _ready_brief().model_dump(mode="json")
    rec["result_snapshot"] = {
        "count": 2,
        "sample_titles": ["东江湖避坑", "苏仙岭一日游"],
        "has_items": True,
        "run_status": "succeeded",
    }
    save_task(rec)


def _items():
    return [
        {
            "title": "东江湖避坑",
            "content": "停车难，建议早去，避开周末高峰。",
            "likes": 10,
            "comments": 5,
            "url": "https://www.xiaohongshu.com/explore/aaaaaaaaaaaaaaaa",
        },
        {
            "title": "苏仙岭一日游",
            "content": "风景不错，可找机位拍照，但人多时体验差。",
            "likes": 8,
            "comments": 3,
            "url": "https://www.xiaohongshu.com/explore/bbbbbbbbbbbbbbbb",
        },
    ]


def _mock_run(monkeypatch, run_id: str, items):
    monkeypatch.setattr(
        dis,
        "load_run",
        lambda rid: {"run_id": rid, "status": "succeeded", "result_available": True}
        if rid == run_id
        else None,
    )
    monkeypatch.setattr(
        dis,
        "load_result",
        lambda rid: {"count": len(items), "items": items} if rid == run_id else None,
    )
    monkeypatch.setattr(dis, "load_bundle", lambda _nid: None)
    monkeypatch.setattr(dis, "count_materials_with_comment_text", lambda _notes: 0)


def _pack_with(
    *titles_and_ev,
    audience_need: str = "想避坑",
    with_comment_kind: bool = False,
) -> OpportunityPack:
    opps = []
    for i, (title, text) in enumerate(titles_and_ev):
        kind = "comment" if with_comment_kind else "body"
        opps.append(
            ContentOpportunity(
                title=title,
                audience_need=audience_need,
                novelty=f"价值{i}",
                limitations="样本有限",
                evidence=[
                    EvidenceRef(
                        note_id="aaaaaaaaaaaaaaaa",
                        note_title="东江湖避坑",
                        kind=kind,
                        text=text,
                    )
                ],
                evidence_strength="medium",
            )
        )
    return OpportunityPack(
        opportunities=opps,
        observed_facts=["游客关心停车"],
        limitations=["样本有限"],
        note_ids_used=["aaaaaaaaaaaaaaaa"],
        degraded=[],
    )


def test_reads_only_bound_run_materials(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="郴州旅游", user_goal="分享")
    _bind_results_ready(t["task_id"], "run_own")
    _mock_run(monkeypatch, "run_own", _items())

    seen = {"notes": None}

    def build(notes, **kwargs):
        seen["notes"] = notes
        assert all(isinstance(n, NoteItem) for n in notes)
        assert any("东江湖" in n.title for n in notes)
        return _pack_with(("避坑清单", "停车难"), ("人少时段", "人多体验差"))

    out = dis.prepare_direct_insights(t["task_id"], build_fn=build)
    assert seen["notes"] is not None
    assert out["research_snapshot"]["source_run_id"] == "run_own"
    assert out["research_snapshot"]["engine"] == "content_opportunity"
    assert len(out["angle_candidates"]) == 2
    # M2：不再按列表位次自动标「较推荐」
    assert all(c.get("is_recommended") is False for c in out["angle_candidates"])


def test_evidence_traceable_with_note_id(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_results_ready(t["task_id"], "run_ev")
    _mock_run(monkeypatch, "run_ev", _items())

    out = dis.prepare_direct_insights(
        t["task_id"],
        build_fn=lambda notes, **kw: _pack_with(("避坑清单", "停车难")),
    )
    c = out["angle_candidates"][0]
    assert c["evidence"]
    assert c["evidence"][0].get("note_id") == "aaaaaaaaaaaaaaaa"
    assert c["opportunity"]["evidence"][0]["text"] == "停车难"


def test_no_evidence_candidates_filtered(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_results_ready(t["task_id"], "run_ne")
    _mock_run(monkeypatch, "run_ne", _items())

    def build(notes, **kw):
        return OpportunityPack(
            opportunities=[
                ContentOpportunity(
                    title="无证据选题",
                    audience_need="x",
                    evidence=[],
                ),
                ContentOpportunity(
                    title="有证据",
                    audience_need="y",
                    evidence=[
                        EvidenceRef(
                            note_id="aaaaaaaaaaaaaaaa",
                            note_title="东江湖避坑",
                            kind="body",
                            text="停车难",
                        )
                    ],
                ),
            ],
            observed_facts=[],
            limitations=[],
        )

    out = dis.prepare_direct_insights(t["task_id"], build_fn=build)
    titles = [c["title"] for c in out["angle_candidates"]]
    assert "无证据选题" not in titles
    assert "有证据" in titles


def test_no_comment_strips_comment_audience_signals(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_results_ready(t["task_id"], "run_nc")
    _mock_run(monkeypatch, "run_nc", _items())
    # count_materials_with_comment_text already 0 via mock

    def build(notes, **kw):
        return _pack_with(("评论向选题", "求避坑"), with_comment_kind=True)

    out = dis.prepare_direct_insights(t["task_id"], build_fn=build)
    # comment-only evidence dropped → 无候选或仅剩非评论
    assert out["angle_candidates"] == []
    assert out["research_snapshot"]["audience_signals"] == []
    assert any("评论正文" in g for g in out["research_snapshot"]["gaps"])


def test_max_three_candidates(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_results_ready(t["task_id"], "run_3")
    _mock_run(monkeypatch, "run_3", _items())

    def build(notes, **kw):
        return _pack_with(
            ("一", "a1"),
            ("二", "a2"),
            ("三", "a3"),
            ("四", "a4"),
        )

    # _pack_with only takes *titles - fix with manual pack
    def build4(notes, **kw):
        opps = []
        for i, title in enumerate(["一", "二", "三", "四"], start=1):
            opps.append(
                ContentOpportunity(
                    title=title,
                    audience_need="n",
                    novelty="v",
                    evidence=[
                        EvidenceRef(
                            note_id="aaaaaaaaaaaaaaaa",
                            note_title="东江湖避坑",
                            kind="body",
                            text=f"t{i}",
                        )
                    ],
                )
            )
        return OpportunityPack(opportunities=opps, observed_facts=[], limitations=[])

    out = dis.prepare_direct_insights(t["task_id"], build_fn=build4)
    assert len(out["angle_candidates"]) == 3


def test_feedback_rebuilds_candidates(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_results_ready(t["task_id"], "run_fb")
    _mock_run(monkeypatch, "run_fb", _items())

    calls = {"fb": []}

    def build(notes, **kw):
        calls["fb"].append(kw.get("user_feedback") or "")
        suffix = "调" if kw.get("user_feedback") else "初"
        return _pack_with((f"选题{suffix}", "停车难"))

    dis.prepare_direct_insights(t["task_id"], build_fn=build)
    out = dis.adjust_direct_angles(
        t["task_id"], feedback="更想突出人物关系", build_fn=build
    )
    assert calls["fb"][-1] == "更想突出人物关系"
    assert "调" in out["angle_candidates"][0]["title"]


def test_adjust_failure_keeps_old_state(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_results_ready(t["task_id"], "run_fail")
    _mock_run(monkeypatch, "run_fail", _items())

    def build_ok(notes, **kw):
        return _pack_with(("稳定选题", "停车难"))

    out = dis.prepare_direct_insights(t["task_id"], build_fn=build_ok)
    aid = out["angle_candidates"][0]["angle_id"]
    dis.confirm_direct_angle(t["task_id"], angle_id=aid)
    before = load_task(t["task_id"])
    assert before["stage"] == "angle_confirmed"
    assert before["angle_snapshot"]

    def build_boom(notes, **kw):
        raise RuntimeError("llm down")

    with pytest.raises(dis.DirectTaskInsightsError) as ei:
        dis.adjust_direct_angles(t["task_id"], feedback="换个角度", build_fn=build_boom)
    assert ei.value.code == "insights_failed"

    after = load_task(t["task_id"])
    assert after["stage"] == "angle_confirmed"
    assert after["angle_snapshot"]["angle_id"] == aid
    assert after["angle_candidates"][0]["title"] == "稳定选题"


def test_adjust_success_clears_confirm(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_results_ready(t["task_id"], "run_ok")
    _mock_run(monkeypatch, "run_ok", _items())

    def build(notes, **kw):
        tag = "新" if kw.get("user_feedback") else "旧"
        return _pack_with((f"{tag}选题", "停车难"))

    out = dis.prepare_direct_insights(t["task_id"], build_fn=build)
    dis.confirm_direct_angle(t["task_id"], angle_id=out["angle_candidates"][0]["angle_id"])
    adj = dis.adjust_direct_angles(t["task_id"], feedback="换切入", build_fn=build)
    assert adj["angle_snapshot"] is None
    assert load_task(t["task_id"])["angle_confirmed_at"] is None
    assert adj["task"]["stage"] == "angle_selection"
    assert "新" in adj["angle_candidates"][0]["title"]


def test_empty_candidates_clear_confirm_and_gaps(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_results_ready(t["task_id"], "run_empty")
    _mock_run(monkeypatch, "run_empty", _items())

    def build_one(notes, **kw):
        return _pack_with(("唯一", "停车难"))

    out = dis.prepare_direct_insights(t["task_id"], build_fn=build_one)
    dis.confirm_direct_angle(t["task_id"], angle_id=out["angle_candidates"][0]["angle_id"])

    def build_none(notes, **kw):
        return OpportunityPack(opportunities=[], observed_facts=[], limitations=["证据不足"])

    empty = dis.adjust_direct_angles(t["task_id"], feedback="只要硬证据", build_fn=build_none)
    assert empty["angle_candidates"] == []
    assert empty["angle_snapshot"] is None
    assert empty["task"]["stage"] == "insights_ready"
    assert empty["research_snapshot"]["gaps"]


def test_cross_task_angle_rejected(tasks_dir, monkeypatch):
    a = dts.create_direct_task(subject="A", user_goal="分享")
    b = dts.create_direct_task(subject="B", user_goal="分享")
    _bind_results_ready(a["task_id"], "run_a")
    _bind_results_ready(b["task_id"], "run_b")
    _mock_run(monkeypatch, "run_a", _items())
    monkeypatch.setattr(
        dis,
        "load_run",
        lambda rid: {"run_id": rid, "status": "succeeded", "result_available": True},
    )
    monkeypatch.setattr(
        dis,
        "load_result",
        lambda rid: {
            "count": 1,
            "items": [{"title": "B笔记", "content": "bbb" * 20, "url": "https://www.xiaohongshu.com/explore/bbbbbbbbbbbbbbbb"}],
        }
        if rid == "run_b"
        else {"count": 2, "items": _items()},
    )
    monkeypatch.setattr(dis, "load_bundle", lambda _nid: None)
    monkeypatch.setattr(dis, "count_materials_with_comment_text", lambda _notes: 0)

    out_a = dis.prepare_direct_insights(
        a["task_id"], build_fn=lambda notes, **kw: _pack_with(("A选", "停车难"))
    )
    out_b = dis.prepare_direct_insights(
        b["task_id"], build_fn=lambda notes, **kw: _pack_with(("B选", "机位"))
    )
    with pytest.raises(dis.DirectTaskInsightsError) as ei:
        dis.confirm_direct_angle(a["task_id"], angle_id=out_b["angle_candidates"][0]["angle_id"])
    assert ei.value.code == "angle_not_found"
    assert out_a["angle_candidates"][0]["title"] == "A选"


def test_confirm_saves_full_opportunity_snapshot(tasks_dir, monkeypatch):
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_results_ready(t["task_id"], "run_cf")
    _mock_run(monkeypatch, "run_cf", _items())
    out = dis.prepare_direct_insights(
        t["task_id"], build_fn=lambda notes, **kw: _pack_with(("避坑清单", "停车难"))
    )
    c1 = dis.confirm_direct_angle(t["task_id"], angle_id=out["angle_candidates"][0]["angle_id"])
    snap = c1["angle_snapshot"]
    assert snap["opportunity"]["title"] == "避坑清单"
    assert snap["opportunity"]["evidence"]
    assert "用户选中的内容机会" in (snap.get("writer_opportunity_block") or "")
    got = dis.get_direct_insights(t["task_id"])
    assert got["task"]["stage"] == "angle_confirmed"
    assert got["angle_confirmed_at"]


def test_api_prepare_adjust_confirm(tasks_dir, monkeypatch):
    client = TestClient(app)
    t = dts.create_direct_task(subject="旅游", user_goal="分享")
    _bind_results_ready(t["task_id"], "run_api")
    _mock_run(monkeypatch, "run_api", _items())

    def build(notes, **kw):
        tag = "反馈后" if kw.get("user_feedback") else "初始"
        return _pack_with((f"{tag}选题", "停车难"))

    monkeypatch.setattr(dis, "build_content_opportunities", build)

    r = client.post(f"/direct/tasks/{t['task_id']}/prepare-insights")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["research_snapshot"]["engine"] == "content_opportunity"
    assert len(body["angle_candidates"]) <= 3
    aid = body["angle_candidates"][0]["angle_id"]

    r2 = client.post(f"/direct/tasks/{t['task_id']}/confirm-angle", json={"angle_id": aid})
    assert r2.status_code == 200
    assert r2.json()["angle_snapshot"]["opportunity"]

    r3 = client.post(
        f"/direct/tasks/{t['task_id']}/adjust-angles",
        json={"feedback": "不要写得太绝对"},
    )
    assert r3.status_code == 200
    assert r3.json()["angle_snapshot"] is None
    assert "反馈后" in r3.json()["angle_candidates"][0]["title"]


def test_frontend_still_has_direct_angle_ui():
    html = Path("static/generate.html").read_text(encoding="utf-8")
    assert "prepare-insights" in html
    assert "adjust-angles" in html
    assert "confirm-angle" in html
    assert "directAnglesBox" in html
    # M2：不再按 is_recommended 渲染推荐标签；仍须用户点选
    assert "c.is_recommended" not in html
    assert "directSelectedAngleId" in html


def test_module2_opportunity_tests_still_importable():
    from app.services.content_opportunity import build_content_opportunities, _finalize_opportunities

    assert callable(build_content_opportunities)
    assert callable(_finalize_opportunities)
