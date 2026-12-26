# -*- coding: utf-8 -*-
"""阶段六 A6-11 定向回归：下游打捞通道。

核心断言：
1. **泛化护栏** —— 实现与 prompt **不含任何题材词**；判据只来自 brief。
2. **不改动 v7** —— 下游通道开启/关闭，v7 入选集合**完全一致**。
3. **只处理 low** —— v7 判 high/medium/incomplete/failed 的候选不进入下游。
4. **互动量只做过滤与排序**，不进入 LLM 判据（vars_ 里无 likes/comments）。
5. **失败不伪装成 low** —— LLM 异常 → status=failed。
6. **合并规则** —— 主通道满额时下游不占名额；未满时按互动量降序补足。

**不跑全量，只跑本文件。**
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.models.schemas import NoteBundle, NoteMetaMetrics, ResearchBrief
from app.services.research.downstream_salvage import (
    PROMPT_PATH,
    PROMPT_VERSION,
    SalvageEval,
    evaluate_salvage_llm,
    merge_downstream,
    select_downstream_candidates,
)


# ── 夹具 ──────────────────────────────────────────────────────────────────


def _brief(**over) -> ResearchBrief:
    base = {
        "status": "ready",
        "assistant_reply": "好的，开始搜集素材。",
        "subject": "任意研究主题",
        "task_goal": "研究该主题的具体内容",
        "creation_goal": "写一篇关于该主题的笔记",
        "content_angle": "关系变化",
        "aliases": ["别名A"],
        "search_keywords": ["关键词A"],
    }
    base.update(over)
    return ResearchBrief.model_validate(base)


def _bundle(nid: str, *, title: str = "标题", body: str = "正文内容",
            likes: int = 0, collects: int = 0, comments: int = 0) -> NoteBundle:
    return NoteBundle(
        note_id=nid,
        title=title,
        url=f"https://www.xiaohongshu.com/explore/{nid}",
        raw_content=body,
        meta_metrics=NoteMetaMetrics(likes=likes, collects=collects, comments=comments),
        metrics_known=True,
    )


def _stub_ok(scene: str = "medium", lead: str = "yes"):
    def _invoke(vars_):
        return {
            "status": "ok",
            "scene_level": scene,
            "has_lead": lead,
            "reason": "测试理由",
            "evidence": "测试依据",
        }
    return _invoke


# ── 1. 泛化护栏 ─────────────────────────────────────────────────────────


class TestGeneralization:
    """判据必须泛化：代码与 prompt 不得含任何具体题材词。"""

    # 覆盖多个不同题材的领域词 —— 任一出现即视为特化
    TOPIC_WORDS = [
        "免费", "社交", "消费", "无消费", "零消费", "不花钱",
        "龙珠", "悟空", "贝吉塔", "卡卡罗特",
        "搭子", "读书会", "城市青年", "四无婚礼",
    ]

    def test_prompt_contains_no_topic_words(self):
        text = PROMPT_PATH.read_text(encoding="utf-8")
        hits = [w for w in self.TOPIC_WORDS if w in text]
        assert not hits, f"prompt 含题材词，判据被特化：{hits}"

    def test_module_contains_no_topic_words_in_code(self):
        """实现代码（剔除 docstring 注释后）不得含题材词。"""
        src = (ROOT / "app/services/research/downstream_salvage.py").read_text(
            encoding="utf-8"
        )
        # 去掉文档字符串与注释，只看真实代码
        code = re.sub(r'"""[\s\S]*?"""', "", src)
        code = re.sub(r"#.*", "", code)
        hits = [w for w in self.TOPIC_WORDS if w in code]
        assert not hits, f"实现代码含题材词，判据被特化：{hits}"

    def test_prompt_uses_brief_placeholders(self):
        text = PROMPT_PATH.read_text(encoding="utf-8")
        for ph in ("{subject}", "{task_goal}", "{creation_goal}",
                   "{content_angle}", "{aliases}", "{title}", "{body}"):
            assert ph in text, f"prompt 缺少 brief 占位符 {ph}"

    def test_brief_content_reaches_prompt(self):
        """brief 的 subject/aliases 必须真的进到 prompt 变量里。"""
        captured = {}

        def _capture(vars_):
            captured.update(vars_)
            return {"status": "ok", "scene_level": "medium",
                    "has_lead": "yes", "reason": "", "evidence": ""}

        brief = _brief(subject="极其独特的主题XYZ", aliases=["别名甲", "别名乙"])
        evaluate_salvage_llm(
            brief=brief, note_id="n1", title="标题", raw_content="正文",
            invoke_fn=_capture,
        )
        assert captured["subject"] == "极其独特的主题XYZ"
        assert "别名甲" in captured["aliases"]
        assert "别名乙" in captured["aliases"]


# ── 2. 互动量不进入 LLM 判据 ───────────────────────────────────────────


class TestEngagementNotInPrompt:
    def test_no_engagement_fields_in_llm_vars(self):
        captured = {}

        def _capture(vars_):
            captured.update(vars_)
            return {"status": "ok", "scene_level": "high",
                    "has_lead": "yes", "reason": "", "evidence": ""}

        evaluate_salvage_llm(
            brief=_brief(), note_id="n1", title="标题",
            raw_content="正文", invoke_fn=_capture,
        )
        blob = " ".join(str(v) for v in captured.values())
        for kw in ("likes", "collects", "comments", "点赞", "收藏", "评论数"):
            assert kw not in blob, f"互动量字段泄漏进 LLM 输入：{kw}"


# ── 3. 打捞判定口径 ─────────────────────────────────────────────────────


class TestSalvageCriteria:
    def test_salvaged_requires_scene_and_lead(self):
        assert SalvageEval("n", "ok", "medium", "yes").salvaged is True
        assert SalvageEval("n", "ok", "high", "yes").salvaged is True
        # 场景成立但无线索 → 不打捞
        assert SalvageEval("n", "ok", "medium", "no").salvaged is False
        # 有线索但场景不成立 → 不打捞
        assert SalvageEval("n", "ok", "low", "yes").salvaged is False
        # 技术失败 → 不打捞
        assert SalvageEval("n", "failed", "high", "yes").salvaged is False

    def test_empty_body_is_failed_not_low(self):
        ev = evaluate_salvage_llm(
            brief=_brief(), note_id="n1", title="标题", raw_content="",
            invoke_fn=_stub_ok(),
        )
        assert ev.status == "failed", "空正文应是 failed，不得伪装成 low"
        assert ev.salvaged is False


# ── 4. 主流程 ───────────────────────────────────────────────────────────


class TestSelectDownstream:
    def _run(self, *, low_ids, bundles, eng, invoke=None):
        return select_downstream_candidates(
            brief=_brief(),
            bundles=bundles,
            v7_low_note_ids=low_ids,
            engagement_overall_by_id=eng,
            comments_by_id={b.note_id: b.meta_metrics.comments for b in bundles},
            likes_by_id={b.note_id: b.meta_metrics.likes for b in bundles},
            invoke_fn=invoke or _stub_ok(),
        )

    def test_only_low_ids_are_processed(self):
        """只有 v7 判 low 的候选进入下游。"""
        bundles = [_bundle("n_low"), _bundle("n_high")]
        res = self._run(
            low_ids=["n_low"],
            bundles=bundles,
            eng={"n_low": "high", "n_high": "high"},
        )
        assert res.observation.candidate_count == 1
        assert len(res.observation.per_note) == 1
        assert res.observation.per_note[0]["note_id"] == "n_low"

    def test_engagement_gate_filters_pool(self):
        """互动量 low/unknown 的候选不进入下游。"""
        bundles = [_bundle("n1"), _bundle("n2"), _bundle("n3")]
        res = self._run(
            low_ids=["n1", "n2", "n3"],
            bundles=bundles,
            eng={"n1": "high", "n2": "low", "n3": "unknown"},
        )
        assert res.observation.candidate_count == 1

    def test_salvaged_sorted_by_comments_desc(self):
        bundles = [
            _bundle("n1", comments=10),
            _bundle("n2", comments=99),
            _bundle("n3", comments=50),
        ]
        res = self._run(
            low_ids=["n1", "n2", "n3"],
            bundles=bundles,
            eng={"n1": "high", "n2": "high", "n3": "high"},
        )
        assert [c.note_id for c in res.candidates] == ["n2", "n3", "n1"]

    def test_observation_counts(self):
        bundles = [_bundle("n1"), _bundle("n2")]
        res = self._run(
            low_ids=["n1", "n2"],
            bundles=bundles,
            eng={"n1": "high", "n2": "high"},
            invoke=_stub_ok(scene="medium", lead="yes"),
        )
        obs = res.observation
        assert obs.candidate_count == 2
        assert obs.evaluated_count == 2
        assert obs.salvaged_count == 2
        assert obs.scene_medium_count == 2
        assert obs.lead_yes_count == 2
        assert obs.failed_count == 0

    def test_llm_failure_is_not_counted_as_salvaged(self):
        def _boom(vars_):
            raise RuntimeError("llm down")

        bundles = [_bundle("n1")]
        res = self._run(
            low_ids=["n1"], bundles=bundles,
            eng={"n1": "high"}, invoke=_boom,
        )
        assert res.observation.failed_count == 1
        assert res.observation.salvaged_count == 0
        assert res.candidates == []

    def test_empty_low_ids_returns_empty(self):
        res = self._run(low_ids=[], bundles=[], eng={})
        assert res.observation.candidate_count == 0
        assert res.observation.evaluated_count == 0


# ── 5. 合并规则 ─────────────────────────────────────────────────────────


class _FakeNote:
    def __init__(self, url):
        self.url = url


class TestMergeDownstream:
    def test_main_full_does_not_lose_main(self):
        main = [_FakeNote("u1"), _FakeNote("u2")]
        dc = type("D", (), {"url": "u3", "note_id": "n3", "comments_value": 1,
                            "likes_value": 1})()
        out = merge_downstream(
            main_candidates=main, downstream_candidates=[dc],
            max_n=2, url_to_note={"u3": _FakeNote("u3")},
        )
        assert len(out) == 2
        assert [o.url for o in out] == ["u1", "u2"]

    def test_downstream_fills_empty_slots(self):
        main = [_FakeNote("u1")]
        dc = type("D", (), {"url": "u3", "note_id": "n3", "comments_value": 1,
                            "likes_value": 1})()
        out = merge_downstream(
            main_candidates=main, downstream_candidates=[dc],
            max_n=3, url_to_note={"u3": _FakeNote("u3")},
        )
        assert len(out) == 2
        assert out[1].url == "u3"

    def test_duplicate_url_skipped(self):
        main = [_FakeNote("u1")]
        dc = type("D", (), {"url": "u1", "note_id": "n1", "comments_value": 1,
                            "likes_value": 1})()
        out = merge_downstream(
            main_candidates=main, downstream_candidates=[dc],
            max_n=3, url_to_note={"u1": _FakeNote("u1")},
        )
        assert len(out) == 1


# ── 6. 并入入选集合（不改动 v7 的硬边界）────────────────────────────


class TestMergeIntoSelection:
    """下游候选并入 selected_notes 后，v7 入选的笔记一条都不能少。

    沿用 test_hybrid_material_selector.py 的成熟模式：
    真实落盘 Bundle（隔离目录）+ invoke_fn 注入 LLM 结果。
    """

    @pytest.fixture(autouse=True)
    def _isolate_bundle_dir(self, tmp_path, monkeypatch):
        import app.services.note_bundle_store as store
        import app.services.research.hybrid_material_selector as selector

        notes_dir = tmp_path / "notes"
        notes_dir.mkdir(parents=True, exist_ok=True)

        def _patched_note_path(note_id: str):
            safe = store.re.sub(r"[^\w\-]", "_", note_id)[:120]
            return notes_dir / f"{safe}.json"

        monkeypatch.setattr(store, "NOTES_DIR", notes_dir)
        monkeypatch.setattr(store, "note_path", _patched_note_path)
        monkeypatch.setattr(selector, "load_bundle", store.load_bundle)
        monkeypatch.setattr(selector, "extract_note_id", store.extract_note_id)

    def _write_bundle(self, url, *, content="这是一段具体正文内容"):
        from app.services.note_bundle_store import (
            extract_note_id,
            save_bundle,
        )
        from app.models.schemas import NoteBundle, NoteMetaMetrics

        nid = extract_note_id(url, fallback="")
        save_bundle(
            NoteBundle(
                note_id=nid,
                title=f"标题{nid[-6:]}",
                url=url,
                author="作者",
                meta_metrics=NoteMetaMetrics(likes=100, collects=50, comments=30),
                raw_content=content,
                metrics_known=True,
            )
        )
        return nid

    def _note(self, url):
        from app.models.schemas import NoteItem

        return NoteItem(
            title="标题", content="正文内容", author="作者",
            likes=100, favorites=50, comments=30, tags=[],
            publish_time=None, url=url, content_type="图文", keyword_used="kw",
        )

    def _run(self, monkeypatch, *, v7_selected, downstream, target_count):
        """跑 select_by_v7：v7 选中 v7_selected，downstream 判为 low。"""
        from app.services.research.hybrid_material_selector import select_by_v7

        urls = {}
        for nid in list(v7_selected) + list(downstream):
            u = f"https://www.xiaohongshu.com/explore/{nid}"
            self._write_bundle(u)
            urls[nid] = u

        # v7 的 LLM：downstream 里的判 low，其余判 high
        def _v7_invoke(vars_):
            title = vars_.get("title", "")
            nid = next(
                (n for n, u in urls.items() if n[-6:] in title),
                "",
            )
            if nid in downstream:
                return {"status": "ok", "direction_level": "low",
                        "reason": "", "evidence": ""}
            return {"status": "ok", "direction_level": "high",
                    "reason": "", "evidence": ""}

        # 下游通道：全部 low 候选都打捞成功
        def _fake_downstream(*, brief, bundles, v7_low_note_ids,
                             engagement_overall_by_id, **kw):
            from app.services.research.downstream_salvage import (
                SalvageCandidate, SalvageEval, SalvageObservation, SalvageResult,
            )

            cands = [
                SalvageCandidate(
                    note_id=b.note_id,
                    title=b.title or "",
                    url=b.url or "",
                    engagement_overall="high",
                    comments_value=100,
                    likes_value=50,
                    eval=SalvageEval(b.note_id, "ok", "medium", "yes"),
                )
                for b in bundles
                if b.note_id in downstream
            ]
            return SalvageResult(
                candidates=cands,
                observation=SalvageObservation(
                    candidate_count=len(downstream),
                    evaluated_count=len(downstream),
                    salvaged_count=len(cands),
                ),
            )

        monkeypatch.setattr(
            "app.services.research.downstream_salvage.select_downstream_candidates",
            _fake_downstream,
        )

        notes = [self._note(u) for u in urls.values()]
        return select_by_v7(
            notes, brief=_brief(), target_count=target_count,
            invoke_fn=_v7_invoke, enable_downstream=True,
        )

    def test_v7_selected_never_removed(self, monkeypatch):
        """下游并入后，v7 入选的笔记全部保留。"""
        res = self._run(
            monkeypatch, v7_selected=["v7aaaa", "v7bbbb"], downstream=["dscccc"],
            target_count=10,
        )
        urls = {n.url for n in res.notes}
        assert any("v7aaaa" in u for u in urls), "v7 入选被删了"
        assert any("v7bbbb" in u for u in urls), "v7 入选被删了"
        assert res.observation.selected_count == len(res.notes)

    def test_downstream_fills_when_main_not_full(self, monkeypatch):
        res = self._run(
            monkeypatch, v7_selected=["v7aaaa"], downstream=["dscccc"],
            target_count=10,
        )
        assert len(res.notes) == 2, "主通道未满时下游应补足"
        assert res.downstream_observation["merged_into_selection"] == 1

    def test_downstream_does_not_take_main_slot_when_full(self, monkeypatch):
        """主通道已满 max_n → 下游不占名额。"""
        res = self._run(
            monkeypatch, v7_selected=["v7aaaa", "v7bbbb"], downstream=["dscccc"],
            target_count=2,
        )
        assert len(res.notes) == 2
        assert res.downstream_observation["merged_into_selection"] == 0

    def test_selected_observation_includes_downstream(self, monkeypatch):
        """观测的 selected 明细必须包含下游新增（否则数量对不上）。"""
        res = self._run(
            monkeypatch, v7_selected=["v7aaaa"], downstream=["dscccc"],
            target_count=10,
        )
        sources = [s.get("source") for s in res.observation.selected]
        assert "downstream_salvage" in sources
        assert len(res.observation.selected) == len(res.notes)

    def test_v7_selected_count_distinguishes_from_total(self, monkeypatch):
        """v7 自身入选数与最终素材数必须分开记（否则无法验收下游贡献）。"""
        res = self._run(
            monkeypatch, v7_selected=["v7aaaa"], downstream=["dscccc"],
            target_count=10,
        )
        obs = res.observation
        assert obs.v7_selected_count == 1, "v7 入选数应为 1"
        assert obs.selected_count == 2, "最终素材数应为 2"
        assert obs.v7_selected_count < obs.selected_count
