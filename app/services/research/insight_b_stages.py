"""B 层的三阶段整理：同篇整理（Stage 1）→ 跨篇关联（Stage 2）→ 上下文补充（Stage 3）。

## 定位

旧 B 的综合阶段（`insight_pipeline.synthesize_insights`）只做一次跨记录综合，
没有「同篇整理 / 跨篇关联 / 回头核实」的分层。本模块接手这一段：

    extract_leaf_records()  →  Stage 1  →  Stage 2  →  Stage 3  →  撤回台账

## 三阶段各自做什么

| 阶段 | 输入 | 产出 |
|---|---|---|
| Stage 1 | 原始提取记录（按篇） | 篇内洞察 + `needs_context` |
| Stage 2 | Stage 1 的篇内洞察 | 组内跨篇 + 跨组关联 + 审计 |
| Stage 3 | Stage 1 的 `needs_context` | 核实结论（维持/修正/撤回/仍无法判断） |

## 程序负责的事（不由模型决定）

- `insight_id` 的生成与唯一性
- 覆盖率与归宿校验、无效条目作废、漏项兜底
- `evidence` 坐标的反查展开（模型只给整数 `record_id`）
- `fetched`（是否真取到原文）的判定
- 撤回在洞察与跨篇结论之间的传播（`insight_withdrawal_ledger`）

⚠️ 本模块不读写文件、不落盘：由调用方决定缓存与输出位置。
"""

from __future__ import annotations

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from app.services.research.insight_corpus import InsightCorpus
from app.services.research.insight_withdrawal_ledger import (
    ACTIVE,
    PARTIAL,
    REVISED,
    WITHDRAWN,
    apply_withdrawals,
    source_key,
)

LLMFactory = Callable[[float], Any]
#: 检查点回调。每个工作单元（一篇笔记 / 一个分组 / 跨组 / Stage 3）开始、成功、
#: 失败各发一次事件；默认不传时为 no-op，不影响生产链路。
Checkpoint = Callable[[Dict[str, Any]], None]

#: 进度日志的标签。长任务里没有进度输出，就只能靠猜是否卡住。
logger = logging.getLogger(__name__)


def _emit(checkpoint: Optional[Checkpoint], **event: Any) -> None:
    """发一个检查点事件。回调自身出错不得影响主流程。"""
    if checkpoint is None:
        return
    payload = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **event}
    try:
        checkpoint(payload)
    except Exception:  # noqa: BLE001 - 记录进度不能成为新的失败源
        logger.warning("检查点回调失败：%s", event.get("stage"), exc_info=True)


def _workers(concurrency: int, job_count: int) -> int:
    """并发度：至少 1，不超过作业数。1 表示串行。"""
    return max(1, min(int(concurrency or 1), max(1, job_count)))

#: 单个局部组允许的洞察数上限。实测 71–82 条（约 1.4–1.7 万字符）稳定可用；
#: 225 条一次调用不可用，因此按 85 分箱。
MAX_INSIGHTS_PER_GROUP = 85
#: 跨组阶段给独立洞察的摘要长度上限（字符）。只压缩长度，不改语义。
SUMMARY_CHARS = 60
#: 各阶段温度。只有跨组经过温度对照（0 明显更稳定），其余沿用实验参数。
TEMP_STAGE1 = 0.2
TEMP_STAGE2_LOCAL = 0.2
TEMP_STAGE2_CROSS = 0.0
TEMP_STAGE3 = 0.2
#: 纠正重试时回灌给模型的畸形输出长度上限（字符），避免 prompt 无限膨胀。
CORRECTION_RAW_CHARS = 6000
#: 失败事件里保留的原始响应长度上限（字符）。够看清坏在哪，又不至于撑爆检查点文件。
ERROR_RAW_CHARS = 2000
#: 本地 JSON 修复的最大轮数。每轮只处理解析器指出的一个语法问题。
MAX_JSON_REPAIRS = 20

PROMPT_STAGE1 = "insight_user_insight_stage1_prompt.txt"
PROMPT_STAGE1_BACKFILL = "insight_user_insight_stage1_backfill_prompt.txt"
PROMPT_STAGE2 = "insight_user_insight_stage2_prompt.txt"
PROMPT_STAGE2_CROSS = "insight_user_insight_stage2_crossgroup_prompt.txt"
PROMPT_STAGE3 = "insight_user_insight_stage3_prompt.txt"


class StageError(RuntimeError):
    """阶段内不可恢复的错误（结构不变量被破坏、模型输出无法解析等）。"""


# ── 通用工具 ─────────────────────────────────────────────────────────────


class JsonParseError(StageError):
    """模型输出不是合法 JSON。

    保留原始文本与底层解析异常：纠正重试要用它们回灌错误，
    落盘后也便于追溯「模型当时到底返回了什么」。
    """

    def __init__(self, message: str, *, raw: str, error: Optional[Exception] = None):
        super().__init__(message)
        self.raw = raw
        self.error = error


def repair_json_syntax(text: str) -> Optional[Dict[str, Any]]:
    """只修能安全判定的语法问题，修不好返回 None。

    依据解析器报错位置做最小改动：缺逗号就补逗号，多余尾逗号就删掉。
    每轮都必须缩小问题，最多 `MAX_JSON_REPAIRS` 轮；最终必须真正解析成功才接受。
    """
    fixed = text
    for _ in range(MAX_JSON_REPAIRS):
        try:
            parsed = json.loads(fixed)
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError as exc:
            pos = exc.pos
            msg = exc.msg
            prev = fixed[:pos].rstrip()
            if msg.startswith("Expecting ',' delimiter"):
                fixed = fixed[:pos] + "," + fixed[pos:]
            elif prev.endswith(","):
                # 尾逗号：解析器在这里期望新的键或值，却只看到逗号。
                fixed = prev[:-1] + fixed[pos:]
            else:
                return None  # 不能安全修复（未闭合字符串、非法转义等）
    return None


def parse_json(raw: str) -> Dict[str, Any]:
    """剥掉 Markdown 代码围栏后解析 JSON 对象；简单语法问题先本地修复。"""
    cleaned = re.sub(r"^```(?:json)?|```$", "", str(raw).strip(), flags=re.MULTILINE).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end < 0:
        raise JsonParseError(f"模型输出中没有 JSON：{str(raw)[:200]}", raw=str(raw))
    body = cleaned[start : end + 1]
    try:
        parsed: Any = json.loads(body)
    except json.JSONDecodeError as exc:
        parsed = repair_json_syntax(body)
        if parsed is None:
            raise JsonParseError(f"JSON 解析失败：{exc}", raw=str(raw), error=exc) from exc
    if not isinstance(parsed, dict):
        raise StageError(f"模型输出不是对象：{str(raw)[:200]}")
    return parsed


#: 正常的结束原因。其它值（尤其 `length`）一律视为输出不完整。
OK_FINISH = {"stop", ""}


def json_complete(text: str) -> bool:
    """粗略但可靠的**结构完整性**判断：字符串闭合、括号配对。

    ⚠️ 为什么不能只看 `finish_reason`：实测（A2，2026-12-15）服务端在总 token
    上限处截断时仍返回 `finish_reason='stop'`，输出却是半截字符串
    （`{` 50 个对 `}` 48 个）。只看结束原因会把截断结果当成功，
    然后在解析阶段才莫名其妙地失败。
    """
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not in_string


def invoke_json(
    llm_factory: LLMFactory,
    temperature: float,
    prompt: str,
    *,
    max_tokens: Optional[int] = None,
) -> Dict[str, Any]:
    """调用模型并解析 JSON。异常向上抛出，由调用方决定是否重试。

    ⚠️ **完整性检查**（结束原因 + 结构闭合）在解析之前：
    不完整的输出抛 :class:`JsonParseError`（带原始文本），
    由既有的纠正重试路径处理，而不是把半截 JSON 当成功。

    `max_tokens` 缺省 ⇒ 用 `settings.insight_b_max_output_tokens`（不引入新的全局数值，
    仍由配置集中管理）。显式传入时以传入值为准。
    """
    if max_tokens is None:
        from app.core.config import settings

        max_tokens = int(getattr(settings, "insight_b_max_output_tokens", 0) or 0) or None
    llm = llm_factory(temperature)
    resp = llm.invoke(prompt, max_tokens=int(max_tokens)) if max_tokens else llm.invoke(prompt)
    content = resp.content if hasattr(resp, "content") else str(resp)
    text = str(content)
    meta = getattr(resp, "response_metadata", None) or {}
    finish = str(meta.get("finish_reason") or "")
    if finish not in OK_FINISH:
        raise JsonParseError(
            f"模型输出未正常结束：finish_reason={finish!r}（输出不完整）", raw=text
        )
    if not json_complete(text):
        raise JsonParseError("模型输出被截断（JSON 结构不完整：括号或字符串未闭合）", raw=text)
    return parse_json(text)


def brief_fields(brief: Dict[str, Any]) -> Dict[str, str]:
    """研究简报里进入 Prompt 的固定字段。缺失一律给空串，不编造。"""
    return {
        "subject": str(brief.get("subject") or ""),
        "task_goal": str(brief.get("task_goal") or ""),
        "content_angle": str(brief.get("content_angle") or ""),
    }


def auto_groups(
    insights: Sequence[dict], max_per_group: int = MAX_INSIGHTS_PER_GROUP
) -> List[List[str]]:
    """按笔记均衡装箱：不拆分单篇笔记，各组规模尽量接近。

    组数 = ⌈总洞察数 / 上限⌉；单篇超过上限时它自己成一组（因此实际组数可能更多）。
    返回每组包含的 note_id 前 8 位，按负载从大到小排序。
    """
    per_note: Dict[str, int] = {}
    for i in insights:
        stem = str(i.get("note_id") or "")[:8]
        per_note[stem] = per_note.get(stem, 0) + 1

    order = sorted(per_note, key=lambda n: (-per_note[n], n))
    total = sum(per_note.values())
    n_groups = max(1, -(-total // max_per_group))

    bins: List[List[str]] = [[] for _ in range(n_groups)]
    loads = [0] * n_groups
    for note in order:
        if per_note[note] > max_per_group:
            bins.append([note])
            loads.append(per_note[note])
            continue
        k = min(range(len(bins)), key=lambda j: (loads[j], j))
        bins[k].append(note)
        loads[k] += per_note[note]

    bins = [sorted(b) for b in bins if b]
    return sorted(bins, key=lambda b: -sum(per_note[n] for n in b))


# ── Stage 1：同篇整理 ────────────────────────────────────────────────────


def records_block(records: Sequence[Any], ids: Sequence[int]) -> str:
    """把记录渲染成 Prompt 行。`[record_id]` 是**全局下标**，模型只能引用它。

    `records` 是 `InsightRecord`：它的证据是**篇内位置索引**（`source_indices`），
    笔记由记录自身的 `note_id` 决定。
    """
    lines = []
    for i in ids:
        r = records[i]
        evidence = ", ".join(f"{r.note_id[:8]}#{idx}" for idx in r.source_indices)
        lines.append(
            f"[{i}] {r.label} | {r.observation}"
            f" | 支持数: {r.support_count} | 证据: {evidence}"
        )
    return "\n".join(lines)


def validate_stage1(result: dict, ids: Sequence[int]) -> List[str]:
    """完整性不变量：每条记录必须有归宿，且只能引用本次输入的 record_id。"""
    problems: List[str] = []
    if result.get("note_id") is None:
        problems.append("缺少 note_id")

    assigned: List[int] = []
    for k, ins in enumerate(result.get("insights") or [], start=1):
        srids = ins.get("source_record_ids") or []
        if not srids:
            problems.append(f"insights[{k}] 没有 source_record_ids")
        for rid in srids:
            if not isinstance(rid, int) or rid not in ids:
                problems.append(f"insights[{k}] 引用了不在本次输入的 record_id: {rid!r}")
            else:
                assigned.append(rid)
        for key in ("title", "content"):
            if not str(ins.get(key) or "").strip():
                problems.append(f"insights[{k}] 缺少 {key}")
        if "tensions" not in ins:
            problems.append(f"insights[{k}] 缺少 tensions 字段（可为空字符串）")

    unassigned = [u.get("record_id") for u in result.get("unassigned") or []]
    for rid in unassigned:
        if rid not in ids:
            problems.append(f"unassigned 引用了不在本次输入的 record_id: {rid!r}")
        u = next((x for x in result.get("unassigned") or [] if x.get("record_id") == rid), {})
        if not str(u.get("reason") or "").strip():
            problems.append(f"unassigned[{rid}] 缺少 reason")

    covered = set(assigned) | set(unassigned)
    missing = sorted(set(ids) - covered)
    if missing:
        problems.append(f"未被覆盖的记录 {len(missing)} 条: {missing[:20]}")
    extra = sorted(covered - set(ids))
    if extra:
        problems.append(f"多出的记录: {extra}")
    return problems


def repair_stage1(result: dict, ids: Sequence[int]) -> List[str]:
    """程序兜底：模型漏掉的记录补进 unassigned，不让它在后续阶段消失。"""
    assigned: set = set()
    for ins in result.get("insights") or []:
        for rid in ins.get("source_record_ids") or []:
            if isinstance(rid, int):
                assigned.add(rid)
    unassigned = list(result.get("unassigned") or [])
    seen = {u.get("record_id") for u in unassigned}
    missing = [i for i in ids if i not in assigned and i not in seen]
    for rid in missing:
        unassigned.append({"record_id": rid, "reason": "程序兜底：模型未给出归宿"})
    result["unassigned"] = unassigned
    return [f"兜底补齐 {len(missing)} 条记录：{missing}"] if missing else []


def run_stage1(
    records: Sequence[Any],
    corpus: InsightCorpus,
    brief: Dict[str, Any],
    *,
    prompts: Dict[str, str],
    llm_factory: LLMFactory,
    temperature: float = TEMP_STAGE1,
    max_attempts: int = 2,
    checkpoint: Optional[Checkpoint] = None,
    concurrency: int = 1,
) -> Dict[str, Any]:
    """按篇整理原始记录，产出篇内洞察；缺记录时执行**一次**定向补漏。

    `records` 是 `extract_leaf_records()` 的原始提取记录（有序，下标即 record_id）。
    """
    per_note: Dict[str, List[int]] = {}
    for i, r in enumerate(records):
        per_note.setdefault(r.note_id, []).append(i)

    notes_out: List[Dict[str, Any]] = []
    fields = brief_fields(brief)
    jobs = [(idx, note) for idx, note in enumerate(corpus.notes, start=1) if per_note.get(note.note_id)]
    total_notes = len(jobs)
    logger.info("Stage 1 开始：%d 篇笔记", total_notes)

    def run_one(job: Tuple[int, Any]) -> Tuple[int, Dict[str, Any]]:
        """跑一篇笔记：调用 → 校验 → 修复 →（必要时）一次定向补漏。"""
        idx, note = job
        ids = sorted(per_note.get(note.note_id, []))
        prompt = prompts[PROMPT_STAGE1].format(
            **fields,
            note_id=note.note_id,
            note_title=note.title or "（无标题）",
            note_body=note.body or "（未采集正文）",
            records_block=records_block(records, ids),
        )
        retry_errors: List[Dict[str, Any]] = []
        _emit(
            checkpoint,
            stage="stage1",
            unit=f"note:{note.note_id}",
            index=idx,
            total=total_notes,
            event="start",
            records=len(ids),
        )
        started = time.time()
        try:
            result = _invoke_with_attempts(
                llm_factory, temperature, prompt, max_attempts, errors=retry_errors
            )
        except Exception as exc:
            _emit(
                checkpoint,
                stage="stage1",
                unit=f"note:{note.note_id}",
                index=idx,
                total=total_notes,
                event="error",
                error=f"{type(exc).__name__}: {exc}",
                seconds=round(time.time() - started, 1),
                attempts=_error_detail(getattr(exc, "errors", []) or retry_errors),
            )
            raise
        result["note_id"] = note.note_id
        problems = validate_stage1(result, ids)
        repair_stage1(result, ids)

        # 一次定向补漏：只发缺失记录；再缺的由程序兜底，不再重试。
        missing = _missing_ids(result, ids)
        if missing:
            prompt = prompts[PROMPT_STAGE1_BACKFILL].format(
                **fields,
                note_id=note.note_id,
                note_title=note.title or "（无标题）",
                existing_block=_existing_block(result),
                missing_block=records_block(records, missing),
            )
            extra = _invoke_with_attempts(llm_factory, temperature, prompt, max_attempts)
            _merge_backfill(result, extra, ids)
            repair_stage1(result, ids)

        logger.info(
            "Stage 1 [%d/%d] %s 完成：洞察 %d 条，未归入 %d 条%s",
            idx,
            total_notes,
            note.note_id[:8],
            len(result.get("insights") or []),
            len(result.get("unassigned") or []),
            f"，重试 {len(retry_errors)} 次" if retry_errors else "",
        )
        _emit(
            checkpoint,
            stage="stage1",
            unit=f"note:{note.note_id}",
            index=idx,
            total=total_notes,
            event="ok",
            insights=len(result.get("insights") or []),
            unassigned=len(result.get("unassigned") or []),
            retries=len(retry_errors),
            seconds=round(time.time() - started, 1),
        )
        return idx, {
            "note_id": note.note_id,
            "insights": result.get("insights") or [],
            "unassigned": result.get("unassigned") or [],
            "problems_before_repair": problems,
            "retry_errors": retry_errors,
        }

    # 并发只并行「调用模型」，结果按作业原顺序组装：产出与并发度无关。
    with ThreadPoolExecutor(max_workers=_workers(concurrency, len(jobs))) as pool:
        done = list(pool.map(run_one, jobs))
    notes_out = [out for _idx, out in sorted(done, key=lambda x: x[0])]

    return {"notes": notes_out, "record_count": len(records)}


def _correction_block(err: JsonParseError) -> str:
    """把上一次的错误与畸形输出回灌给模型，要求整段重写。"""
    raw = err.raw or ""
    snippet = raw if len(raw) <= CORRECTION_RAW_CHARS else raw[:CORRECTION_RAW_CHARS] + "\n…（已截断）"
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


def _error_detail(errors: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把重试记录压成可落盘的紧凑形式（保留原始响应的前段）。"""
    out: List[Dict[str, Any]] = []
    for e in errors:
        item = {k: v for k, v in e.items() if k != "raw"}
        raw = e.get("raw")
        if raw:
            item["raw_chars"] = len(raw)
            item["raw_head"] = raw[:ERROR_RAW_CHARS]
        out.append(item)
    return out


def _invoke_with_attempts(
    llm_factory: LLMFactory,
    temperature: float,
    prompt: str,
    max_attempts: int,
    *,
    errors: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """失败时用错误信息做**有限次**纠正重试，不无限循环。

    - JSON 解析失败：回灌错误与上一次输出，要求整段重写。
    - 其它错误（网络、超时等）：原样重试。
    `errors` 若给出，会按次记录失败原因与原始响应，供调用方落盘追溯。
    """
    last: Optional[Exception] = None
    current = prompt
    attempts: List[Dict[str, Any]] = []
    for _ in range(max(1, max_attempts)):
        try:
            return invoke_json(llm_factory, temperature, current)
        except JsonParseError as exc:
            last = exc
            attempts.append({"type": "json_parse", "error": str(exc), "raw": exc.raw})
            if errors is not None:
                errors.append(attempts[-1])
            current = prompt + _correction_block(exc)
        except Exception as exc:  # noqa: BLE001 - 非解析错误原样重试
            last = exc
            attempts.append({"type": type(exc).__name__, "error": str(exc)})
            if errors is not None:
                errors.append(attempts[-1])
            current = prompt
    raise StageAttemptError(
        f"模型调用失败：{type(last).__name__}: {last}", attempts
    ) from last


class StageAttemptError(StageError):
    """重试耗尽后的失败，携带每次失败的记录（含原始响应）。"""

    def __init__(self, message: str, errors: Sequence[Dict[str, Any]]):
        super().__init__(message)
        self.errors = list(errors)


def _missing_ids(result: dict, ids: Sequence[int]) -> List[int]:
    covered: set = set()
    for ins in result.get("insights") or []:
        covered.update(r for r in ins.get("source_record_ids") or [] if isinstance(r, int))
    covered.update(u.get("record_id") for u in result.get("unassigned") or [])
    return [i for i in ids if i not in covered]


def _existing_block(result: dict) -> str:
    lines = []
    for ins in result.get("insights") or []:
        lines.append(f"- {ins.get('title')}：{ins.get('content')}")
    for u in result.get("unassigned") or []:
        lines.append(f"- （未归入）record {u.get('record_id')}：{u.get('reason')}")
    return "\n".join(lines) or "（无）"


def _merge_backfill(result: dict, extra: dict, ids: Sequence[int]) -> None:
    """把补漏调用的结果并回主结果。只接受本次缺失的 record_id。"""
    allowed = set(_missing_ids(result, ids))
    result.setdefault("insights", []).extend(
        ins
        for ins in extra.get("insights") or []
        if any(r in allowed for r in ins.get("source_record_ids") or [] if isinstance(r, int))
    )
    seen = {u.get("record_id") for u in result.get("unassigned") or []}
    for u in extra.get("unassigned") or []:
        rid = u.get("record_id")
        if rid in allowed and rid not in seen:
            result["unassigned"].append(u)
            seen.add(rid)


# ── Stage 2：跨篇关联 ────────────────────────────────────────────────────


def flatten_stage1(stage1: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把 Stage 1 的按篇结果摊平成带 `insight_id` 的洞察列表。

    `insight_id` = `{note_id 前 8 位}-i{篇内序号}`：稳定、可读、可回溯到篇。
    """
    out: List[Dict[str, Any]] = []
    for note in stage1.get("notes") or []:
        stem = str(note.get("note_id") or "")[:8]
        for k, ins in enumerate(note.get("insights") or [], start=1):
            out.append(
                {
                    "insight_id": f"{stem}-i{k}",
                    "note_id": note.get("note_id") or "",
                    "title": ins.get("title") or "",
                    "content": ins.get("content") or "",
                    "tensions": ins.get("tensions") or "",
                    "source_record_ids": ins.get("source_record_ids") or [],
                    "needs_context": ins.get("needs_context") or [],
                }
            )
    return out


def expand_evidence(insights: Sequence[dict], records: Sequence[Any]) -> None:
    """就地展开 `evidence`：由 `source_record_ids` 反查原始坐标。

    ⚠️ 坐标**不由模型填写**：模型只给整数下标，展开在程序侧完成 ⇒ 结构上无法编造。
    """
    for ins in insights:
        refs: List[Dict[str, Any]] = []
        for rid in ins.get("source_record_ids") or []:
            if isinstance(rid, int) and 0 <= rid < len(records):
                rec = records[rid]
                refs.extend({"note_id": rec.note_id, "index": idx} for idx in rec.source_indices)
        seen, uniq = set(), []
        for e in refs:
            key = (e["note_id"], e["index"])
            if key not in seen:
                seen.add(key)
                uniq.append(e)
        ins["evidence"] = uniq


def insights_block(insights: Sequence[dict]) -> str:
    parts = []
    for i in insights:
        lines = [
            f"### {i['insight_id']} （note_id={i['note_id']}）",
            f"标题：{i['title']}",
            f"正文：{i['content']}",
        ]
        if i["tensions"]:
            lines.append(f"差异：{i['tensions']}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def validate_local(result: dict, insights: Sequence[dict]) -> List[str]:
    """组内跨篇的结构校验：来源必须真实、跨篇必须跨笔记、每条洞察必须有归宿。"""
    problems: List[str] = []
    known = {i["insight_id"]: i for i in insights}

    used: List[str] = []
    for k, ci in enumerate(result.get("cross_insights") or [], start=1):
        for key in ("title", "content", "shared_ground", "differences"):
            if not str(ci.get(key) or "").strip():
                problems.append(f"cross_insights[{k}] 缺少 {key}")
        srcs = ci.get("source_insights") or []
        if len(srcs) < 2:
            problems.append(f"cross_insights[{k}] 来源少于 2 条（不是跨篇）")
        notes = set()
        for s in srcs:
            sid = s.get("insight_id")
            if sid not in known:
                problems.append(f"cross_insights[{k}] 引用了不存在的 insight_id: {sid!r}")
                continue
            used.append(sid)
            notes.add(known[sid]["note_id"])
            if s.get("note_id") and s["note_id"] != known[sid]["note_id"]:
                problems.append(f"cross_insights[{k}] {sid} 的 note_id 与阶段 1 不符")
        if len(notes) < 2:
            problems.append(f"cross_insights[{k}] 只涉及 {len(notes)} 篇笔记（同一篇内不算跨篇）")

    for k, st in enumerate(result.get("standalone_insights") or [], start=1):
        sid = st.get("insight_id")
        if sid not in known:
            problems.append(f"standalone_insights[{k}] 引用了不存在的 insight_id: {sid!r}")
            continue
        used.append(sid)
        if not str(st.get("reason") or "").strip():
            problems.append(f"standalone_insights[{k}] 缺少 reason")

    missing = sorted(set(known) - set(used))
    if missing:
        problems.append(f"未被任何类别覆盖的洞察 {len(missing)} 条: {missing[:15]}")
    return problems


def repair_local(result: dict, insights: Sequence[dict]) -> List[str]:
    """作废来源不足 2 篇的跨篇条目，并把其来源恢复为独立归宿。

    程序只纠正结构与归宿，**不替模型重做语义判断**：被作废的合并结论不保留。
    """
    known = {i["insight_id"]: i for i in insights}
    kept: List[dict] = []
    dropped: List[dict] = []
    for ci in result.get("cross_insights") or []:
        notes = {
            known[s["insight_id"]]["note_id"]
            for s in ci.get("source_insights") or []
            if s.get("insight_id") in known
        }
        (kept if len(notes) >= 2 else dropped).append(ci)

    still_cross = {s.get("insight_id") for ci in kept for s in ci.get("source_insights") or []}
    standalone = list(result.get("standalone_insights") or [])
    already = {st.get("insight_id") for st in standalone}

    restored: List[str] = []
    for ci in dropped:
        for s in ci.get("source_insights") or []:
            sid = s.get("insight_id")
            if sid in known and sid not in still_cross and sid not in already:
                standalone.append(
                    {
                        "insight_id": sid,
                        "note_id": known[sid]["note_id"],
                        "reason": "程序恢复：原跨篇条目来源不足 2 篇，已作废",
                    }
                )
                already.add(sid)
                restored.append(sid)

    missing = sorted(set(known) - still_cross - already)
    for sid in missing:
        standalone.append(
            {"insight_id": sid, "note_id": known[sid]["note_id"],
             "reason": "程序兜底：模型未给出归宿"}
        )

    result["cross_insights"] = kept
    result["standalone_insights"] = standalone
    result["_dropped_cross"] = [
        {"title": ci.get("title"), "reason": "来源不足 2 篇笔记"} for ci in dropped
    ]
    return [
        f"作废 {len(dropped)} 条无效跨篇条目，恢复 {len(restored)} 条洞察为独立",
        f"兜底补齐 {len(missing)} 条模型漏掉的洞察：{missing}",
    ]


def summary_chars(title: str, content: str, limit: int = SUMMARY_CHARS) -> str:
    """确定性截取：标题 + 正文首段，压缩长度但**不改语义**。"""
    text = f"{title}：{content}" if title else content
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def build_cross_prompt(
    local_results: Sequence[dict],
    all_known: Dict[str, dict],
    brief: Dict[str, Any],
    template: str,
) -> str:
    """构造跨组 Prompt 的甲、乙两块。每行都带 `组N` 标签。

    ⚠️ 没有组标签时，模型看不出哪些来源真的跨组，只会把局部结论重述一遍。
    组号来自**实际分组**（`local_results` 的顺序），不是预估组数。
    """
    note_group = {
        note[:8]: gi
        for gi, lr in enumerate(local_results, start=1)
        for note in lr["group"]
    }
    covered: set = set()
    cross_lines: List[str] = []
    for gi, lr in enumerate(local_results, start=1):
        for ci in lr["result"].get("cross_insights") or []:
            ids = [s["insight_id"] for s in ci.get("source_insights") or []]
            covered.update(ids)
            cross_lines.append(
                f"- [组{gi}] {ci['title']}\n  共同点：{ci['shared_ground']}\n"
                f"  差异：{ci['differences']}\n  来源：{', '.join(ids)}"
            )

    standalone_lines: List[str] = []
    seen: set = set()
    for lr in local_results:
        for st in lr["result"].get("standalone_insights") or []:
            sid = st["insight_id"]
            if sid in covered or sid in seen:
                continue
            seen.add(sid)
            v = all_known.get(sid, {})
            stem = str(v.get("note_id") or "")[:8]
            if stem not in note_group:
                # 组标签错会直接误导模型做「跨组」判断，宁可报错也不静默写组0。
                raise StageError(f"{sid} 的 note_id={v.get('note_id', '')} 不属于任何分组")
            standalone_lines.append(
                f"- {sid} （note_id={v.get('note_id', '')}，组{note_group[stem]}）"
                f"{summary_chars(v.get('title', ''), v.get('content', ''))}"
            )

    return template.format(
        group_count=len(local_results),
        **brief_fields(brief),
        cross_block="\n".join(cross_lines) or "（无）",
        standalone_block="\n".join(standalone_lines) or "（无）",
    )


def audit_crossgroup(
    cg: dict, local_results: Sequence[dict], all_known: Dict[str, dict], groups: Sequence[Sequence[str]]
) -> Dict[str, Any]:
    """跨组结果的结构与归宿校验（只做程序能确定的事）。

    ⚠️ 不替模型做语义判断，也不猜测错误的 insight_id 本来想指哪一条。
    """
    gmap = {n: gi for gi, g in enumerate(groups, start=1) for n in g}
    cannot_judge_ids = {c.get("insight_id") for c in cg.get("cannot_judge") or []}

    local_cross_ids: set = set()
    local_standalone_ids: set = set()
    for lr in local_results:
        for ci in lr["result"].get("cross_insights") or []:
            local_cross_ids.update(
                s["insight_id"] for s in ci.get("source_insights") or []
                if s.get("insight_id") in all_known
            )
        for st in lr["result"].get("standalone_insights") or []:
            if st.get("insight_id") in all_known:
                local_standalone_ids.add(st["insight_id"])

    valid: List[dict] = []
    invalid: List[dict] = []
    for ci in cg.get("cross_group") or []:
        ids = ci.get("source_insight_ids") or []
        unknown = [i for i in ids if i not in all_known]
        known_ids = [i for i in ids if i in all_known]
        gs = {gmap.get(str(all_known[i]["note_id"])[:8]) for i in known_ids}
        reason = None
        conflicted = [i for i in known_ids if i in cannot_judge_ids]
        if unknown:
            reason = f"引用不存在的 insight_id：{unknown}（不自动替换）"
        elif conflicted:
            reason = f"引用了模型自己声明无法判断的洞察：{conflicted}"
        elif len(known_ids) < 2:
            reason = "有效来源少于 2 条"
        elif len(gs) < 2:
            reason = "来源只涉及一个分组，不是跨组关联"
        if reason:
            invalid.append({"title": ci.get("title"), "reason": reason, "source_insight_ids": ids})
        else:
            valid.append(ci)

    still_cross = {i for ci in valid for i in ci["source_insight_ids"]}
    standalone = list(cg.get("standalone") or [])
    already = {s.get("insight_id") for s in standalone}
    already |= local_cross_ids | local_standalone_ids
    already |= {c.get("insight_id") for c in cg.get("cannot_judge") or []}

    for sid in sorted(local_standalone_ids - still_cross):
        if any(s.get("insight_id") == sid for s in standalone):
            continue
        standalone.append({"insight_id": sid, "reason": "局部阶段判定独立，跨组未引用"})

    for ci in invalid:
        for sid in ci["source_insight_ids"]:
            if sid not in all_known or sid in still_cross or sid in already:
                continue
            standalone.append({"insight_id": sid, "reason": "程序恢复：所在跨组条目被判定无效"})
            already.add(sid)

    covered = set(still_cross) | local_cross_ids | local_standalone_ids
    covered |= {s.get("insight_id") for s in standalone}
    covered |= {c.get("insight_id") for c in cg.get("cannot_judge") or []}
    missing = sorted(set(all_known) - covered)
    for sid in missing:
        standalone.append({"insight_id": sid, "reason": "程序恢复：模型未给出归宿"})

    duplicated = sorted(still_cross & {s.get("insight_id") for s in standalone})
    if duplicated:
        standalone = [s for s in standalone if s.get("insight_id") not in still_cross]

    return {
        "valid_cross_group": valid,
        "invalid_cross_group": invalid,
        "standalone": standalone,
        "coverage": f"{len(covered & set(all_known))}/{len(all_known)}",
        "fabricated_ids": sorted(
            {i for ci in invalid for i in ci["source_insight_ids"] if i not in all_known}
        ),
        "duplicated": duplicated,
        "missing": missing,
    }


def run_stage2(
    insights: Sequence[dict],
    brief: Dict[str, Any],
    *,
    prompts: Dict[str, str],
    llm_factory: LLMFactory,
    max_per_group: int = MAX_INSIGHTS_PER_GROUP,
    max_attempts: int = 2,
    checkpoint: Optional[Checkpoint] = None,
    concurrency: int = 1,
) -> Dict[str, Any]:
    """先分组做组内跨篇，再做跨组整合，最后审计。只有一组时跳过跨组调用。"""
    groups = auto_groups(insights, max_per_group)
    by_note: Dict[str, List[dict]] = {}
    for i in insights:
        by_note.setdefault(str(i["note_id"])[:8], []).append(i)
    all_known = {i["insight_id"]: i for i in insights}
    fields = brief_fields(brief)

    local_results: List[dict] = []
    logger.info("Stage 2 开始：%d 组，共 %d 条洞察", len(groups), len(insights))

    def run_group(job: Tuple[int, List[str]]) -> Tuple[int, dict]:
        """跑一个分组的组内跨篇。组与组之间互不依赖。"""
        gi, group = job
        members = [i for n in group for i in by_note.get(n, [])]
        prompt = prompts[PROMPT_STAGE2].format(
            **fields,
            note_count=len(group),
            insights_block=insights_block(members),
        )
        errors: List[Dict[str, Any]] = []
        started = time.time()
        _emit(
            checkpoint,
            stage="stage2_local",
            unit=f"group:{gi}",
            index=gi,
            total=len(groups),
            event="start",
            notes=len(group),
            insights=len(members),
        )
        try:
            result = _invoke_with_attempts(
                llm_factory, TEMP_STAGE2_LOCAL, prompt, max_attempts, errors=errors
            )
        except Exception as exc:
            _emit(
                checkpoint,
                stage="stage2_local",
                unit=f"group:{gi}",
                index=gi,
                total=len(groups),
                event="error",
                error=f"{type(exc).__name__}: {exc}",
                seconds=round(time.time() - started, 1),
                attempts=_error_detail(getattr(exc, "errors", []) or errors),
            )
            raise
        problems = validate_local(result, members)
        repairs = repair_local(result, members)
        logger.info(
            "Stage 2 局部 [%d/%d] 完成：%d 篇/%d 条洞察 → 组内结论 %d 条，耗时 %.1fs%s",
            gi,
            len(groups),
            len(group),
            len(members),
            len(result.get("insights") or []),
            time.time() - started,
            f"，重试 {len(errors)} 次" if errors else "",
        )
        _emit(
            checkpoint,
            stage="stage2_local",
            unit=f"group:{gi}",
            index=gi,
            total=len(groups),
            event="ok",
            conclusions=len(result.get("insights") or []),
            retries=len(errors),
            seconds=round(time.time() - started, 1),
        )
        return gi, {
            "group": group,
            "result": result,
            "problems_before_repair": problems,
            "repairs": repairs,
            "retry_errors": errors,
        }

    jobs2 = list(enumerate(groups, start=1))
    # 并发只并行「调用模型」，结果按组序组装：产出与并发度无关。
    with ThreadPoolExecutor(max_workers=_workers(concurrency, len(jobs2))) as pool:
        group_done = list(pool.map(run_group, jobs2))
    local_results = [res for _gi, res in sorted(group_done, key=lambda x: x[0])]

    stage2: Dict[str, Any] = {
        "groups": groups,
        "local": local_results,
    }

    if len(groups) >= 2:
        prompt = build_cross_prompt(
            local_results, all_known, brief, prompts[PROMPT_STAGE2_CROSS]
        )
        cross_errors: List[Dict[str, Any]] = []
        started = time.time()
        _emit(checkpoint, stage="stage2_cross", unit="cross", event="start")
        try:
            cg = _invoke_with_attempts(
                llm_factory, TEMP_STAGE2_CROSS, prompt, max_attempts, errors=cross_errors
            )
        except Exception as exc:
            _emit(
                checkpoint,
                stage="stage2_cross",
                unit="cross",
                event="error",
                error=f"{type(exc).__name__}: {exc}",
                seconds=round(time.time() - started, 1),
                attempts=_error_detail(getattr(exc, "errors", []) or cross_errors),
            )
            raise
        audit = audit_crossgroup(cg, local_results, all_known, groups)
        stage2.update(
            {
                "cross_group": cg.get("cross_group") or [],
                "rejected_local": cg.get("rejected_local") or [],
                "cannot_judge": cg.get("cannot_judge") or [],
                "audit": audit,
                "cross_retry_errors": cross_errors,
            }
        )
        logger.info(
            "Stage 2 跨组 完成：有效 %d 条，无效 %d 条，覆盖 %s，耗时 %.1fs%s",
            len(audit.get("valid_cross_group") or []),
            len(audit.get("invalid_cross_group") or []),
            audit.get("coverage"),
            time.time() - started,
            f"，重试 {len(cross_errors)} 次" if cross_errors else "",
        )
        _emit(
            checkpoint,
            stage="stage2_cross",
            unit="cross",
            event="ok",
            valid=len(audit.get("valid_cross_group") or []),
            invalid=len(audit.get("invalid_cross_group") or []),
            coverage=audit.get("coverage"),
            retries=len(cross_errors),
            seconds=round(time.time() - started, 1),
        )
    else:
        # 只有一组时没有「跨组」可言：直接按局部结果核对归宿。
        audit = audit_crossgroup({}, local_results, all_known, groups)
        stage2.update(
            {"cross_group": [], "rejected_local": [], "cannot_judge": [], "audit": audit}
        )
    return stage2


# ── Stage 3：上下文补充 ──────────────────────────────────────────────────


def collect_targets(stage1: Dict[str, Any]) -> List[Dict[str, Any]]:
    """收集 Stage 1 里真正需要补充上下文的对象。`missing` 为「无」或空的不算。"""
    out: List[Dict[str, Any]] = []
    for note in stage1.get("notes") or []:
        note_id = note.get("note_id") or ""
        for ins in note.get("insights") or []:
            for nc in ins.get("needs_context") or []:
                if not _real(nc):
                    continue
                out.append(
                    {
                        "record_id": nc.get("record_id"),
                        "missing": nc.get("missing") or "",
                        "affects": nc.get("affects") or "",
                        "owner": "insight",
                        "insight_id": _insight_id_of(note, ins),
                        "insight_title": ins.get("title"),
                        "note_id": note_id,
                    }
                )
        for u in note.get("unassigned") or []:
            nc = u.get("needs_context")
            if not nc or not _real(nc):
                continue
            out.append(
                {
                    "record_id": u.get("record_id"),
                    "missing": nc.get("missing") or "",
                    "affects": nc.get("affects") or "",
                    "owner": "unassigned",
                    "insight_id": None,
                    "insight_title": None,
                    "note_id": note_id,
                }
            )
    return out


def _real(nc: dict) -> bool:
    missing = str(nc.get("missing") or "").strip()
    return bool(missing) and missing != "无"


def _insight_id_of(note: dict, ins: dict) -> str:
    stem = str(note.get("note_id") or "")[:8]
    k = (note.get("insights") or []).index(ins) + 1
    return f"{stem}-i{k}"


def fetch_context(record_id: int, records: Sequence[Any], corpus: InsightCorpus) -> Dict[str, Any]:
    """按坐标取回该记录的正文与评论原文。取到什么就返回什么，取不到不编造。"""
    by_note = {n.note_id: n for n in corpus.notes}
    if not isinstance(record_id, int) or record_id < 0 or record_id >= len(records):
        return {"fetched": False, "reason": "record_id 越界", "evidence": []}
    rec = records[record_id]
    got: List[Dict[str, Any]] = []
    for idx in rec.source_indices:
        note = by_note.get(rec.note_id)
        text = ""
        if note is not None and isinstance(idx, int) and 0 <= idx < len(note.comments):
            text = note.comments[idx]
        if text:
            got.append({"coord": f"{rec.note_id[:8]}#{idx}", "text": text})
    note = by_note.get(rec.note_id)
    return {
        "fetched": bool(got),
        "reason": "" if got else "原文不可得",
        "observation": rec.observation,
        "evidence": got,
        "note_body": (note.body if note is not None else "") or "",
    }


def targets_block(targets: Sequence[dict], contexts: Dict[int, dict]) -> str:
    parts = []
    for t in targets:
        c = contexts.get(t["record_id"], {})
        lines = [
            f"### record_id {t['record_id']}（{t['note_id'][:8] if t['note_id'] else '?'}）",
            f"原整理结论：{t['insight_title'] or '（未归入洞察，列为 unassigned）'}",
            f"缺失的背景：{t['missing']}",
            f"会影响什么判断：{t['affects']}",
            f"该记录的原始观察：{c.get('observation') or '（无）'}",
        ]
        if c.get("note_body"):
            lines.append(f"笔记正文：{c['note_body'][:3000]}")
        for e in c.get("evidence") or []:
            lines.append(f"评论原文（{e['coord']}）：{e['text']}")
        if not c.get("fetched"):
            lines.append("⚠️ 原文未取到。这种情况应判为仍无法判断，不得据此推翻原结论。")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def validate_stage3(result: dict, targets: Sequence[dict]) -> List[str]:
    problems: List[str] = []
    ids = {t["record_id"] for t in targets}
    seen: List[int] = []
    for k, r in enumerate(result.get("resolved") or [], start=1):
        rid = r.get("record_id")
        if rid not in ids:
            problems.append(f"resolved[{k}] 引用了不在目标中的 record_id: {rid!r}")
            continue
        seen.append(rid)
        if r.get("verdict") not in {"维持", "修正", "撤回", "仍无法判断"}:
            problems.append(f"resolved[{k}] verdict 非法: {r.get('verdict')!r}")
        if not str(r.get("update") or "").strip():
            problems.append(f"resolved[{k}] 缺少 update")
    for k, u in enumerate(result.get("unresolved") or [], start=1):
        rid = u.get("record_id")
        if rid not in ids:
            problems.append(f"unresolved[{k}] 引用了不在目标中的 record_id: {rid!r}")
            continue
        seen.append(rid)
        if not str(u.get("reason") or "").strip():
            problems.append(f"unresolved[{k}] 缺少 reason")
    missing = sorted(ids - set(seen))
    if missing:
        problems.append(f"目标记录未被处理: {missing}")
    dup = sorted({x for x in seen if seen.count(x) > 1})
    if dup:
        problems.append(f"同一 record_id 被处理多次: {dup}")
    return problems


def run_stage3(
    stage1: Dict[str, Any],
    stage2: Dict[str, Any],
    records: Sequence[Any],
    corpus: InsightCorpus,
    brief: Dict[str, Any],
    *,
    prompts: Dict[str, str],
    llm_factory: LLMFactory,
    temperature: float = TEMP_STAGE3,
    max_attempts: int = 2,
    checkpoint: Optional[Checkpoint] = None,
) -> Dict[str, Any]:
    """补上下文并应用撤回台账。没有目标时不调用模型。"""
    targets = collect_targets(stage1)
    logger.info("Stage 3 开始：需核实 %d 条", len(targets))
    contexts = {t["record_id"]: fetch_context(t["record_id"], records, corpus) for t in targets}
    fetched = {rid: bool(c.get("fetched")) for rid, c in contexts.items()}

    if not targets:
        return {
            "targets": [],
            "resolved": [],
            "unresolved": [],
            "contexts": {},
            "fetched": {},
            "problems": [],
            "ledger": apply_withdrawals([], [], [], fetched={}),
        }

    prompt = prompts[PROMPT_STAGE3].format(
        **brief_fields(brief), targets_block=targets_block(targets, contexts)
    )
    stage3_errors: List[Dict[str, Any]] = []
    started = time.time()
    _emit(checkpoint, stage="stage3", unit="context", event="start", targets=len(targets))
    try:
        result = _invoke_with_attempts(
            llm_factory, temperature, prompt, max_attempts, errors=stage3_errors
        )
    except Exception as exc:
        _emit(
            checkpoint,
            stage="stage3",
            unit="context",
            event="error",
            error=f"{type(exc).__name__}: {exc}",
            seconds=round(time.time() - started, 1),
            attempts=_error_detail(getattr(exc, "errors", []) or stage3_errors),
        )
        raise
    problems = validate_stage3(result, targets)

    # `fetched` 由程序判定，不采信模型自报。
    resolved = [{**r, "fetched": fetched.get(r.get("record_id"), False)}
                for r in result.get("resolved") or []]
    unresolved = [{**u, "fetched": fetched.get(u.get("record_id"), False)}
                  for u in result.get("unresolved") or []]

    insights = flatten_stage1(stage1)
    cross = [
        {
            "title": c.get("title"),
            "source_insights": [{"insight_id": s} for s in c.get("source_insight_ids") or []],
        }
        for c in stage2.get("cross_group") or []
    ]
    ledger = apply_withdrawals(insights, cross, resolved, fetched=fetched)
    logger.info(
        "Stage 3 完成：已核实 %d 条，未解决 %d 条，撤回摘要 %s",
        len(resolved),
        len(unresolved),
        ledger.get("summary"),
    )
    _emit(
        checkpoint,
        stage="stage3",
        unit="context",
        event="ok",
        resolved=len(resolved),
        unresolved=len(unresolved),
        retries=len(stage3_errors),
        seconds=round(time.time() - started, 1),
    )

    return {
        "targets": targets,
        "resolved": resolved,
        "unresolved": unresolved,
        "contexts": {str(k): v for k, v in contexts.items()},
        "fetched": {str(k): v for k, v in fetched.items()},
        "problems": problems,
        "retry_errors": stage3_errors,
        "ledger": ledger,
    }


# ── 编排 ────────────────────────────────────────────────────────────────


def build_final_insights(
    stage1: Dict[str, Any],
    stage2: Dict[str, Any],
    stage3: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """把三阶段结果合成**一份**下游可直接消费的清单（纯 Python，不调用模型）。

    下游（C 层与综合报告）只需要这一份，不必自己决定「跨组还是局部跨篇」。

    合并规则（只做集合判断，不做语义判断）：

    - 跨组条目是最高层结论，原样输出。
    - 局部跨篇条目：来源**全部**被跨组引用 ⇒ 已被吸收，不再单独输出；
      来源**部分**被引用 ⇒ 保留并标 `partial`，同时记 `merged_source_count`；
      来源完全未被引用 ⇒ 保留为普通条目。
    - 独立洞察原样保留，并按 `insight_id` 回 Stage 1 补齐 title / content / tensions
      （Stage 2 只给 `reason`，那不是洞察本身）。

    ⚠️ **撤回不删除**：每条都带 `status`（`active` / `revised` / `partial` / `withdrawn`），
    由消费方按状态过滤，而不是在这里丢弃。
    """
    ledger = stage3.get("ledger") or {}
    ins_status = {
        i.get("insight_id"): i.get("status") for i in ledger.get("insights") or []
    }
    cross_ledger = ledger.get("cross_insights") or []

    cross_group = stage2.get("cross_group") or []
    absorbed: set = set()
    for c in cross_group:
        absorbed.update(c.get("source_insight_ids") or [])

    out: List[Dict[str, Any]] = []

    # 1) 跨组结论：状态按台账顺序对齐（标题可能重复，不用标题做键）。
    for i, c in enumerate(cross_group):
        status = ACTIVE
        if i < len(cross_ledger):
            status = cross_ledger[i].get("status") or ACTIVE
        out.append(
            {
                "level": "cross_group",
                "title": c.get("title") or "",
                "content": c.get("content") or "",
                "shared_ground": c.get("shared_ground") or "",
                "differences": c.get("differences") or "",
                "source_insight_ids": list(c.get("source_insight_ids") or []),
                "status": status,
            }
        )

    # 2) 局部跨篇：按「来源是否被跨组引用」决定吸收、部分保留或原样保留。
    stats = {"absorbed": 0, "partial": 0, "kept": 0}
    for g in stage2.get("local") or []:
        res = g.get("result") or {}
        for ci in res.get("cross_insights") or []:
            ids = [
                k
                for k in (source_key(s) for s in ci.get("source_insights") or [])
                if k
            ]
            hit = [k for k in ids if k in absorbed]
            if ids and len(hit) == len(ids):
                stats["absorbed"] += 1
                continue
            # 状态继承来源，规则与撤回台账一致（`insight_withdrawal_ledger`）：
            # - 来源**全部**撤回 ⇒ withdrawn
            # - **部分**来源撤回、仍有有效来源 ⇒ partial（不能因优先级最高就整条撤回）
            # - 有来源被修正 ⇒ revised
            # - 已被跨组吸收 ⇒ partial
            # - 否则 active
            src_status = {ins_status.get(k) or ACTIVE for k in ids}
            alive = [k for k in ids if ins_status.get(k) != WITHDRAWN]
            if hit:
                stats["partial"] += 1
            else:
                stats["kept"] += 1
            if ids and not alive:
                status = WITHDRAWN
            elif WITHDRAWN in src_status:
                status = PARTIAL
            elif REVISED in src_status:
                status = REVISED
            elif hit:
                status = PARTIAL
            else:
                status = ACTIVE
            out.append(
                {
                    "level": "cross_local",
                    "title": ci.get("title") or "",
                    "content": ci.get("content") or "",
                    "shared_ground": ci.get("shared_ground") or "",
                    "differences": ci.get("differences") or "",
                    "source_insight_ids": ids,
                    "merged_source_count": len(hit),
                    "status": status,
                }
            )

    # 3) 独立洞察：保持原有独立身份，并补齐 Stage 1 的正文。
    #    ⚠️ Stage 2 的 standalone 只给 `reason`（为何没有跨篇关联），
    #    不是洞察本身。正文一律按 `insight_id` 回 Stage 1 取，不由模型再生成。
    body = {i["insight_id"]: i for i in flatten_stage1(stage1)}
    for g in stage2.get("local") or []:
        res = g.get("result") or {}
        for st in res.get("standalone_insights") or []:
            sid = st.get("insight_id") or ""
            src = body.get(sid) or {}
            out.append(
                {
                    "level": "standalone",
                    "insight_id": sid,
                    "note_id": st.get("note_id") or src.get("note_id") or "",
                    "title": src.get("title") or "",
                    "content": src.get("content") or "",
                    "tensions": src.get("tensions") or "",
                    "reason": st.get("reason") or "",
                    "source_insight_ids": [sid] if sid else [],
                    "status": ins_status.get(sid) or ACTIVE,
                }
            )

    logger.info(
        "统一清单：跨组 %d 条，局部跨篇 %d 条（已吸收 %d / 部分 %d / 保留 %d），独立 %d 条，合计 %d 条",
        len(cross_group),
        stats["absorbed"] + stats["partial"] + stats["kept"],
        stats["absorbed"],
        stats["partial"],
        stats["kept"],
        sum(1 for e in out if e["level"] == "standalone"),
        len(out),
    )
    return out


def run_b_stages(
    corpus: InsightCorpus,
    records: Sequence[Any],
    brief: Dict[str, Any],
    *,
    prompts: Dict[str, str],
    llm_factory: LLMFactory,
    max_per_group: int = MAX_INSIGHTS_PER_GROUP,
    checkpoint: Optional[Checkpoint] = None,
    concurrency: int = 1,
) -> Dict[str, Any]:
    """跑完 Stage 1 → 2 → 3，返回可直接写入 `b_layer.json` 的结构。

    `records` 必须是**原始提取记录**（`kind="original"`）：新链路整理的是原始材料，
    不是在旧综合结果上再加工一遍。

    `checkpoint` 收到每个工作单元的 start / ok / error 事件，用于外部观察进度。
    `concurrency` 只影响 Stage 1 与 Stage 2 局部批次的并行度（1 = 串行），
    产出顺序与内容不随它变化。
    """
    stage1 = run_stage1(
        records,
        corpus,
        brief,
        prompts=prompts,
        llm_factory=llm_factory,
        checkpoint=checkpoint,
        concurrency=concurrency,
    )
    insights = flatten_stage1(stage1)
    expand_evidence(insights, records)
    stage2 = run_stage2(
        insights,
        brief,
        prompts=prompts,
        llm_factory=llm_factory,
        max_per_group=max_per_group,
        checkpoint=checkpoint,
        concurrency=concurrency,
    )
    stage3 = run_stage3(
        stage1,
        stage2,
        records,
        corpus,
        brief,
        prompts=prompts,
        llm_factory=llm_factory,
        checkpoint=checkpoint,
    )
    final_insights = build_final_insights(stage1, stage2, stage3)
    return {
        "stage1": stage1,
        "stage2": stage2,
        "stage3": stage3,
        # 下游（C 层 / 综合报告）直接消费这一份：已合并去重、不混杂。
        "final_insights": final_insights,
        "withdrawals": stage3["ledger"]["summary"],
        # 撤回台账的逐条记录（给查核）与最终状态（给报告）。
        "withdrawal_ledger": stage3["ledger"]["ledger"],
        "status": {
            "insights": {
                i.get("insight_id"): i.get("status")
                for i in stage3["ledger"]["insights"]
            },
            "cross": [
                {"title": c.get("title"), "status": c.get("status")}
                for c in stage3["ledger"]["cross_insights"]
            ],
        },
        "insight_count": len(insights),
        "cross_group_count": len(stage2.get("cross_group") or []),
        "coverage": stage2.get("audit", {}).get("coverage"),
    }
