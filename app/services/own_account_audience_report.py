"""账号级受众报告生成（M4 / M5）。

职责
----
- **M4**：读汇总文件 → LLM 按固定六维框架分析 → 结构化报告
- **M5**：渲染成给人读的文字报告（Markdown）+ 结构化版（JSON）

两条硬性设计
------------
1. **"涉及作品数"由程序计算**，不采信 LLM 自述。
   LLM 给出评论编号列表，程序按编号前缀（``W3-5`` → ``W3``）聚合出作品数。
2. **典型原话逐字校验**。
   LLM 写的 ``representative_quotes`` 必须能在汇总材料里找到原文，
   对不上的直接丢弃 —— 避免模型编造"读者原话"。

措辞边界由 prompt 约束，并由 ``_check_wording`` 做程序兜底。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.models.own_account_audience import (
    AudienceFinding,
    AudienceReport,
    PerNoteObservation,
)
from app.services.own_account_audience_digest import AudienceDigest

PROMPT_PATH = Path("app/prompts/own_account_audience_report_prompt.txt")
REPORT_DIR = Path("data/raw/own_account/audience_report")

#: 禁止出现的措辞（受众 ≠ 全体粉丝）
FORBIDDEN_PHRASES = (
    "你的粉丝",
    "粉丝普遍",
    "粉丝都是",
    "粉丝最想",
    "大家都",
    "绝大多数",
    "大部分人",
)

#: 六个维度的中文标题（渲染用）
DIMENSION_TITLES = (
    ("audience_profile", "四、受众特征"),
    ("interest_tendencies", "五、兴趣倾向"),
    ("resonance_points", "六、共鸣点"),
    ("dislike_points", "七、厌恶与反感点"),
    ("latent_demands", "八、潜在内容需求"),
)


# ---------------------------------------------------------------- 工具


def _load_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def _build_llm(*, temperature: float = 0.2):
    from app.services.comment.comment_analyzer import build_comment_llm

    return build_comment_llm(temperature=temperature)


def _ref_to_work(ref: str) -> str:
    """``W3-5`` → ``W3``。"""
    m = re.match(r"^\s*(W\d+)", str(ref or ""))
    return m.group(1) if m else ""


def _all_comment_texts(digest: AudienceDigest) -> List[str]:
    """汇总里所有读者评论的原文（用于校验 LLM 引用）。"""
    return [c.text for w in digest.works for c in w.comments]


def _quote_is_real(quote: str, texts: Sequence[str]) -> bool:
    """校验引文是否真实存在。

    规则：
    - 必须能在某条评论里**逐字连续**找到
    - 允许引文是原文的一个完整句子片段（不含标点拼接）
    - 归一化空白后再比对（LLM 可能调整换行）
    """
    q = re.sub(r"\s+", "", str(quote or ""))
    if not q:
        return False
    for t in texts:
        if q in re.sub(r"\s+", "", t):
            return True
    return False


def _compute_coverage(finding: Any, work_refs: Dict[str, str]) -> Any:
    """程序计算"涉及作品数"，并覆盖 LLM 自述。

    同时兼容 ``AudienceFinding``（text/evidence_refs）与
    ``CreationInsight``（suggestion/evidence_refs）—— 两者字段名不同，
    通过 ``getattr`` 取值，避免为两种结构写两套逻辑。
    """
    refs = list(getattr(finding, "evidence_refs", []) or [])
    works = sorted({_ref_to_work(r) for r in refs if _ref_to_work(r)})
    finding.work_coverage = len(works)

    if not works:
        note = "未提供评论依据"
    elif len(works) == 1:
        only = works[0]
        title = work_refs.get(only, "")
        note = f"仅见于 {only}（单篇结论）" + (f"《{title}》" if title else "")
    else:
        note = f"涉及 {len(works)} 篇作品：{'、'.join(works)}"
    finding.coverage_note = note
    return finding


def _drop_bad_quotes(finding: AudienceFinding, texts: Sequence[str]) -> AudienceFinding:
    """丢弃校验不通过的引文。"""
    kept = [q for q in (finding.representative_quotes or []) if _quote_is_real(q, texts)]
    finding.representative_quotes = kept
    return finding


def _check_wording(text: str) -> str:
    """措辞兜底：命中禁止词时加限定前缀（不改写原意）。"""
    t = str(text or "")
    for phrase in FORBIDDEN_PHRASES:
        if phrase in t:
            return "从现有评论看，" + t
    return t


def _apply_wording(report: AudienceReport) -> AudienceReport:
    """措辞兜底：总结部分必须受限（读者第一眼就会看到它）。"""
    report.overall_summary = _check_wording(report.overall_summary)
    report.content_feedback = _check_wording(report.content_feedback)
    for attr, _ in DIMENSION_TITLES:
        for f in getattr(report, attr, []) or []:
            f.text = _check_wording(f.text)
    for ins in report.creation_insights or []:
        ins.suggestion = _check_wording(ins.suggestion)
        ins.rationale = _check_wording(ins.rationale)
    for o in report.per_note_observations or []:
        o.observation = _check_wording(o.observation)
    report.limitations = [_check_wording(x) for x in (report.limitations or [])]
    return report


# ---------------------------------------------------------------- 摘要块构建


def build_digest_block(digest: AudienceDigest, *, max_comments_per_work: int = 60) -> str:
    """把汇总文件转成喂给 LLM 的材料块。

    只送**读者评论原文** + **单篇观察**；
    作者引导语单列并明确标注「不是读者反馈」。
    """
    parts: List[str] = []

    for w in digest.works:
        parts.append(f"### {w.ref_prefix} {w.title}")
        parts.append(f"（作品编号 {w.ref_prefix}，读者评论 {len(w.comments)} 条）")

        if w.snapshot_status == "present" and w.snapshot:
            snap = w.snapshot
            for key, label in (
                ("discussion_topic", "本篇讨论主题"),
                ("consensus", "本篇基本共识"),
                ("controversy", "本篇主要分歧"),
                ("audience_dislikes", "本篇受众雷点"),
                ("sentiment_trend", "本篇氛围"),
            ):
                val = snap.get(key)
                if val and "无有效信息" not in str(val):
                    parts.append(f"- {label}：{val}")
            gq = snap.get("golden_quotes") or []
            if gq:
                parts.append("- 本篇典型原话：" + " / ".join(str(x) for x in gq))
        elif w.snapshot_status == "failed":
            parts.append("- （本篇未获得单篇观察）")

        if w.comments:
            parts.append("评论原文（编号即引用依据）：")
            for c in w.comments[:max_comments_per_work]:
                likes = f"（{c.likes}赞）" if c.likes is not None else ""
                parts.append(f"[{c.ref}]{likes} {c.text}")
            if len(w.comments) > max_comments_per_work:
                parts.append(
                    f"（本篇另有 {len(w.comments) - max_comments_per_work} 条评论未展示）"
                )
        else:
            parts.append("（本篇无读者评论）")
        parts.append("")

    if digest.author_prompts:
        parts.append("### 【账号本人的置顶引导语 —— 不是读者反馈，分析时必须忽略】")
        for p in digest.author_prompts:
            parts.append(f"[{p.get('ref', '')}] {p.get('text', '')}")
        parts.append("")

    return "\n".join(parts)


# ---------------------------------------------------------------- M4 分析


class AudienceAnalysisError(RuntimeError):
    """账号级分析失败（LLM 不可用、余额不足、输出不合规等）。

    单独成类，便于 API 层区分「分析失败」与「程序 bug」。
    """


def _describe_llm_error(exc: Exception) -> str:
    """把 LLM 异常翻译成对使用者有意义的一句话。

    不回显原始异常文本（可能含 API key、请求体等敏感信息）。
    """
    name = type(exc).__name__
    msg = str(exc)

    low = msg.lower()
    if "insufficient_balance" in low or "402" in msg:
        return "LLM 服务余额不足（402），请先充值或更换模型服务。"
    if "rate_limit" in low or "429" in msg:
        return "LLM 服务触发限流（429），请稍后重试。"
    if "api_key" in low or "unauthorized" in low or "401" in msg:
        return "LLM 服务鉴权失败（401），请检查 API Key 配置。"
    if "timeout" in low or "timed out" in low:
        return "LLM 请求超时，请稍后重试或调大超时时间。"
    if "connection" in low or "network" in low or "unreachable" in low:
        return "无法连接 LLM 服务，请检查网络或 base_url 配置。"
    if "output" in low and "parse" in low:
        return "LLM 输出不符合预期结构，请重试。"
    return f"LLM 调用失败（{name}）。"


def analyze_audience(
    digest: AudienceDigest,
    *,
    temperature: float = 0.2,
    max_comments_per_work: int = 60,
) -> AudienceReport:
    """读汇总 → LLM 分析 → 结构化报告（程序补齐覆盖数、校验引文）。

    失败抛 ``AudienceAnalysisError``，**不把原始异常抛给调用方**
    （原始异常可能含 API key 相关信息，且对使用者无意义）。
    """
    from langchain_core.output_parsers import PydanticOutputParser
    from langchain_core.prompts import ChatPromptTemplate

    from app.models.own_account_audience import _LLMOut

    work_refs = {w.ref_prefix: w.title for w in digest.works}
    texts = _all_comment_texts(digest)

    parser = PydanticOutputParser(pydantic_object=_LLMOut)
    prompt = ChatPromptTemplate.from_template(_load_prompt())
    try:
        llm = _build_llm(temperature=temperature)
        chain = prompt | llm | parser
    except Exception as e:  # noqa: BLE001 —— LLM 客户端/链构造失败
        raise AudienceAnalysisError(f"LLM 客户端初始化失败：{type(e).__name__}") from e

    digest_block = build_digest_block(digest, max_comments_per_work=max_comments_per_work)

    try:
        llm_out: _LLMOut = chain.invoke(
            {
                "account_label": digest.account_label,
                "account_role": digest.account_role,
                "homepage_url": digest.homepage_url,
                "works_total": len(digest.works),
                "works_with_comments": digest.works_with_comments,
                "works_without_comments": digest.works_without_comments,
                "comments_total": digest.reader_comment_count,
                "source_note": digest.source_note,
                "known_limits": "\n".join(f"- {x}" for x in digest.known_limits),
                "digest_block": digest_block,
                "format_instructions": parser.get_format_instructions(),
            }
        )
    except Exception as e:  # noqa: BLE001 —— 余额不足/网络/输出不合规等
        raise AudienceAnalysisError(_describe_llm_error(e)) from e

    report = AudienceReport(
        overall_summary=llm_out.overall_summary or "",
        content_feedback=llm_out.content_feedback or "",
        creation_insights=list(llm_out.creation_insights or []),
        audience_profile=list(llm_out.audience_profile or []),
        interest_tendencies=list(llm_out.interest_tendencies or []),
        resonance_points=list(llm_out.resonance_points or []),
        dislike_points=list(llm_out.dislike_points or []),
        latent_demands=list(llm_out.latent_demands or []),
        limitations=list(llm_out.limitations or []),
        per_note_observations=list(llm_out.per_note_observations or []),
    )

    # 程序补齐：覆盖数 + 引文校验 + 措辞兜底
    for attr, _ in DIMENSION_TITLES:
        for f in getattr(report, attr, []) or []:
            _drop_bad_quotes(f, texts)
            _compute_coverage(f, work_refs)
    for ins in report.creation_insights or []:
        _compute_coverage(ins, work_refs)
    _apply_wording(report)

    # 元信息
    report.dataset_id = digest.dataset_id
    report.account_label = digest.account_label
    report.account_role = digest.account_role
    report.homepage_url = digest.homepage_url
    report.source_note = digest.source_note
    report.generated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report.known_limits = list(digest.known_limits)
    report.analysis_scope = {
        "works_total": len(digest.works),
        "works_with_comments": digest.works_with_comments,
        "works_without_comments": digest.works_without_comments,
        "reader_comments": digest.reader_comment_count,
        "author_comments_excluded": digest.author_comment_count,
        "works_with_single_observation": digest.works_with_snapshot,
        "text_limit": digest.text_limit,
    }
    return report


# ---------------------------------------------------------------- M5 呈现


def _split_paragraphs(text: str) -> List[str]:
    """把总结文本切成段落（空行分隔），去掉空段。"""
    raw = str(text or "").strip()
    if not raw:
        return []
    paras = []
    for chunk in re.split(r"\n\s*\n", raw):
        c = chunk.strip()
        if c:
            paras.append(c)
    return paras or [raw]


def _render_findings(findings: Sequence[AudienceFinding]) -> List[str]:
    lines: List[str] = []
    for i, f in enumerate(findings, start=1):
        lines.append(f"{i}. {f.text}")
        if f.coverage_note:
            lines.append(f"   - 覆盖：{f.coverage_note}")
        if f.evidence_refs:
            lines.append(f"   - 依据评论：{', '.join(f.evidence_refs[:12])}")
        for q in f.representative_quotes:
            lines.append(f"   - 原话：{q}")
    return lines


def render_markdown(report: AudienceReport) -> str:
    """渲染成给创作者看的文字报告。"""
    lines: List[str] = []
    a = lines.append

    a("# 账号受众反馈分析报告")
    a("")

    # 归属声明（他人公开账号时必填）
    if report.identity_notice:
        a(f"> {report.identity_notice}")
        a("")

    # ── A. 受众整体画像 ──────────────────────────────────
    if report.overall_summary:
        a("## 一、受众整体画像")
        a("")
        for para in _split_paragraphs(report.overall_summary):
            a(para)
            a("")

    # ── B. 账号现有内容的反馈特征 ────────────────────────
    if report.content_feedback:
        a("## 二、账号现有内容的反馈特征")
        a("")
        for para in _split_paragraphs(report.content_feedback):
            a(para)
            a("")

    # ── C. 对后续内容创作的启示 ──────────────────────────
    a("## 三、对后续内容创作的启示")
    a("")
    if report.creation_insights:
        for i, ins in enumerate(report.creation_insights, start=1):
            label = {
                "strong": "证据充分",
                "moderate": "方向明确",
                "weak": "初步信号，建议后续验证",
            }.get(ins.signal_strength, ins.signal_strength)
            a(f"{i}. **{ins.suggestion}**")
            a(f"   - 信号强度：{label}")
            if ins.coverage_note:
                a(f"   - 覆盖：{ins.coverage_note}")
            if ins.evidence_refs:
                a(f"   - 依据评论：{', '.join(ins.evidence_refs[:12])}")
            if ins.rationale:
                a(f"   - 依据：{ins.rationale}")
            a("")
    else:
        a("- （本次样本中未发现有依据支撑的创作方向）")
        a("")

    scope = report.analysis_scope or {}
    a("## 分析范围")
    a("")
    a(f"- 账号：{report.account_label}")
    a(f"- 账号性质：`{report.account_role}`")
    a(f"- 主页：{report.homepage_url}")
    a(f"- 作品数：{scope.get('works_total', '—')}（有评论 {scope.get('works_with_comments', '—')} 篇，无评论 {scope.get('works_without_comments', '—')} 篇）")
    a(f"- 纳入分析的读者评论：{scope.get('reader_comments', '—')} 条")
    if scope.get("author_comments_excluded"):
        a(f"- 已排除的账号本人评论：{scope.get('author_comments_excluded')} 条（不计入读者反馈）")
    a(f"- 生成时间：{report.generated_at}")
    if report.source_note:
        a(f"- 数据说明：{report.source_note}")
    a("")

    for attr, title in DIMENSION_TITLES:
        findings = getattr(report, attr, []) or []
        a(f"## {title}")
        a("")
        if findings:
            lines.extend(_render_findings(findings))
        else:
            a("- （本次样本中未获得可验证的证据）")
        a("")

    a("## 九、分析局限性")
    a("")
    if report.limitations:
        for lim in report.limitations:
            a(f"- {lim}")
    else:
        a("- （模型未给出局限性说明）")
    a("")

    if report.known_limits:
        a("### 采集层已知限制")
        a("")
        for lim in report.known_limits:
            a(f"- {lim}")
        a("")

    if report.per_note_observations:
        a("## 逐篇观察")
        a("")
        for o in report.per_note_observations:
            head = f"**{o.work_ref}** {o.title}".rstrip()
            a(f"### {head}")
            a("")
            a(f"- {o.observation}")
            if o.distinctiveness:
                a(f"- 独特之处：{o.distinctiveness}")
            a("")

    if report.cleanup:
        c = report.cleanup
        a("## 附：本次数据处理记录")
        a("")
        if c.get("attempted"):
            if c.get("succeeded"):
                a(
                    f"- 采集临时目录 `{c.get('tmp_dir')}` 已清理"
                    f"（删除 {c.get('removed_files', 0)} 个文件、{c.get('removed_kb', 0)} KB）"
                )
            else:
                a(f"- 采集临时目录清理失败：{c.get('error') or '未知原因'}")
        a("")

    return "\n".join(lines)


def report_paths(dataset_id: str) -> Tuple[Path, Path]:
    return (
        REPORT_DIR / f"{dataset_id}.md",
        REPORT_DIR / f"{dataset_id}.json",
    )


def save_report(report: AudienceReport) -> Tuple[Path, Path]:
    md_path, json_path = report_paths(report.dataset_id)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(render_markdown(report), encoding="utf-8")
    json_path.write_text(
        json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return md_path, json_path


def load_report(dataset_id: str) -> Optional[AudienceReport]:
    _, json_path = report_paths(dataset_id)
    if not json_path.exists():
        return None
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    try:
        return AudienceReport.model_validate(data)
    except Exception:
        return None


__all__ = [
    "analyze_audience",
    "build_digest_block",
    "render_markdown",
    "save_report",
    "load_report",
    "report_paths",
    "REPORT_DIR",
    "FORBIDDEN_PHRASES",
]
