"""账号级受众报告（M4 / M5）单元测试。

覆盖要点
--------
1. **"涉及作品数"由程序计算**，不采信 LLM 自述
2. **引文逐字校验**：对不上的直接丢弃
3. **措辞兜底**：命中禁止词时加限定前缀
4. **作者引导语不进 LLM 材料**，且被明确标注
5. 报告渲染包含全部六个维度
6. 落盘 / 回读往返一致
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.models.own_account_audience import (
    AudienceFinding,
    AudienceReport,
    CreationInsight,
)
from app.services.own_account_audience_digest import AudienceDigest, DigestComment, DigestWork
import app.services.own_account_audience_report as rep


# ---------------------------------------------------------------- fixtures


def _digest() -> AudienceDigest:
    d = AudienceDigest(
        dataset_id="ds_test",
        account_role="external_public",
        account_label="谈亦默",
        homepage_url="https://x.com/p/1",
        generated_at="2026-11-23 10:00:00",
        source_note="测试数据说明",
        known_limits=["限制 A"],
    )
    d.author_prompts = [
        {"ref": "W1-A1", "work_ref": "W1", "note_id": "n1", "text": "作者引导语", "likes": 0}
    ]
    d.works = [
        DigestWork(
            index=1,
            note_id="n1",
            title="作品一",
            snapshot_status="present",
            snapshot={
                "discussion_topic": "话题一",
                "consensus": "共识一",
                "controversy": "无有效信息",
                "audience_dislikes": "无有效信息",
                "core_viewpoints": ["干货一"],
                "sentiment_trend": "积极",
                "golden_quotes": ["原话甲"],
            },
            comments=[
                DigestComment(ref="W1-1", text="读者评论甲", likes=5),
                DigestComment(ref="W1-2", text="读者评论乙", likes=1),
            ],
        ),
        DigestWork(
            index=2,
            note_id="n2",
            title="作品二",
            snapshot_status="absent",
            comments=[
                DigestComment(ref="W2-1", text="读者评论丙", likes=2),
            ],
        ),
    ]
    return d


# ---------------------------------------------------------------- 覆盖数


def test_work_coverage_computed_not_trusted():
    """LLM 自述的 work_coverage 必须被程序覆盖。"""
    f = AudienceFinding(text="结论", evidence_refs=["W1-1", "W2-1"], work_coverage=99)
    rep._compute_coverage(f, {"W1": "作品一", "W2": "作品二"})
    assert f.work_coverage == 2
    assert "涉及 2 篇作品" in f.coverage_note
    assert "W1" in f.coverage_note and "W2" in f.coverage_note


def test_single_work_coverage_marked_as_single():
    """只出现在单篇 → 明确标注「单篇结论」。"""
    f = AudienceFinding(text="结论", evidence_refs=["W1-1"])
    rep._compute_coverage(f, {"W1": "作品一"})
    assert f.work_coverage == 1
    assert "单篇结论" in f.coverage_note
    assert "作品一" in f.coverage_note


def test_no_evidence_refs_marked():
    f = AudienceFinding(text="结论", evidence_refs=[])
    rep._compute_coverage(f, {})
    assert f.work_coverage == 0
    assert "未提供评论依据" in f.coverage_note


def test_duplicate_refs_same_work_counted_once():
    f = AudienceFinding(text="结论", evidence_refs=["W1-1", "W1-5", "W1-9"])
    rep._compute_coverage(f, {"W1": "作品一"})
    assert f.work_coverage == 1


# ---------------------------------------------------------------- 引文校验


def test_real_quote_kept():
    texts = ["读者评论甲", "读者评论乙"]
    f = AudienceFinding(text="x", representative_quotes=["读者评论甲"])
    rep._drop_bad_quotes(f, texts)
    assert f.representative_quotes == ["读者评论甲"]


def test_fake_quote_dropped():
    """模型编造的原话必须被丢弃。"""
    texts = ["读者评论甲", "读者评论乙"]
    f = AudienceFinding(text="x", representative_quotes=["读者说了一句根本不存在的话"])
    rep._drop_bad_quotes(f, texts)
    assert f.representative_quotes == []


def test_quote_substring_accepted():
    """原文的连续片段应被接受（LLM 常摘取完整句子）。"""
    texts = ["这句话的前半部分和后半部分都在"]
    f = AudienceFinding(text="x", representative_quotes=["这句话的前半部分"])
    rep._drop_bad_quotes(f, texts)
    assert len(f.representative_quotes) == 1


def test_quote_whitespace_normalized():
    texts = ["读者 评论甲"]
    f = AudienceFinding(text="x", representative_quotes=["读者评论甲"])
    rep._drop_bad_quotes(f, texts)
    assert len(f.representative_quotes) == 1


def test_empty_quote_dropped():
    f = AudienceFinding(text="x", representative_quotes=["", "   "])
    rep._drop_bad_quotes(f, [])
    assert f.representative_quotes == []


# ---------------------------------------------------------------- 措辞兜底


def test_forbidden_phrase_gets_prefix():
    out = rep._check_wording("你的粉丝最喜欢看译本对比")
    assert out.startswith("从现有评论看，")
    assert "你的粉丝最喜欢看译本对比" in out


def test_normal_wording_untouched():
    text = "从现有评论看，部分评论者反复追问译本选择"
    assert rep._check_wording(text) == text


def test_wording_applied_to_all_dimensions():
    r = AudienceReport(
        audience_profile=[AudienceFinding(text="你的粉丝很活跃")],
        interest_tendencies=[AudienceFinding(text="大家都想要分级书单")],
        resonance_points=[AudienceFinding(text="读者认同具体案例")],
        dislike_points=[AudienceFinding(text="部分评论者反感翻译差")],
        latent_demands=[AudienceFinding(text="反复追问购买渠道")],
        limitations=["你的粉丝样本有限"],
    )
    rep._apply_wording(r)
    assert r.audience_profile[0].text.startswith("从现有评论看，")
    assert r.interest_tendencies[0].text.startswith("从现有评论看，")
    assert r.limitations[0].startswith("从现有评论看，")
    # 正常表述不被改
    assert r.resonance_points[0].text == "读者认同具体案例"


# ---------------------------------------------------------------- 材料块


def test_digest_block_contains_comments_and_snapshot():
    block = rep.build_digest_block(_digest())
    assert "### W1 作品一" in block
    assert "[W1-1]" in block
    assert "读者评论甲" in block
    assert "话题一" in block


def test_digest_block_separates_author_prompts():
    """作者引导语必须单列并标注「不是读者反馈」。"""
    block = rep.build_digest_block(_digest())
    assert "账号本人的置顶引导语" in block
    assert "不是读者反馈" in block
    assert "作者引导语" in block
    # 作者引导语不应出现在读者评论区块
    reader_part = block.split("### 【账号本人的置顶引导语")[0]
    assert "作者引导语" not in reader_part


def test_digest_block_marks_failed_snapshot():
    d = _digest()
    d.works[0].snapshot_status = "failed"
    d.works[0].snapshot = None
    block = rep.build_digest_block(d)
    assert "本篇未获得单篇观察" in block


# ---------------------------------------------------------------- 渲染


def test_render_markdown_contains_all_dimensions():
    r = AudienceReport(
        audience_profile=[AudienceFinding(text="关注点", evidence_refs=["W1-1"])],
        interest_tendencies=[AudienceFinding(text="兴趣", evidence_refs=["W1-1"])],
        resonance_points=[AudienceFinding(text="共鸣", evidence_refs=["W2-1"])],
        dislike_points=[AudienceFinding(text="反感", evidence_refs=["W1-2"])],
        latent_demands=[AudienceFinding(text="需求", evidence_refs=["W1-1"])],
        limitations=["样本有限"],
        dataset_id="ds_test",
        account_label="谈亦默",
        account_role="external_public",
        analysis_scope={"works_total": 2, "reader_comments": 3},
    )
    md = rep.render_markdown(r)

    assert "# 账号受众反馈分析报告" in md
    assert "## 四、受众特征" in md
    assert "## 五、兴趣倾向" in md
    assert "## 六、共鸣点" in md
    assert "## 七、厌恶与反感点" in md
    assert "## 八、潜在内容需求" in md
    assert "## 九、分析局限性" in md
    assert "依据评论：W1-1" in md
    assert "样本有限" in md


def test_render_markdown_empty_dimension_says_so():
    r = AudienceReport(dataset_id="ds_x", account_label="空")
    md = rep.render_markdown(r)
    assert "（本次样本中未获得可验证的证据）" in md


def test_render_markdown_includes_identity_notice():
    r = AudienceReport(
        dataset_id="ds_x",
        account_label="谈亦默",
        identity_notice="本报告基于【谈亦默】公开账号的评论区。",
    )
    md = rep.render_markdown(r)
    assert "本报告基于【谈亦默】公开账号的评论区。" in md
    assert md.index("本报告基于") < md.index("## 分析范围")


def test_render_markdown_includes_cleanup_record():
    r = AudienceReport(
        dataset_id="ds_x",
        account_label="x",
        cleanup={"attempted": True, "succeeded": True, "removed_files": 10, "removed_kb": 62.2,
                 "tmp_dir": "audience_tmp/20260101_120000"},
    )
    md = rep.render_markdown(r)
    assert "已清理" in md
    assert "62.2 KB" in md


def test_render_markdown_includes_known_limits():
    r = AudienceReport(dataset_id="ds_x", account_label="x", known_limits=["限制 A"])
    md = rep.render_markdown(r)
    assert "采集层已知限制" in md
    assert "限制 A" in md


# ---------------------------------------------------------------- 落盘


def test_render_markdown_shows_summary_first():
    """三块总结性内容必须排在分析范围之前。"""
    r = AudienceReport(
        overall_summary="这批读者是认真做笔记的人。",
        content_feedback="带观点的内容更能激发讨论。",
        creation_insights=[
            CreationInsight(
                suggestion="增加分场景的内容",
                evidence_refs=["W1-1", "W2-1"],
                signal_strength="strong",
                rationale="两篇都出现同类追问",
            )
        ],
        dataset_id="ds_x",
        account_label="谈亦默",
    )
    md = rep.render_markdown(r)
    assert "## 一、受众整体画像" in md
    assert "## 二、账号现有内容的反馈特征" in md
    assert "## 三、对后续内容创作的启示" in md
    assert md.index("## 一、受众整体画像") < md.index("## 分析范围")
    assert md.index("## 三、对后续内容创作的启示") < md.index("## 分析范围")


def test_creation_insights_rendered_with_signal_strength():
    r = AudienceReport(
        creation_insights=[
            CreationInsight(
                suggestion="方向一",
                evidence_refs=["W1-1"],
                signal_strength="weak",
                rationale="仅单篇",
            ),
            CreationInsight(suggestion="方向二", signal_strength="strong"),
        ],
        dataset_id="ds_x",
    )
    md = rep.render_markdown(r)
    assert "初步信号，建议后续验证" in md
    assert "证据充分" in md
    assert "方向一" in md and "方向二" in md


def test_creation_insights_empty_says_so():
    r = AudienceReport(dataset_id="ds_x")
    md = rep.render_markdown(r)
    assert "未发现有依据支撑的创作方向" in md


def test_creation_insight_coverage_computed():
    ins = CreationInsight(
        suggestion="x", evidence_refs=["W1-1", "W3-2", "W3-5"], work_coverage=99
    )
    rep._compute_coverage(ins, {"W1": "作品一", "W3": "作品三"})
    assert ins.work_coverage == 2
    assert "涉及 2 篇作品" in ins.coverage_note


def test_dimension_numbering_shifted():
    """六个维度标题要在一二三四五之后（一~三被总结占用）。"""
    assert rep.DIMENSION_TITLES[0][1] == "四、受众特征"
    assert rep.DIMENSION_TITLES[-1][1] == "八、潜在内容需求"


def test_summary_paragraphs_split():
    r = AudienceReport(
        overall_summary="第一段。\n\n第二段。\n\n第三段。",
        dataset_id="ds_x",
    )
    md = rep.render_markdown(r)
    assert "第一段。" in md
    assert "第二段。" in md
    assert "第三段。" in md


def test_summary_omitted_when_empty():
    r = AudienceReport(dataset_id="ds_x", account_label="x")
    md = rep.render_markdown(r)
    assert "## 一、受众整体画像" not in md
    assert "## 二、账号现有内容的反馈特征" not in md


def test_wording_applied_to_summary():
    """总结是最容易被看到的地方，也必须做措辞兜底。"""
    r = AudienceReport(
        overall_summary="你的粉丝都是爱读书的人。",
        content_feedback="大家都关心译本。",
        creation_insights=[CreationInsight(suggestion="你的粉丝想看更多")],
    )
    rep._apply_wording(r)
    assert r.overall_summary.startswith("从现有评论看，")
    assert r.content_feedback.startswith("从现有评论看，")
    assert r.creation_insights[0].suggestion.startswith("从现有评论看，")


def test_save_and_load_report_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(rep, "REPORT_DIR", tmp_path / "audience_report")
    r = AudienceReport(
        audience_profile=[AudienceFinding(text="关注点", evidence_refs=["W1-1"], work_coverage=1)],
        dataset_id="ds_rt",
        account_label="谈亦默",
        account_role="external_public",
    )
    md_path, json_path = rep.save_report(r)
    assert md_path.exists() and json_path.exists()

    loaded = rep.load_report("ds_rt")
    assert loaded is not None
    assert loaded.dataset_id == "ds_rt"
    assert loaded.audience_profile[0].text == "关注点"
    assert loaded.audience_profile[0].work_coverage == 1


def test_fetch_note_author_returns_name(monkeypatch):
    """只取作者名：成功返回昵称。"""
    from app.services.own_account_opencli import OwnAccountOpenCLI

    async def _fake_json(self, args, *, timeout_sec=60):
        assert args[0] == "xiaohongshu" and args[1] == "note"
        return {"author": "逝水", "content": "正文"}

    monkeypatch.setattr(OwnAccountOpenCLI, "_json", _fake_json)
    cli = OwnAccountOpenCLI.__new__(OwnAccountOpenCLI)
    assert asyncio.run(cli.fetch_note_author("https://x.com/n/1")) == "逝水"


def test_fetch_note_author_handles_field_value_shape(monkeypatch):
    """opencli 的 field/value 形态也要能解析。"""
    from app.services.own_account_opencli import OwnAccountOpenCLI

    async def _fake_json(self, args, *, timeout_sec=60):
        return [{"field": "author", "value": "谈亦默"}]

    monkeypatch.setattr(OwnAccountOpenCLI, "_json", _fake_json)
    cli = OwnAccountOpenCLI.__new__(OwnAccountOpenCLI)
    assert asyncio.run(cli.fetch_note_author("https://x.com/n/1")) == "谈亦默"


def test_fetch_note_author_failure_returns_empty(monkeypatch):
    """取不到昵称返回空串，不抛异常（不能拖垮采集链路）。"""
    from app.services.own_account_opencli import OwnAccountOpenCLI

    async def _fake_json(self, args, *, timeout_sec=60):
        raise RuntimeError("network down")

    monkeypatch.setattr(OwnAccountOpenCLI, "_json", _fake_json)
    cli = OwnAccountOpenCLI.__new__(OwnAccountOpenCLI)
    assert asyncio.run(cli.fetch_note_author("https://x.com/n/1")) == ""


def test_fetch_note_author_missing_field_returns_empty(monkeypatch):
    from app.services.own_account_opencli import OwnAccountOpenCLI

    async def _fake_json(self, args, *, timeout_sec=60):
        return {"content": "正文"}

    monkeypatch.setattr(OwnAccountOpenCLI, "_json", _fake_json)
    cli = OwnAccountOpenCLI.__new__(OwnAccountOpenCLI)
    assert asyncio.run(cli.fetch_note_author("https://x.com/n/1")) == ""


def test_load_report_missing_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(rep, "REPORT_DIR", tmp_path / "none")
    assert rep.load_report("ds_missing") is None


# ---------------------------------------------------------------- 错误处理


def test_llm_error_described_in_chinese():
    """LLM 异常要翻译成人能看懂的话，不回显原始异常。"""
    class _E(Exception):
        pass

    assert "余额不足" in rep._describe_llm_error(
        _E("Error code: 402 - {'error': {'message': 'Insufficient Balance'}}")
    )
    assert "限流" in rep._describe_llm_error(_E("429 rate_limit exceeded"))
    assert "鉴权失败" in rep._describe_llm_error(_E("401 unauthorized api_key"))
    assert "超时" in rep._describe_llm_error(_E("Request timed out"))
    assert "无法连接" in rep._describe_llm_error(_E("Connection error"))
    # 未知错误也要有兜底
    assert "LLM 调用失败" in rep._describe_llm_error(_E("weird"))


def test_llm_error_does_not_leak_sensitive_text():
    """错误描述里不能出现 API key 之类的东西。"""
    out = rep._describe_llm_error(Exception("sk-abcdef123456789 was rejected"))
    assert "sk-abcdef" not in out


def test_analyze_audience_raises_typed_error(monkeypatch):
    """LLM 失败 → AudienceAnalysisError，不是原始异常。"""

    class _BoomLLM:
        def __or__(self, other):
            return self

        def __ror__(self, other):
            return self

        def invoke(self, _kwargs):
            raise RuntimeError("boom")

    monkeypatch.setattr(rep, "_build_llm", lambda **kw: _BoomLLM())

    with pytest.raises(rep.AudienceAnalysisError):
        rep.analyze_audience(_digest())


def test_analyze_audience_llm_init_failure(monkeypatch):
    """LLM 客户端构造失败 → AudienceAnalysisError。"""

    def _boom(**kw):
        raise ValueError("no api key")

    monkeypatch.setattr(rep, "_build_llm", _boom)

    with pytest.raises(rep.AudienceAnalysisError) as ei:
        rep.analyze_audience(_digest())
    assert "初始化失败" in str(ei.value)
