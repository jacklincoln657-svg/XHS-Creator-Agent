"""A 层的两阶段全语料分析：A1 按篇画像 → A2 跨篇综合。

## 定位

新 A 是 ABC 架构里「整体讨论分析」的那一层，与 B 层（用户洞察提取）并列，
共用同一份语料入口 `load_insight_corpus(run_id)`。

| 阶段 | 输入 | 产出 | 是否交付 |
|---|---|---|---|
| **A1 按篇画像** | 研究简报 + 单篇「标题 + 正文 + 全部有效评论（带位置索引）」 | 该篇的局部议题、氛围、反常点 | 否（中间产物） |
| **A2 跨篇综合** | 研究简报 + 各篇画像（**不含** `comment_indices`） | 全语料分析（总体、议题、争议轴、讨论形态、特殊现象） | ✅ 是 |

## 程序负责的事（不由模型决定）

- `local_topic_id` 的生成（`{note_id}-t{序号}`，按**过滤后**的顺序）。
- A1 证据坐标的合法性：`comment_indices` 必须落在该篇真实评论下标内，
  `evidence_refs` 必须是 `comment_indices` 的子集。
- A2 可引用的坐标集合 = **A1 已给出的 `evidence_refs` 并集**（按篇）。超出即失败。
- A2 的 `merged_from` 归宿校验与篇数/评论数统计（**计数绝不采信模型**）。
- A2 的异常描述 ↔ 原始 `evidence_refs` 绑定（模型曾擅自替换坐标）。
- 输出是否完整：`finish_reason` 非正常结束 ⇒ 视为失败，不解析成成功。

## 不做的事

- 不改 Prompt 判据、不做重复采样投票、不强制统一议题数量。
- 不写 `session.exploration_report`（那是旧 A 的容器）。
"""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from app.services.research.insight_b_stages import (
    OK_FINISH,
    JsonParseError,
    StageError,
    brief_fields,
    json_complete,
    parse_json,
)
from app.services.research.insight_corpus import CorpusNote, InsightCorpus

LLMFactory = Callable[[float], Any]
#: 检查点回调。与 B 层同义：每个工作单元 start / ok / error 各一次；默认 no-op。
Checkpoint = Callable[[Dict[str, Any]], None]

logger = logging.getLogger(__name__)

PROMPT_A1 = "insight_corpus_profile_prompt.txt"
PROMPT_A2 = "insight_corpus_synthesis_prompt.txt"

#: A2 的输出分两路生成（**输入仍是全部 A1 画像**），由程序合并。
#: 根因：实测单次调用在约 31k completion 处被服务端截断（3 次中 2 次失败），
#: 而 `topics` 一个字段就占输出的约 69%。
A2_PARTS: Tuple[str, ...] = ("topics", "patterns")
#: 每一路负责的字段，互不重叠。
A2_PART_FIELDS: Dict[str, Tuple[str, ...]] = {
    "topics": ("summary", "overview", "limitations", "topics"),
    "patterns": ("controversy_axes", "discussion_patterns", "notable_phenomena"),
}
A2_PART_LABELS: Dict[str, str] = {
    "topics": "议题合并与整体概述",
    "patterns": "争议轴、讨论形态与特殊现象",
}
#: `topics` 那一路的详情分批上限：先规划全部议题，再每批补全这么多个的详情。
#: ⚠️ 批次越大调用越少、输入越省，但单批输出越长。实测单议题约 736 字符，
#: 10 个约 7.4k 字符，远低于服务端实际可用的 ~31k completion。
A2_TOPICS_PER_BATCH = 10
#: 详情批次的并发度（1 = 串行）。批次之间互不依赖，结果按批序重组。
A2_BATCH_CONCURRENCY = 4

#: 单篇正文送进 A1 的字符上限（每篇各自）。与实验脚本口径一致。
A1_BODY_MAX_CHARS = 3000
#: A2 单次调用的默认输出 token 上限。
#: ⚠️ 这是**实验得出的配置值**，不是通用结论：8000/16000/32000 都实测过失败
#: （截断或推理吃满额度），64000 才完整结束。真实部署应确认服务端支持该上限，
#: 由 `settings.insight_a2_max_output_tokens` 覆盖。
DEFAULT_A2_MAX_OUTPUT_TOKENS = 64000
TEMP_A1 = 0.2
TEMP_A2 = 0.2
#: 单个工作单元的有限次尝试（含纠正重试）。不无限重试。
MAX_ATTEMPTS = 2
#: 纠正重试时回灌给模型的畸形输出长度上限（字符）。
CORRECTION_RAW_CHARS = 6000
#: 失败记录里保留的原始响应长度上限（字符）。
ERROR_RAW_CHARS = 2000
#: 异常描述匹配阈值：A2 的特殊现象描述与 A1 异常描述的相似度达到该值，
#: 即认为它在复述该异常，证据坐标必须来自该异常。
ANOMALY_MATCH_RATIO = 0.6
#: 单来源议题「疑似复述 A1」的提示阈值：仅产生 warning，不判失败。
#: 取值偏保守（高），宁可漏报也不要制造噪音。
SINGLE_SOURCE_REPEAT_RATIO = 0.85

#: 正常的结束原因见共享实现 `insight_b_stages.OK_FINISH`（A/B 同一判据）。


def _truncation_block(raw: str) -> str:
    """回灌「输出被截断」，要求更紧凑地重写。

    根因是输出太长（服务端在总 token 上限处截断），所以只要求「重新输出完整 JSON」
    不够：必须同时压缩文字字段，否则同样的长度还会再被截断。
    """
    return (
        "\n\n---\n"
        "## 上一次输出被截断了（必须修正）\n"
        f"上一次只返回了 {len(raw)} 字符就中断，JSON 不完整（括号或字符串未闭合）。\n"
        "请重新输出**完整且合法**的 JSON，并**显著压缩文字长度**：\n"
        "- 每个 `description` / `interpretation` / `overview` 尽量短。\n"
        "- `by_source[].contribution` 一句话即可。\n"
        "- `evidence_refs` 只保留最直接支撑的 1–2 条，不要罗列。\n"
        "- 议题按实际价值取舍，不要为凑数量展开。\n"
        "保持原有语义与字段，不要省略字段或来源。只输出 JSON，不要解释。"
    )


class A2ValidationError(StageError):
    """A2 输出违反结构或证据约束（可带原始响应，供追溯与纠正重试）。"""

    def __init__(
        self,
        message: str,
        *,
        violations: Sequence[str],
        raw: str = "",
        finish_reason: str = "",
    ):
        super().__init__(message)
        self.violations = list(violations)
        self.raw = raw
        self.finish_reason = finish_reason

    def detail(self) -> Dict[str, Any]:
        """可落盘的紧凑形式（不保留完整原始响应）。"""
        return {
            "message": str(self),
            "violations": list(self.violations),
            "finish_reason": self.finish_reason,
            "raw_chars": len(self.raw),
            "raw_head": self.raw[:ERROR_RAW_CHARS],
        }


def _emit(checkpoint: Optional[Checkpoint], **event: Any) -> None:
    """发一个检查点事件。回调自身出错不得影响主流程。"""
    if checkpoint is None:
        return
    try:
        checkpoint(event)
    except Exception:  # noqa: BLE001 - 记录进度不能成为新的失败源
        logger.warning("检查点回调失败：%s", event.get("stage"), exc_info=True)


def _workers(concurrency: int, job_count: int) -> int:
    return max(1, min(int(concurrency or 1), max(1, job_count)))


def _correction_block(err: JsonParseError) -> str:
    raw = err.raw or ""
    snippet = (
        raw
        if len(raw) <= CORRECTION_RAW_CHARS
        else raw[:CORRECTION_RAW_CHARS] + "\n…（已截断）"
    )
    return (
        "\n\n---\n"
        "## 上一次输出无法解析（必须修正）\n"
        f"解析错误：{err}\n"
        "上一次的输出如下（可能不完整）：\n"
        "```\n"
        f"{snippet}\n"
        "```\n"
        "请重新输出**完整且合法**的 JSON：保持原有语义与字段，不要省略任何已给出的条目，"
        "注意对象与数组元素之间的逗号、不要有尾逗号、字符串内的引号必须转义。"
        "只输出 JSON，不要解释。"
    )


def invoke_once(
    llm_factory: LLMFactory,
    temperature: float,
    prompt: str,
    *,
    max_tokens: Optional[int] = None,
) -> Tuple[str, str, Dict[str, Any]]:
    """调用一次模型，返回 `(正文, finish_reason, 元数据)`。不解析、不重试。"""
    llm = llm_factory(temperature)
    if max_tokens:
        resp = llm.invoke(prompt, max_tokens=int(max_tokens))
    else:
        resp = llm.invoke(prompt)
    content = getattr(resp, "content", None)
    meta = getattr(resp, "response_metadata", None) or {}
    finish = str(meta.get("finish_reason") or "")
    return ("" if content is None else str(content)), finish, dict(meta)


def _invoke_json(
    llm_factory: LLMFactory,
    temperature: float,
    prompt: str,
    *,
    max_tokens: Optional[int] = None,
    max_attempts: int = MAX_ATTEMPTS,
    require_complete: bool = False,
) -> Tuple[Dict[str, Any], str, List[Dict[str, Any]]]:
    """调用并解析 JSON；有限次纠正重试。

    `require_complete=True` 时检查 `finish_reason`：非正常结束视为失败
    （**不**把截断的半截 JSON 当成功）。返回 `(解析结果, finish_reason, 失败记录)`。
    """
    errors: List[Dict[str, Any]] = []
    current = prompt
    last: Optional[Exception] = None
    finish = ""
    for _ in range(max(1, max_attempts)):
        try:
            raw, finish, _meta = invoke_once(
                llm_factory, temperature, current, max_tokens=max_tokens
            )
            if require_complete and finish not in OK_FINISH:
                raise A2ValidationError(
                    f"模型输出未正常结束：finish_reason={finish!r}（输出不完整，不予采信）",
                    violations=[f"finish_reason={finish!r}"],
                    raw=raw,
                    finish_reason=finish,
                )
            if require_complete and not raw.strip():
                raise A2ValidationError(
                    "模型输出为空正文（可能推理占满了输出额度）",
                    violations=["empty_content"],
                    raw=raw,
                    finish_reason=finish,
                )
            if require_complete and not json_complete(raw):
                # ⚠️ 实测：服务端在总 token 上限处截断时仍返回 finish_reason='stop'，
                #    但输出是半截字符串。只看结束原因会把截断当成功。
                raise A2ValidationError(
                    "模型输出被截断（JSON 结构不完整：括号或字符串未闭合）",
                    violations=["truncated_output"],
                    raw=raw,
                    finish_reason=finish,
                )
            return parse_json(raw), finish, errors
        except JsonParseError as exc:
            last = exc
            errors.append({"type": "json_parse", "error": str(exc), "raw": exc.raw})
            current = prompt + _correction_block(exc)
        except A2ValidationError as exc:
            last = exc
            errors.append({"type": "incomplete", "error": str(exc), **exc.detail()})
            # 截断/空正文无法靠「纠正上一次的半截 JSON」修复：
            # 必须要求重写**并压缩长度**，否则同样的长度还会再次被截断。
            current = prompt + (
                _truncation_block(exc.raw)
                if "truncated_output" in exc.violations
                else ""
            )
        except Exception as exc:  # noqa: BLE001 - 非解析错误原样重试
            last = exc
            errors.append({"type": type(exc).__name__, "error": str(exc)})
            current = prompt
    if isinstance(last, A2ValidationError):
        raise last
    if isinstance(last, JsonParseError):
        # ⚠️ 必须带着原始响应抛出：否则「解析失败」只剩一行错误，
        #    无法判断是截断、未转义引号还是模型真的写坏了 JSON。
        raise A2ValidationError(
            f"模型输出无法解析为 JSON（已重试 {len(errors)} 次）：{last}",
            violations=[f"json_parse: {last}"],
            raw=last.raw or "",
            finish_reason=finish,
        ) from last
    raise StageError(f"模型调用失败：{type(last).__name__}: {last}") from last


# ── A1：按篇画像 ─────────────────────────────────────────────────────────


def note_prompt(
    template: str,
    note: CorpusNote,
    brief: Dict[str, Any],
    *,
    body_max_chars: int = A1_BODY_MAX_CHARS,
) -> str:
    """A1 的单篇 Prompt。评论带篇内位置索引（模型只能引用这些下标）。"""
    b = brief_fields(brief)
    block = "\n".join(f"[{i}] {t}" for i, t in note.indexed())
    return template.format(
        subject=b["subject"],
        task_goal=b["task_goal"],
        content_angle=b["content_angle"],
        note_title=note.title or "（未提供标题）",
        note_body=((note.body or "")[:body_max_chars] or "（未提供正文）"),
        count=note.count,
        comments_block=block,
    )


def validate_profile(result: Dict[str, Any], note: CorpusNote) -> Tuple[Dict[str, Any], List[str]]:
    """校验并规整单篇画像，返回 `(画像, 问题记录)`。

    - `comment_indices` 必须落在 `[0, 该篇评论数)`，非法下标**剔除并记录**。
    - `evidence_refs` 必须是 `comment_indices` 的子集，越界者**剔除并记录**。
    - 剔除后没有任何有效评论下标的议题**丢弃并记录**（不静默）。

    不抛异常：单篇失败不应炸掉整层，问题全部进 `rejects`。
    """
    n = note.count
    problems: List[str] = []
    topics: List[Dict[str, Any]] = []
    raw_topics = result.get("local_topics") or []
    if not isinstance(raw_topics, list):
        problems.append("local_topics 不是数组，已按空处理")
        raw_topics = []

    for row in raw_topics:
        if not isinstance(row, dict):
            problems.append("local_topics 含非对象条目，已丢弃")
            continue
        raw_idx = row.get("comment_indices") or []
        if not isinstance(raw_idx, list):
            problems.append("comment_indices 不是数组，已按空处理")
            raw_idx = []
        idx: List[int] = []
        for x in raw_idx:
            if isinstance(x, int) and not isinstance(x, bool) and 0 <= x < n:
                if x not in idx:
                    idx.append(x)
            else:
                problems.append(f"comment_indices 含无效下标 {x!r}（该篇仅 {n} 条），已剔除")
        raw_ev = row.get("evidence_refs") or []
        if not isinstance(raw_ev, list):
            problems.append("evidence_refs 不是数组，已按空处理")
            raw_ev = []
        ev: List[int] = []
        for x in raw_ev:
            if isinstance(x, int) and not isinstance(x, bool) and x in idx:
                if x not in ev:
                    ev.append(x)
            else:
                problems.append(f"evidence_refs 含非 comment_indices 的下标 {x!r}，已剔除")
        if not idx:
            problems.append(
                f"议题 {row.get('name')!r} 无有效评论下标，已丢弃"
            )
            continue
        topics.append(
            {
                "local_topic_id": f"{note.note_id}-t{len(topics) + 1}",
                "name": str(row.get("name") or ""),
                "description": str(row.get("description") or ""),
                "discussion_mode": [
                    str(m) for m in (row.get("discussion_mode") or []) if str(m).strip()
                ],
                "comment_indices": idx,
                "evidence_refs": ev,
            }
        )

    anomalies: List[Dict[str, Any]] = []
    for row in result.get("anomalies") or []:
        if not isinstance(row, dict):
            problems.append("anomalies 含非对象条目，已丢弃")
            continue
        ev = []
        for x in row.get("evidence_refs") or []:
            if isinstance(x, int) and not isinstance(x, bool) and 0 <= x < n:
                if x not in ev:
                    ev.append(x)
            else:
                problems.append(f"异常证据含无效下标 {x!r}，已剔除")
        desc = str(row.get("description") or "")
        if not desc:
            problems.append("异常缺少描述，已丢弃")
            continue
        if not ev:
            # 保留描述但如实记为空证据：不编造坐标。
            problems.append(f"异常 {desc!r} 无有效证据坐标")
        anomalies.append({"description": desc, "evidence_refs": ev})

    profile = {
        "note_id": note.note_id,
        "title": note.title,
        "comment_count": n,
        "atmosphere": str(result.get("atmosphere") or ""),
        "anomalies": anomalies,
        "local_topics": topics,
    }
    return profile, problems


def run_a1(
    corpus: InsightCorpus,
    brief: Dict[str, Any],
    *,
    prompts: Dict[str, str],
    llm_factory: LLMFactory,
    concurrency: int = 4,
    checkpoint: Optional[Checkpoint] = None,
    max_attempts: int = MAX_ATTEMPTS,
) -> Dict[str, Any]:
    """对每篇跑一次 A1，返回 `{profiles, rejects, failed, concurrency}`。

    单篇失败**隔离**：重试耗尽后记入 `failed`，其余篇继续。
    """
    template = prompts[PROMPT_A1]
    notes = list(corpus.notes)
    total_notes = len(notes)
    profiles: List[Dict[str, Any]] = []
    rejects: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []

    def work(item: Tuple[int, CorpusNote]) -> Dict[str, Any]:
        index, note = item
        prompt = note_prompt(template, note, brief)
        _emit(
            checkpoint,
            stage="a1",
            unit=note.note_id,
            event="start",
            index=index,
            total=total_notes,
            comments=note.count,
        )
        started = time.time()
        try:
            result, finish, errors = _invoke_json(
                llm_factory, TEMP_A1, prompt, max_attempts=max_attempts
            )
        except Exception as exc:  # noqa: BLE001 - 单篇失败隔离
            _emit(
                checkpoint,
                stage="a1",
                unit=note.note_id,
                event="error",
                index=index,
                total=total_notes,
                error=f"{type(exc).__name__}: {exc}",
                seconds=round(time.time() - started, 1),
            )
            return {
                "failed": {
                    "note_id": note.note_id,
                    "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                }
            }
        profile, problems = validate_profile(result, note)
        _emit(
            checkpoint,
            stage="a1",
            unit=note.note_id,
            event="ok",
            index=index,
            total=total_notes,
            topics=len(profile["local_topics"]),
            problems=len(problems),
            finish_reason=finish,
            seconds=round(time.time() - started, 1),
        )
        return {
            "profile": profile,
            "problems": problems,
            "errors": [
                {"note_id": note.note_id, **{k: v for k, v in e.items() if k != "raw"}}
                for e in errors
            ],
        }

    workers = _workers(concurrency, len(notes))
    jobs = list(enumerate(notes, start=1))
    if workers == 1:
        outcomes = [work(job) for job in jobs]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(work, jobs))

    for outcome in outcomes:
        if "failed" in outcome:
            failed.append(outcome["failed"])
            continue
        profiles.append(outcome["profile"])
        for p in outcome["problems"]:
            rejects.append({"note_id": outcome["profile"]["note_id"], "problem": p})
        rejects.extend(outcome["errors"])

    return {
        "profiles": profiles,
        "rejects": rejects,
        "failed": failed,
        "concurrency": workers,
    }


# ── A2：跨篇综合 ─────────────────────────────────────────────────────────


def profiles_block(profiles: Sequence[Dict[str, Any]]) -> str:
    """构造送进 A2 的画像文本。

    ⚠️ **不含** `comment_indices`：A2 只能引用 A1 已给出的代表性坐标。
    """
    parts: List[str] = []
    for p in profiles:
        lines = [f"### note_id={p['note_id']}"]
        if p.get("atmosphere"):
            lines.append(f"atmosphere: {p['atmosphere']}")
        for a in p.get("anomalies") or []:
            ev = ", ".join(f"{p['note_id']}#{i}" for i in a.get("evidence_refs") or [])
            lines.append(f"anomaly: {a.get('description') or ''} | 证据: {ev or '（无）'}")
        for t in p.get("local_topics") or []:
            modes = " / ".join(t.get("discussion_mode") or [])
            ev = ", ".join(f"{p['note_id']}#{i}" for i in t.get("evidence_refs") or [])
            lines.append(
                f"- {t['local_topic_id']} | {t.get('name') or ''} | "
                f"{t.get('description') or ''} | 讨论形态: {modes} | 证据: {ev or '（无）'}"
            )
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def synthesis_prompt(
    template: str,
    profiles: Sequence[Dict[str, Any]],
    brief: Dict[str, Any],
    *,
    part: Optional[str] = None,
) -> str:
    """A2 的 Prompt。

    `part` 非空时追加「本轮输出范围」：**输入不变**（仍是全部画像），
    只限定这一路要产出的字段。
    """
    b = brief_fields(brief)
    prompt = template.format(
        subject=b["subject"],
        task_goal=b["task_goal"],
        content_angle=b["content_angle"],
        note_count=len(profiles),
        profiles_block=profiles_block(profiles),
    )
    if part is None:
        return prompt
    fields = A2_PART_FIELDS[part]
    others = [
        f
        for p, names in A2_PART_FIELDS.items()
        if p != part
        for f in names
    ]
    listed = "、".join(f"`{f}`" for f in fields)
    omitted = "、".join(f"`{f}`" for f in others)
    return prompt + (
        "\n\n---\n"
        "## 本轮输出范围（必须遵守）\n"
        f"本轮只负责：{A2_PART_LABELS[part]}。\n"
        f"**只输出这些字段**：{listed}。\n"
        f"其余字段由另一次调用生成，**必须省略**：{omitted}（不要写空数组占位，直接不要出现）。\n"
        "你仍然拿到**全部**逐篇画像，分析与判断的依据与完整综合时**完全相同**："
        "不要因为只输出一部分字段而缩小比较范围或降低分析深度。\n"
        "只输出 JSON，不要解释。"
    )


def _plan_block() -> str:
    """`topics` 那一路的第一阶段：只规划全局议题，不写详情。"""
    return (
        "\n\n---\n"
        "## 本轮输出范围（必须遵守）\n"
        "本轮只做**全局议题规划**：确定全部跨来源议题，以及它们各自合并了哪些局部议题。\n"
        "**只输出**：`summary`、`overview`、`limitations`、`topics`。\n"
        "`topics` 里每个议题**只含** `name` 与 `merged_from`；"
        "`description` / `by_source` / `interpretation` / `evidence_refs` / "
        "`counter_evidence_refs` / `relevance` 由后续调用补全，本轮**必须省略**。\n"
        "`controversy_axes` / `discussion_patterns` / `notable_phenomena` 由另一次调用生成，"
        "本轮**必须省略**（不要写空数组占位）。\n"
        "你拿到的是**全部**逐篇画像，判断依据与完整综合时完全相同："
        "不要缩小比较范围或降低分析深度。\n"
        "只输出 JSON，不要解释。"
    )


def _batch_block(
    plan_topics: Sequence[Dict[str, Any]], indices: Sequence[int]
) -> str:
    """详情阶段的 Prompt 追加段：写明这一批负责哪些全局议题。"""
    listed = "\n".join(
        f"- index={i} | name={plan_topics[i].get('name') or ''} | "
        f"merged_from={json.dumps(list(plan_topics[i].get('merged_from') or []), ensure_ascii=False)}"
        for i in indices
    )
    return (
        "\n\n---\n"
        "## 本轮输出范围（必须遵守）\n"
        "全局议题已经确定，本轮**只补全下列议题的详情**（`index` 是全局下标）：\n"
        f"{listed}\n\n"
        "**只输出一个 JSON 对象**，形如 `{\"topics\": [...]}`（不要输出裸数组，不要加解释）。\n"
        "`topics` 的每个元素含：`index`（必须与上表一致）、"
        "`description`、`relevance`、`by_source`、`interpretation`、"
        "`evidence_refs`、`counter_evidence_refs`。\n"
        "**不得**新增、删除、合并或拆分议题，**不得**修改 `merged_from` 与 `name`。\n"
        "`by_source` 必须覆盖该议题 `merged_from` 涉及的全部来源笔记。\n"
        "`summary` / `overview` / `limitations` 已由上一阶段生成，本轮**必须省略**；"
        "`controversy_axes` / `discussion_patterns` / `notable_phenomena` 也**必须省略**。\n"
        "你拿到的是**全部**逐篇画像：不要因为只写一部分议题而缩小比较范围。\n"
        "只输出 JSON，不要解释。"
    )


def plan_batches(
    plan_topics: Sequence[Dict[str, Any]], per_batch: int = A2_TOPICS_PER_BATCH
) -> List[List[int]]:
    """把议题下标均衡装箱成若干批。

    权重取 `len(merged_from)`：`by_source` 必须覆盖每个来源，
    所以来源越多、该议题的详情越长。按「最轻的箱子优先」分配，
    避免几个重议题挤在同一批。批数 = ⌈议题数 / per_batch⌉。
    """
    count = len(plan_topics)
    if count == 0:
        return []
    size = max(1, int(per_batch or 1))
    n_batches = max(1, -(-count // size))
    weights = [max(1, len(t.get("merged_from") or [])) for t in plan_topics]
    bins: List[List[int]] = [[] for _ in range(n_batches)]
    loads = [0] * n_batches
    for idx in sorted(range(count), key=lambda i: (-weights[i], i)):
        k = min(range(n_batches), key=lambda j: (loads[j], j))
        bins[k].append(idx)
        loads[k] += weights[idx]
    return [sorted(b) for b in bins if b]


def allowed_evidence(profiles: Sequence[Dict[str, Any]]) -> Dict[str, Set[int]]:
    """A2 可引用的坐标集合：A1 已给出的 `evidence_refs` 并集（按篇）。"""
    out: Dict[str, Set[int]] = {}
    for p in profiles:
        bucket = out.setdefault(str(p["note_id"]), set())
        for t in p.get("local_topics") or []:
            bucket.update(int(i) for i in (t.get("evidence_refs") or []))
        for a in p.get("anomalies") or []:
            bucket.update(int(i) for i in (a.get("evidence_refs") or []))
    return out


def parse_coord(value: Any) -> Tuple[str, Optional[int]]:
    """`"{note_id}#{序号}"` → `(note_id, 序号)`；非法返回 `("", None)`。"""
    if not isinstance(value, str) or "#" not in value:
        return "", None
    note, _, idx = value.rpartition("#")
    try:
        return note.strip(), int(idx)
    except ValueError:
        return note.strip(), None


def _check_refs(
    refs: Any,
    allowed: Dict[str, Set[int]],
    where: str,
    violations: List[str],
    warnings: List[str],
) -> None:
    if refs is None:
        return
    if not isinstance(refs, list):
        violations.append(f"{where}: 不是数组")
        return
    for ref in refs:
        note, idx = parse_coord(ref)
        if not note or idx is None:
            violations.append(f"{where}: 坐标格式非法 {ref!r}")
        elif note not in allowed:
            violations.append(f"{where}: 引用了未参与分析的笔记 {note}")
        elif idx not in allowed[note]:
            violations.append(
                f"{where}: {ref} 不在 A1 已给出的证据坐标内"
                f"（该篇可用：{sorted(allowed[note])}）"
            )


def _bind_anomaly_evidence(
    result: Dict[str, Any], profiles: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """把特殊现象的证据坐标绑定回 A1 异常自带的坐标。

    模型曾复述 A1 异常描述、却把证据换成别的议题的坐标。程序按描述相似度
    认定「它在说这个异常」，若坐标与该异常不一致 ⇒ **由程序改写为该异常的坐标**
    并记录（不是静默，也不是相信模型）。
    """
    anomalies: List[Tuple[str, List[int], str]] = []
    for p in profiles:
        for a in p.get("anomalies") or []:
            refs = [int(i) for i in (a.get("evidence_refs") or [])]
            if refs:
                anomalies.append((str(a.get("description") or ""), refs, str(p["note_id"])))
    if not anomalies:
        return []

    corrections: List[Dict[str, Any]] = []
    for i, ph in enumerate(result.get("notable_phenomena") or [], start=1):
        if not isinstance(ph, dict):
            continue
        desc = str(ph.get("description") or "")
        if not desc:
            continue
        best: Optional[Tuple[float, List[int], str, str]] = None
        for a_desc, a_refs, note_id in anomalies:
            ratio = SequenceMatcher(None, desc, a_desc).ratio()
            if best is None or ratio > best[0]:
                best = (ratio, a_refs, note_id, a_desc)
        if best is None or best[0] < ANOMALY_MATCH_RATIO:
            continue
        _ratio, a_refs, note_id, a_desc = best
        expected = [f"{note_id}#{i}" for i in a_refs]
        current = ph.get("evidence_refs")
        if not isinstance(current, list) or list(current) != expected:
            corrections.append(
                {
                    "where": f"notable_phenomena[{i}]",
                    "matched_anomaly": a_desc,
                    "from": current,
                    "to": expected,
                }
            )
            ph["evidence_refs"] = expected
    return corrections


def topic_counts(
    topics: Sequence[Dict[str, Any]], profiles: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """按 `merged_from` 回查 A1 的 `comment_indices`，去重后统计篇数与评论数。"""
    index: Dict[str, Tuple[str, List[int]]] = {
        t["local_topic_id"]: (str(p["note_id"]), list(t.get("comment_indices") or []))
        for p in profiles
        for t in p.get("local_topics") or []
    }
    rows: List[Dict[str, Any]] = []
    for topic in topics:
        notes: Set[str] = set()
        comments: Set[Tuple[str, int]] = set()
        for lid in topic.get("merged_from") or []:
            note_id, indices = index.get(str(lid), ("", []))
            if note_id:
                notes.add(note_id)
                comments.update((note_id, i) for i in indices)
        rows.append(
            {
                "name": topic.get("name"),
                "note_count": len(notes),
                "comment_count": len(comments),
                "merged_source_count": len(topic.get("merged_from") or []),
            }
        )
    return rows


def validate_synthesis(
    result: Dict[str, Any], profiles: Sequence[Dict[str, Any]]
) -> Tuple[List[str], List[str]]:
    """校验 A2 结构，返回 `(violations, warnings)`。

    **violations（硬）**：缺契约字段、`merged_from` 引用不存在的 ID、
    同一局部议题被重复合并、`by_source` 漏掉来源、证据坐标超出 A1 并集。
    **warnings（软）**：证据来自 `merged_from` 未涉及的笔记等，只记录不失败。
    """
    violations: List[str] = []
    warnings: List[str] = []

    for key in ("summary", "limitations", "overview"):
        value = result.get(key)
        if not isinstance(value, str) or not value.strip():
            violations.append(f"缺少契约字段或为空：{key}")

    topics = result.get("topics")
    if not isinstance(topics, list):
        violations.append("topics 不是数组")
        topics = []

    known = {
        t["local_topic_id"] for p in profiles for t in (p.get("local_topics") or [])
    }
    allowed = allowed_evidence(profiles)
    seen: Dict[str, int] = {}

    for ti, topic in enumerate(topics, start=1):
        where = f"topics[{ti}]"
        if not isinstance(topic, dict):
            violations.append(f"{where}: 不是对象")
            continue
        merged = topic.get("merged_from")
        if not isinstance(merged, list) or not merged:
            violations.append(f"{where}: merged_from 缺失或为空")
            merged = []
        for lid in merged:
            lid = str(lid)
            if lid not in known:
                violations.append(f"{where}: merged_from 引用不存在的 local_topic_id {lid}")
            elif lid in seen:
                violations.append(f"{lid} 被重复合并：{where} 与 topics[{seen[lid]}]")
            else:
                seen[lid] = ti
        sources = {lid.rsplit("-t", 1)[0] for lid in map(str, merged) if "-t" in lid}
        listed = {
            str(s.get("note_id"))
            for s in (topic.get("by_source") or [])
            if isinstance(s, dict)
        }
        for missing in sorted(sources - listed):
            violations.append(f"{where}: by_source 缺少来源 {missing}")

        _check_refs(topic.get("evidence_refs"), allowed, f"{where}.evidence_refs", violations, warnings)
        _check_refs(
            topic.get("counter_evidence_refs"),
            allowed,
            f"{where}.counter_evidence_refs",
            violations,
            warnings,
        )
        for ref in topic.get("evidence_refs") or []:
            note, _ = parse_coord(ref)
            if note and sources and note not in sources:
                warnings.append(f"{where}: 证据 {ref} 来自 merged_from 未涉及的笔记")

        # 单来源议题：解释若与 A1 的原描述高度相似，很可能只是复述而非综合。
        # ⚠️ 只记录，不判失败、不删议题：文字相似不等于复述，由人判断。
        if len(sources) == 1:
            origin = [
                str(t.get("description") or "")
                for p in profiles
                for t in (p.get("local_topics") or [])
                if str(t.get("local_topic_id")) in {str(m) for m in merged}
            ]
            mine = str(topic.get("interpretation") or "")
            best = max(
                (SequenceMatcher(None, mine, o).ratio() for o in origin if o),
                default=0.0,
            )
            if mine and best >= SINGLE_SOURCE_REPEAT_RATIO:
                warnings.append(
                    f"{where}: 单来源议题的解释与 A1 原描述高度相似"
                    f"（{best:.2f} ≥ {SINGLE_SOURCE_REPEAT_RATIO}），可能只是复述 A1"
                )

    known_notes = {str(p["note_id"]) for p in profiles}
    for ai, axis in enumerate(result.get("controversy_axes") or [], start=1):
        if not isinstance(axis, dict):
            violations.append(f"controversy_axes[{ai}]: 不是对象")
            continue
        _check_refs(
            axis.get("evidence_refs"),
            allowed,
            f"controversy_axes[{ai}].evidence_refs",
            violations,
            warnings,
        )
        for si, side in enumerate(axis.get("sides") or [], start=1):
            if not isinstance(side, dict):
                violations.append(f"controversy_axes[{ai}].sides[{si}]: 不是对象")
                continue
            _check_refs(
                side.get("evidence_refs"),
                allowed,
                f"controversy_axes[{ai}].sides[{si}].evidence_refs",
                violations,
                warnings,
            )
            # `note_ids` 也要核：它是纯标识，不查就会被缩写的 ID 混过去。
            for note_id in side.get("note_ids") or []:
                if str(note_id) not in known_notes:
                    violations.append(
                        f"controversy_axes[{ai}].sides[{si}].note_ids: "
                        f"引用了未参与分析的笔记 {note_id}"
                    )

    for pi, pat in enumerate(result.get("discussion_patterns") or [], start=1):
        if not isinstance(pat, dict):
            violations.append(f"discussion_patterns[{pi}]: 不是对象")
            continue
        _check_refs(
            pat.get("evidence_refs"),
            allowed,
            f"discussion_patterns[{pi}].evidence_refs",
            violations,
            warnings,
        )

    for ni, ph in enumerate(result.get("notable_phenomena") or [], start=1):
        if not isinstance(ph, dict):
            violations.append(f"notable_phenomena[{ni}]: 不是对象")
            continue
        _check_refs(
            ph.get("evidence_refs"),
            allowed,
            f"notable_phenomena[{ni}].evidence_refs",
            violations,
            warnings,
        )

    return violations, warnings


def _violation_block(violations: Sequence[str]) -> str:
    """回灌「校验没通过」，要求只修这些具体问题。"""
    listed = "\n".join(f"- {v}" for v in violations)
    return (
        "\n\n---\n"
        "## 上一次输出未通过校验（必须修正）\n"
        f"共 {len(violations)} 项：\n"
        f"{listed}\n\n"
        "修正要求：\n"
        "- 同一 `local_topic_id` **只能**出现在一个跨来源议题的 `merged_from` 里；"
        "若两个议题在讲同一件事，请合并成一个。\n"
        "- 所有坐标与 `note_id` **必须逐字来自输入**：不得使用输入里没有出现的评论序号，"
        "也不得缩写、截断或改写 `note_id`。\n"
        "保持原有语义与字段，不要省略字段。只输出 JSON，不要解释。"
    )


def _part_violations(
    part: str, result: Dict[str, Any], profiles: Sequence[Dict[str, Any]]
) -> List[str]:
    """只针对这一路负责的字段做校验。

    复用 `validate_synthesis`：把其余字段填成**合法占位**后再校验，
    因此返回的违规项必然属于这一路（不需要再按字符串前缀筛选）。
    """
    fields = A2_PART_FIELDS[part]
    scaffold: Dict[str, Any] = {}
    for other, names in A2_PART_FIELDS.items():
        if other == part:
            continue
        for name in names:
            scaffold[name] = "（另一路）" if name in ("summary", "limitations", "overview") else []
    for name in fields:
        if name in result:
            scaffold[name] = result[name]

    violations, _warnings = validate_synthesis(scaffold, profiles)
    missing = [f"{part}.{name}" for name in fields if name not in result]
    if missing:
        violations = [f"缺少字段：{', '.join(missing)}"] + violations
    return violations


def _run_a2_part(
    part: str,
    profiles: Sequence[Dict[str, Any]],
    brief: Dict[str, Any],
    *,
    prompts: Dict[str, str],
    llm_factory: LLMFactory,
    max_output_tokens: int,
    max_attempts: int,
    checkpoint: Optional[Checkpoint],
) -> Dict[str, Any]:
    """跑 A2 的一路：输入是**全部**画像，只产出该路负责的字段。

    校验不通过时**只重跑这一路**，并把具体的违规项回灌给模型。
    """
    fields = A2_PART_FIELDS[part]
    unit = f"synthesis:{part}"
    base = synthesis_prompt(prompts[PROMPT_A2], profiles, brief, part=part)
    _emit(
        checkpoint,
        stage="a2",
        unit=unit,
        event="start",
        profiles=len(profiles),
        fields=list(fields),
        max_output_tokens=int(max_output_tokens),
    )
    started = time.time()
    all_errors: List[Dict[str, Any]] = []
    try:
        result, finish, errors = _invoke_json(
            llm_factory,
            TEMP_A2,
            base,
            max_tokens=max_output_tokens,
            max_attempts=max_attempts,
            require_complete=True,
        )
        all_errors.extend(errors)
        violations = _part_violations(part, result, profiles)
        if violations and max_attempts > 1:
            _emit(
                checkpoint,
                stage="a2",
                unit=unit,
                event="retry",
                violations=len(violations),
            )
            retry_result, retry_finish, retry_errors = _invoke_json(
                llm_factory,
                TEMP_A2,
                base + _violation_block(violations),
                max_tokens=max_output_tokens,
                max_attempts=1,
                require_complete=True,
            )
            all_errors.extend(retry_errors)
            retry_violations = _part_violations(part, retry_result, profiles)
            if len(retry_violations) <= len(violations):
                result, finish, violations = retry_result, retry_finish, retry_violations
        if violations:
            raise A2ValidationError(
                f"A2 的 {part} 路未通过校验（{len(violations)} 项）",
                violations=violations,
                raw=str(result)[:ERROR_RAW_CHARS],
                finish_reason=finish,
            )
    except Exception as exc:  # noqa: BLE001 - 如实记录，不伪装成功
        _emit(
            checkpoint,
            stage="a2",
            unit=unit,
            event="error",
            error=f"{type(exc).__name__}: {str(exc)[:300]}",
            seconds=round(time.time() - started, 1),
        )
        raise
    _emit(
        checkpoint,
        stage="a2",
        unit=unit,
        event="ok",
        fields=list(fields),
        finish_reason=finish,
        seconds=round(time.time() - started, 1),
    )
    return {"part": part, "result": result, "finish": finish, "errors": all_errors}


def _plan_violations(
    plan: Dict[str, Any], profiles: Sequence[Dict[str, Any]]
) -> List[str]:
    """规划阶段的校验：只要 name + merged_from，且合并关系必须合法。"""
    violations: List[str] = []
    for key in ("summary", "limitations", "overview"):
        value = plan.get(key)
        if not isinstance(value, str) or not value.strip():
            violations.append(f"缺少契约字段或为空：{key}")
    topics = plan.get("topics")
    if not isinstance(topics, list) or not topics:
        return violations + ["topics 缺失或为空"]
    known = {t["local_topic_id"] for p in profiles for t in (p.get("local_topics") or [])}
    seen: Dict[str, int] = {}
    for ti, topic in enumerate(topics, start=1):
        where = f"topics[{ti}]"
        if not isinstance(topic, dict):
            violations.append(f"{where}: 不是对象")
            continue
        if not str(topic.get("name") or "").strip():
            violations.append(f"{where}: name 缺失或为空")
        merged = topic.get("merged_from")
        if not isinstance(merged, list) or not merged:
            violations.append(f"{where}: merged_from 缺失或为空")
            continue
        for lid in merged:
            lid = str(lid)
            if lid not in known:
                violations.append(f"{where}: merged_from 引用不存在的 local_topic_id {lid}")
            elif lid in seen:
                violations.append(f"{lid} 被重复合并：{where} 与 topics[{seen[lid]}]")
            else:
                seen[lid] = ti
    return violations


def _batch_topics(
    indices: Sequence[int],
    plan_topics: Sequence[Dict[str, Any]],
    payload: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """把一批详情按下标对齐到规划结果，并**由程序强制**写回 `name`/`merged_from`。"""
    violations: List[str] = []
    expected = list(indices)
    got = payload.get("topics")
    if not isinstance(got, list):
        return [], ["topics 不是数组"]
    by_index: Dict[int, Dict[str, Any]] = {}
    for item in got:
        if not isinstance(item, dict):
            violations.append("topics 里有非对象元素")
            continue
        try:
            idx = int(item.get("index"))
        except (TypeError, ValueError):
            violations.append(f"topics 元素缺少合法 index：{item.get('index')!r}")
            continue
        if idx not in expected:
            violations.append(f"topics 返回了本批未分配的 index={idx}")
            continue
        if idx in by_index:
            violations.append(f"topics 重复返回 index={idx}")
            continue
        by_index[idx] = item
    for idx in expected:
        if idx not in by_index:
            violations.append(f"topics 缺少 index={idx} 的详情")
    out: List[Dict[str, Any]] = []
    for idx in expected:
        item = dict(by_index.get(idx) or {})
        item.pop("index", None)
        # ⚠️ 规划是唯一依据：详情阶段写的内容一律不采信。
        item["name"] = plan_topics[idx].get("name")
        item["merged_from"] = list(plan_topics[idx].get("merged_from") or [])
        out.append(item)
    return out, violations


def _batch_violations(
    batch_topics: Sequence[Dict[str, Any]], profiles: Sequence[Dict[str, Any]]
) -> List[str]:
    """只校验这一批的议题（复用 `validate_synthesis`，其余字段填合法占位）。"""
    scaffold: Dict[str, Any] = {
        "summary": "（规划阶段）",
        "limitations": "（规划阶段）",
        "overview": "（规划阶段）",
        "topics": list(batch_topics),
        "controversy_axes": [],
        "discussion_patterns": [],
        "notable_phenomena": [],
    }
    violations, _warnings = validate_synthesis(scaffold, profiles)
    return violations


def _run_topics_part(
    profiles: Sequence[Dict[str, Any]],
    brief: Dict[str, Any],
    *,
    prompts: Dict[str, str],
    llm_factory: LLMFactory,
    max_output_tokens: int,
    max_attempts: int,
    checkpoint: Optional[Checkpoint],
    per_batch: int = A2_TOPICS_PER_BATCH,
) -> Dict[str, Any]:
    """`topics` 那一路：先全局定题，再按实际议题数分批并发补详情。

    分批只削减**单次输出的议题数**；每一批仍然拿到全部 A1 画像。
    `merged_from` 由规划阶段决定，详情阶段写什么都由程序覆盖。
    """
    base = synthesis_prompt(prompts[PROMPT_A2], profiles, brief)
    errors: List[Dict[str, Any]] = []
    finishes: Dict[str, str] = {}

    # ── 阶段 1：全局议题规划 ──────────────────────────────────────────
    _emit(checkpoint, stage="a2", unit="synthesis:topics:plan", event="start")
    started = time.time()
    plan_prompt = base + _plan_block()
    plan, finish, plan_errors = _invoke_json(
        llm_factory,
        TEMP_A2,
        plan_prompt,
        max_tokens=max_output_tokens,
        max_attempts=max_attempts,
        require_complete=True,
    )
    errors.extend(plan_errors)
    finishes["topics:plan"] = finish
    plan_violations = _plan_violations(plan, profiles)
    if plan_violations and max_attempts > 1:
        # 与详情批次、patterns 路一致：语义违规**重跑一次**并把违规项回灌。
        # 只在结果确实更好时采纳，不盲目采信第二次。
        _emit(
            checkpoint,
            stage="a2",
            unit="synthesis:topics:plan",
            event="retry",
            violations=len(plan_violations),
        )
        retry_plan, retry_finish, retry_errors = _invoke_json(
            llm_factory,
            TEMP_A2,
            plan_prompt + _violation_block(plan_violations),
            max_tokens=max_output_tokens,
            max_attempts=1,
            require_complete=True,
        )
        errors.extend(retry_errors)
        finishes["topics:plan"] = retry_finish
        retry_violations = _plan_violations(retry_plan, profiles)
        if len(retry_violations) <= len(plan_violations):
            plan, finish, plan_violations = retry_plan, retry_finish, retry_violations
    if plan_violations:
        raise A2ValidationError(
            f"A2 的议题规划未通过校验（{len(plan_violations)} 项）",
            violations=plan_violations,
            raw=str(plan)[:ERROR_RAW_CHARS],
            finish_reason=finish,
        )
    plan_topics: List[Dict[str, Any]] = list(plan["topics"])
    batches = plan_batches(plan_topics, per_batch)
    _emit(
        checkpoint,
        stage="a2",
        unit="synthesis:topics:plan",
        event="ok",
        topics=len(plan_topics),
        batches=len(batches),
        finish_reason=finish,
        seconds=round(time.time() - started, 1),
    )

    # ── 阶段 2：详情分批并发 ──────────────────────────────────────────
    def run_batch(job: Tuple[int, List[int]]) -> Tuple[int, List[int], List[Dict[str, Any]]]:
        bi, indices = job
        unit = f"synthesis:topics:batch{bi}"
        prompt = base + _batch_block(plan_topics, indices)
        _emit(
            checkpoint,
            stage="a2",
            unit=unit,
            event="start",
            index=bi,
            total=len(batches),
            topics=len(indices),
        )
        started = time.time()
        payload, bfinish, berrors = _invoke_json(
            llm_factory,
            TEMP_A2,
            prompt,
            max_tokens=max_output_tokens,
            max_attempts=max_attempts,
            require_complete=True,
        )
        errors.extend(berrors)
        finishes[f"topics:batch{bi}"] = bfinish
        items, problems = _batch_topics(indices, plan_topics, payload)
        problems = problems + _batch_violations(items, profiles) if not problems else problems
        if problems and max_attempts > 1:
            _emit(checkpoint, stage="a2", unit=unit, event="retry", violations=len(problems))
            retry_payload, rfinish, rerrors = _invoke_json(
                llm_factory,
                TEMP_A2,
                prompt + _violation_block(problems),
                max_tokens=max_output_tokens,
                max_attempts=1,
                require_complete=True,
            )
            errors.extend(rerrors)
            finishes[f"topics:batch{bi}"] = rfinish
            retry_items, retry_problems = _batch_topics(indices, plan_topics, retry_payload)
            if not retry_problems:
                retry_problems = _batch_violations(retry_items, profiles)
            if len(retry_problems) <= len(problems):
                items, problems = retry_items, retry_problems
        if problems:
            raise A2ValidationError(
                f"A2 的 {unit} 未通过校验（{len(problems)} 项）",
                violations=problems,
                raw=str(payload)[:ERROR_RAW_CHARS],
                finish_reason=bfinish,
            )
        _emit(
            checkpoint,
            stage="a2",
            unit=unit,
            event="ok",
            index=bi,
            total=len(batches),
            topics=len(items),
            finish_reason=bfinish,
            seconds=round(time.time() - started, 1),
        )
        return bi, list(indices), items

    jobs = list(enumerate(batches, start=1))
    with ThreadPoolExecutor(max_workers=_workers(A2_BATCH_CONCURRENCY, len(jobs))) as pool:
        done = list(pool.map(run_batch, jobs))
    # 装箱是均衡分配，批内下标并不连续 ⇒ 必须按**全局下标**重排回规划顺序。
    by_index: Dict[int, Dict[str, Any]] = {}
    for _bi, indices, items in done:
        for idx, item in zip(indices, items):
            by_index[idx] = item
    topics: List[Dict[str, Any]] = [by_index[i] for i in range(len(plan_topics))]

    return {
        "part": "topics",
        "result": {
            "summary": plan.get("summary"),
            "overview": plan.get("overview"),
            "limitations": plan.get("limitations"),
            "topics": topics,
        },
        "finish": finishes.get("topics:plan", ""),
        "finishes": finishes,
        "errors": errors,
        "batches": batches,
    }


def run_a2(
    profiles: Sequence[Dict[str, Any]],
    brief: Dict[str, Any],
    *,
    prompts: Dict[str, str],
    llm_factory: LLMFactory,
    max_output_tokens: int = DEFAULT_A2_MAX_OUTPUT_TOKENS,
    max_attempts: int = MAX_ATTEMPTS,
    checkpoint: Optional[Checkpoint] = None,
) -> Dict[str, Any]:
    """跑 A2 跨篇综合（**两路并行**），返回已校验并补上程序统计的结果。

    每一路都拿到全部 A1 画像，只负责一部分输出字段，由本函数合并。
    任一路失败 ⇒ 整体失败，抛 :class:`A2ValidationError`（带 violations 与原始响应）。
    成功结果里额外含：`topic_stats`（程序计算）、`warnings`、`corrections`、
    `finish_reasons`、`max_output_tokens`。
    """
    if not profiles:
        raise A2ValidationError("没有可综合的 A1 画像", violations=["empty_profiles"])

    def run_part(part: str) -> Dict[str, Any]:
        common = {
            "prompts": prompts,
            "llm_factory": llm_factory,
            "max_output_tokens": max_output_tokens,
            "max_attempts": max_attempts,
            "checkpoint": checkpoint,
        }
        if part == "topics":
            return _run_topics_part(profiles, brief, **common)
        return _run_a2_part(part, profiles, brief, **common)

    parts = list(A2_PARTS)
    if len(parts) == 1:
        outcomes = [run_part(parts[0])]
    else:
        with ThreadPoolExecutor(max_workers=len(parts)) as pool:
            futures = [pool.submit(run_part, part) for part in parts]
            outcomes = [f.result() for f in futures]

    merged: Dict[str, Any] = {}
    finish_reasons: Dict[str, str] = {}
    errors: List[Dict[str, Any]] = []
    for outcome in outcomes:
        part = outcome["part"]
        finish_reasons[part] = outcome["finish"]
        finish_reasons.update(outcome.get("finishes") or {})
        errors.extend(outcome["errors"])
        payload = outcome["result"]
        for field in A2_PART_FIELDS[part]:
            if field in payload:
                merged[field] = payload[field]

    # 每路的字段都必须真的产出：`validate_synthesis` 只强制契约字段，
    # 空数组字段缺失（如争议轴）不会被它发现，所以在合并处逐个核对。
    missing = [
        f"{part}.{field}"
        for part in parts
        for field in A2_PART_FIELDS[part]
        if field not in merged
    ]
    violations, warnings = validate_synthesis(merged, profiles)
    if missing:
        violations = [f"A2 分路输出缺少字段：{', '.join(missing)}"] + violations
    if violations:
        raise A2ValidationError(
            f"A2 输出未通过校验（{len(violations)} 项）",
            violations=violations,
            raw=str(merged)[:ERROR_RAW_CHARS],
            finish_reason="; ".join(f"{k}={v}" for k, v in finish_reasons.items()),
        )
    corrections = _bind_anomaly_evidence(merged, profiles)

    out = dict(merged)
    out["topic_stats"] = topic_counts(out.get("topics") or [], profiles)
    out["warnings"] = warnings
    out["corrections"] = corrections
    out["finish_reasons"] = finish_reasons
    out["max_output_tokens"] = int(max_output_tokens)
    out["retry_errors"] = [
        {k: v for k, v in e.items() if k != "raw"} for e in errors
    ]
    return out


# ── 组合 ────────────────────────────────────────────────────────────────


def run_a_stages(
    corpus: InsightCorpus,
    brief: Dict[str, Any],
    *,
    prompts: Dict[str, str],
    llm_factory: LLMFactory,
    concurrency: int = 4,
    max_output_tokens: int = DEFAULT_A2_MAX_OUTPUT_TOKENS,
    checkpoint: Optional[Checkpoint] = None,
) -> Dict[str, Any]:
    """跑 A1 → A2，返回可直接写入 `a_layer.json` 的结构。

    A2 失败时**不丢 A1**：`a2` 为 `None`、`a2_error` 给出台账、`ok` 为 `False`。
    """
    a1 = run_a1(
        corpus,
        brief,
        prompts=prompts,
        llm_factory=llm_factory,
        concurrency=concurrency,
        checkpoint=checkpoint,
    )
    out: Dict[str, Any] = {
        "a1": a1,
        "a2": None,
        "a2_error": None,
        "ok": False,
        "coverage": {
            "run_id": corpus.run_id,
            "notes": len(a1["profiles"]),
            "notes_failed": len(a1["failed"]),
            "comments": sum(int(p.get("comment_count") or 0) for p in a1["profiles"]),
            "dropped_notes": len(corpus.dropped),
            "dropped_comments": corpus.dropped_comments,
        },
    }
    if not a1["profiles"]:
        out["a2_error"] = {"message": "A1 无成功结果，A2 未执行", "violations": []}
        return out

    _emit(
        checkpoint,
        stage="a2",
        unit="synthesis",
        event="start",
        profiles=len(a1["profiles"]),
        parts=list(A2_PARTS),
        max_output_tokens=int(max_output_tokens),
    )
    started = time.time()
    try:
        out["a2"] = run_a2(
            a1["profiles"],
            brief,
            prompts=prompts,
            llm_factory=llm_factory,
            max_output_tokens=max_output_tokens,
            checkpoint=checkpoint,
        )
    except A2ValidationError as exc:
        out["a2_error"] = exc.detail()
        _emit(
            checkpoint,
            stage="a2",
            unit="synthesis",
            event="error",
            error=str(exc),
            seconds=round(time.time() - started, 1),
        )
        return out
    except Exception as exc:  # noqa: BLE001 - 如实记录，不伪装成功
        out["a2_error"] = {"message": f"{type(exc).__name__}: {str(exc)[:300]}", "violations": []}
        _emit(
            checkpoint,
            stage="a2",
            unit="synthesis",
            event="error",
            error=str(exc),
            seconds=round(time.time() - started, 1),
        )
        return out

    out["ok"] = True
    _emit(
        checkpoint,
        stage="a2",
        unit="synthesis",
        event="ok",
        topics=len(out["a2"].get("topics") or []),
        seconds=round(time.time() - started, 1),
    )
    return out

__all__ = [
    "A1_BODY_MAX_CHARS",
    "A2ValidationError",
    "A2_PARTS",
    "A2_PART_FIELDS",
    "DEFAULT_A2_MAX_OUTPUT_TOKENS",
    "PROMPT_A1",
    "PROMPT_A2",
    "allowed_evidence",
    "note_prompt",
    "parse_coord",
    "profiles_block",
    "run_a1",
    "run_a2",
    "run_a_stages",
    "synthesis_prompt",
    "topic_counts",
    "validate_profile",
    "validate_synthesis",
]
