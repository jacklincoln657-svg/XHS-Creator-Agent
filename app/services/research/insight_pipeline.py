"""全量评论提取 + 分层归纳的正式编排（B 层洞察链路）。

## 边界

- **输入只依赖** :class:`InsightCorpus`：不读 run 侧车路径、不认 `run_id`。
- **输出只返回数据对象**：不写文件、不决定存储位置。缓存与 LLM 均为可注入项，
  默认无缓存；接任务侧车或数据库时不需改编排本身。
- **不经过 `comment_analyzer`**：本链路不使用 `analyze_comments`，
  因此不受其 `min(max_comments, 50)` 硬上限影响。

## 复用（不复制实现）

| 能力 | 来源 |
|---|---|
| 语料与位置索引 | `insight_corpus` |
| 批大小校验、覆盖账本 | `insight_batch_analysis` |
| B 层记录构造与索引校验 | `insight_discovery` |
| 映射闭合、证据不增、少数观点指标 | `insight_induction` |

`experiments/run_full_corpus_induction.py` 保留不动，仍可用于对照实验。

## 与 `insight_batch_analysis` 的职责关系（**不是等价的两个分批入口**）

| 模块 | 职责 |
|---|---|
| `insight_batch_analysis` | **通用分批骨架**：批大小校验、覆盖账本数据结构、重试与退避 |
| `insight_pipeline`（本模块） | **B 层链路的编排**：提取 → 分层归纳（默认 2 层，上限 6）→ 校验 → 指标 |

本模块复用前者的数据结构（`BatchOutcome` / `BatchRun` / `NoteCoverage`）与
`check_batch_fits` / `ledger_summary`，但**不使用** `run_note_batches` /
`run_corpus_batches` —— 因为提取阶段需要按批注入提示词渲染与索引解析，
用通用骨架反而要绕一圈回调。

⚠️ 因此 `run_note_batches` / `run_corpus_batches` 目前**只被 `experiments/` 脚本使用**。
两者不是可互换的入口，不要以为「调哪个都一样」。

## 缓存回调的线程安全约定

`cache_get` / `cache_put` 会在**多个切片线程中并发调用**（`concurrency > 1`）。
注入的实现**必须自行保证线程安全**；本模块不加锁、不做串行化。
默认 `None` = 不使用缓存。
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from app.core.config import settings
from app.services.research.insight_batch_analysis import (
    ANALYZER_BATCH_LIMIT,
    DEFAULT_BACKOFF_SEC,
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_ATTEMPTS,
    BatchOutcome,
    BatchRun,
    NoteCoverage,
    check_batch_fits,
    ledger_summary,
)
from app.services.research.insight_corpus import InsightCorpus
from app.services.research.insight_discovery import (
    InsightRecord,
    build_insight_records,
    validate_record_indices,
)
from app.services.research.insight_induction import (
    EvidenceKey,
    InducedRecord,
    check_evidence_grounded,
    check_synthesis_refs,
    evidence_key,
    minority_markers,
)

logger = logging.getLogger(__name__)

_PROMPT_DIR = Path(__file__).resolve().parents[2] / "prompts"
EXTRACT_PROMPT_FILE = "insight_extract_prompt.txt"
SYNTHESIS_PROMPT_FILE = "insight_synthesis_prompt.txt"

#: 提示词版本；改动模板必须同步递增（缓存键随之失效）。
PROMPT_VERSION = "step6-v3"
#: 单篇正文送进 prompt 的字符上限（**每篇各自**的上限，不是全局总量）。
BODY_PROMPT_MAX_CHARS = 800
#: 综合温度；与实验基线一致。
TEMPERATURE = 0.2
#: 单批最大尝试次数；用尽后该批记为失败（不二分、不静默丢弃）。
MAX_SLICE_ATTEMPTS = 3
#: 单批综合的输入记录上限。**不是压缩目标**，只是上下文长度限制。
DEFAULT_BATCH_LIMIT = 40
#: 批次并发数（1 = 串行）。已有全量实测都在 4 下完成，调高未经验证。
DEFAULT_CONCURRENCY = 4

LLMFactory = Callable[[], Any]
CacheGet = Callable[[str], Optional[List[InducedRecord]]]
CachePut = Callable[[str, Sequence[InducedRecord]], None]

#: 默认客户端工厂是一个**惰性单例**：整个进程只建一次客户端。
#: 并发切片共享同一个 `ChatOpenAI` 实例（其 `invoke` 是线程安全的）。
_DEFAULT_LLM_HOLDER: Dict[str, Any] = {}
#: 保护上面的惰性创建。提取阶段并发后，首次创建可能同时发生在多个线程。
_DEFAULT_LLM_LOCK = threading.Lock()


class PromptMissingError(FileNotFoundError):
    """提示词模板缺失。"""


def _load_prompt(name: str) -> str:
    path = _PROMPT_DIR / name
    if not path.is_file():
        raise PromptMissingError(f"prompt template not found: {path}")
    return path.read_text(encoding="utf-8")


def prompt_sha(name: str) -> str:
    """模板内容指纹，用于摘要与缓存键。"""
    return hashlib.sha256(_load_prompt(name).encode("utf-8")).hexdigest()[:12]


def _default_llm_factory() -> Any:
    """返回**同一个**客户端实例（惰性创建）。

    ⚠️ 复用项目既有的 :func:`comment_analyzer.build_comment_llm`，
    不自己拼 `ChatOpenAI` 参数 —— 避免两套模型配置漂移。
    ⚠️ 只复用**工厂函数**，不复用 `analyze_comments`：本链路不受
    `_normalize_comments` 的 50 条硬上限影响。
    """
    with _DEFAULT_LLM_LOCK:
        if "llm" not in _DEFAULT_LLM_HOLDER:
            from app.services.comment.comment_analyzer import build_comment_llm

            _DEFAULT_LLM_HOLDER["llm"] = build_comment_llm(temperature=TEMPERATURE)
        return _DEFAULT_LLM_HOLDER["llm"]


def _invoke_json(prompt: str, llm_factory: LLMFactory) -> Dict[str, Any]:
    """调用模型并解析 JSON。解析失败抛 `ValueError`，由调用方重试。"""
    llm = llm_factory()
    resp = llm.invoke(prompt)
    raw = resp.content if hasattr(resp, "content") else str(resp)
    text = str(raw).strip()
    if text.startswith("```"):
        parts = text.split("```")
        text = parts[1] if len(parts) > 1 else text
        if text.lstrip().startswith("json"):
            text = text.lstrip()[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError(f"no JSON in model output: {str(raw)[:200]}")
    parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError(f"model output is not an object: {str(raw)[:200]}")
    return parsed


def _call_with_retry(
    invoke: Callable[[], Any],
    *,
    max_attempts: int,
    backoff_sec: float,
    sleep: Callable[[float], None],
    on_retry: Optional[Callable[[], None]] = None,
) -> Tuple[bool, Any, int, str]:
    """带指数退避的重试。返回 (成功, 结果, 尝试次数, 最后错误)。"""
    err = ""
    for attempt in range(1, max_attempts + 1):
        if attempt > 1:
            sleep(backoff_sec * (2 ** (attempt - 2)))
            if on_retry is not None:
                on_retry()
        try:
            return True, invoke(), attempt, ""
        except Exception as exc:  # noqa: BLE001
            err = str(exc) or exc.__class__.__name__
            logger.warning("insight pipeline attempt %d failed: %s", attempt, err)
    return False, None, max_attempts, err


# ── 提取 ──────────────────────────────────────────────────────────────────


def _extract_batch(
    texts: Sequence[str],
    indices: Sequence[int],
    note_title: str,
    *,
    llm_factory: LLMFactory,
    template: str,
    note_body: str = "",
) -> List[Dict[str, Any]]:
    block = "\n".join(f"[{i}] {t}" for i, t in zip(indices, texts))
    # 正文是评论的语境：有值才写，空则不留占位行。
    # 截断是**单篇内**的上限（每篇自己的正文，不与其它篇共享额度）。
    body = (note_body or "").strip()
    body_text = body[:BODY_PROMPT_MAX_CHARS] if body else "（未提供正文）"
    prompt = template.format(
        note_title=note_title or "（未提供标题）",
        note_body=body_text,
        start=indices[0],
        end=indices[-1],
        count=len(indices),
        comments_block=block,
    )
    raw = _invoke_json(prompt, llm_factory)
    insights = raw.get("insights") or []
    return [r for r in insights if isinstance(r, dict)]


def extract_leaf_records(
    corpus: InsightCorpus,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    concurrency: int = DEFAULT_CONCURRENCY,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_sec: float = DEFAULT_BACKOFF_SEC,
    sleep: Callable[[float], None] = time.sleep,
    llm_factory: LLMFactory = _default_llm_factory,
    limit: int = ANALYZER_BATCH_LIMIT,
) -> Tuple[List[InsightRecord], List[BatchRun]]:
    """对全语料分批提取，返回 (叶记录, 每篇覆盖账本)。

    - 每篇内的**位置索引保持不变**，分批不重新编号。
    - 失败批次计入账本并**不静默跳过**；调用方据账本判断覆盖是否完整。
    - **批次之间无依赖**（各批是互不重叠的评论切片），因此并发执行；
      但结果的合并**按 (篇, 批) 顺串行进行**，所以记录顺序、账本数值与
      `concurrency=1` 完全一致 —— 并发只改变墙钟时间，不改变产出。
    """
    check_batch_fits(batch_size, limit)
    template = _load_prompt(EXTRACT_PROMPT_FILE)

    # 1) 展开全部 (篇, 批) 作业。列表顺序即最终合并顺序。
    jobs: List[Tuple[int, int, Any, List[int], List[str]]] = []
    for note_i, note in enumerate(corpus.notes):
        rows = note.indexed()
        batches = [rows[i : i + batch_size] for i in range(0, len(rows), batch_size)]
        for batch_index, batch in enumerate(batches):
            jobs.append(
                (
                    note_i,
                    batch_index,
                    note,
                    [idx for idx, _ in batch],
                    [text for _, text in batch],
                )
            )

    def run_one(job):
        """跑单个批次。重试次数用**作业内局部变量**累计，避免并发写同一账本。"""
        _note_i, _batch_index, note, indices, texts = job
        retries = 0

        def on_retry() -> None:
            nonlocal retries
            retries += 1

        ok, result, attempts, err = _call_with_retry(
            lambda: _extract_batch(
                texts,
                indices,
                note.title,
                llm_factory=llm_factory,
                template=template,
                note_body=note.body,
            ),
            max_attempts=max_attempts,
            backoff_sec=backoff_sec,
            sleep=sleep,
            on_retry=on_retry,
        )
        return ok, result, attempts, err, retries

    workers = max(1, min(int(concurrency or 1), len(jobs))) if jobs else 1
    if not jobs:
        results: List[Any] = []
    elif workers == 1:
        results = [run_one(job) for job in jobs]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(run_one, jobs))

    # 2) 按作业顺序串行合并：账本与记录顺序不随并发度变化。
    all_records: List[InsightRecord] = []
    runs: List[BatchRun] = []
    runs_by_note: Dict[int, BatchRun] = {}
    for note_i, note in enumerate(corpus.notes):
        coverage = NoteCoverage(note_id=note.note_id, total=note.count)
        run = BatchRun(coverage=coverage)
        runs_by_note[note_i] = run
        runs.append(run)

    for job, (ok, result, attempts, err, retries) in zip(jobs, results):
        note_i, batch_index, note, indices, _texts = job
        run = runs_by_note[note_i]
        coverage = run.coverage
        coverage.retries += retries

        outcome = BatchOutcome(
            note_id=note.note_id,
            batch_index=batch_index,
            indices=indices,
            status="ok" if ok else "failed",
            attempts=attempts,
            error=err,
            result=result,
        )
        run.outcomes.append(outcome)
        if ok:
            coverage.analyzed += len(indices)
            coverage.ok_batches += 1
        else:
            coverage.failed_batches += 1
            coverage.failed_comments += len(indices)
            continue

        records = build_insight_records(
            result or [],
            note_id=note.note_id,
            batch=batch_index,
            total_comments=note.count,
        )
        validate_record_indices(records, note.count)
        all_records.extend(records)

    for run in runs:
        run.coverage.assert_balanced()

    return all_records, runs


def leaf_to_induced(records: Sequence[InsightRecord]) -> List[InducedRecord]:
    """B 层记录 → 第 0 层归纳记录（证据转为 (note_id, index) 键）。"""
    return [
        InducedRecord(
            observation=r.observation,
            evidence=[(r.note_id, i) for i in r.source_indices],
            label=r.label,
            layer=0,
        )
        for r in records
    ]


# ── 归纳 ──────────────────────────────────────────────────────────────────


def _records_block(
    records: Sequence[InducedRecord], lookup: Dict[EvidenceKey, str]
) -> str:
    parts = []
    for i, rec in enumerate(records):
        quotes = "\n".join(
            f"    - ({n}, {idx}) {lookup.get((n, idx), '')[:200]}"
            for n, idx in rec.evidence
        )
        parts.append(
            f"[{i}] observation={rec.observation}\n"
            f"    label={rec.label} support_count={rec.support_count} "
            f"relation={rec.relation}\n"
            f"    引用的评论原文:\n{quotes or '    （无）'}"
        )
    return "\n\n".join(parts)


def slice_cache_key(
    records: Sequence[InducedRecord], prompt_sha_value: str, model: str
) -> str:
    """切片缓存键：切片内容 + 提示词版本 + 模型 + 温度。"""
    payload = json.dumps(
        {
            "prompt": prompt_sha_value,
            "model": model,
            "temperature": TEMPERATURE,
            "records": [
                {
                    "o": r.observation,
                    "e": [[n, i] for n, i in r.evidence],
                    "l": r.label,
                    "rel": r.relation,
                    "d": r.distinction,
                }
                for r in records
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _parse_induced(raw: Dict[str, Any], layer: int) -> List[InducedRecord]:
    out: List[InducedRecord] = []
    for item in raw.get("insights") or []:
        if not isinstance(item, dict):
            continue
        ev: List[EvidenceKey] = []
        for e in item.get("evidence") or []:
            if not isinstance(e, dict):
                continue
            key = evidence_key(str(e.get("note_id") or ""), e.get("index"))
            if key is not None and key not in ev:
                ev.append(key)
        mf: List[int] = []
        for m in item.get("merged_from") or []:
            try:
                n = int(m)
            except (TypeError, ValueError):
                continue
            if n not in mf:
                mf.append(n)
        out.append(
            InducedRecord(
                observation=str(item.get("observation") or "").strip(),
                evidence=ev,
                label=str(item.get("label") or "").strip(),
                relation=str(item.get("relation") or "merged"),
                distinction=str(item.get("distinction") or ""),
                merged_from=mf,
                layer=layer,
            )
        )
    return [r for r in out if r.observation]


def induce_slice(
    records: Sequence[InducedRecord],
    lookup: Dict[EvidenceKey, str],
    *,
    llm_factory: LLMFactory,
    template: str,
    cache_get: Optional[CacheGet] = None,
    cache_put: Optional[CachePut] = None,
    template_sha: str = "",
) -> Tuple[List[InducedRecord], Dict[str, Any]]:
    """单批综合（含缓存读写与两项程序校验）。

    校验不通过抛 `AssertionError` / `InductionMappingError`，由调用方重试。
    ⚠️ 综合契约下**不做全量映射闭合**：原始记录不经 LLM，天然不丢；
    只校验综合记录的下标真实、证据可追溯。
    """
    prompt = template.format(records_block=_records_block(records, lookup))
    key = slice_cache_key(records, template_sha, settings.openai_model)
    stat: Dict[str, Any] = {"cache_key": key, "cache_hit": False}

    if cache_get is not None:
        cached = cache_get(key)
        if cached is not None:
            stat["cache_hit"] = True
            return list(cached), stat

    raw = _invoke_json(prompt, llm_factory)
    outputs = _parse_induced(raw, layer=0)

    check_synthesis_refs(outputs, len(records))
    check_evidence_grounded(outputs, [r.evidence for r in records])

    if cache_put is not None:
        cache_put(key, outputs)
    return outputs, stat


def isolated_from_metrics(metrics: Dict[str, Any]) -> List[Dict[str, Any]]:
    """从综合指标里取出失败批次（含完整输入），供 `InductionResult.isolated` 使用。"""
    out: List[Dict[str, Any]] = []
    for entry in metrics.get("batch_log") or []:
        if entry.get("status") == "ok":
            continue
        out.append(
            {
                "slice": entry.get("slice"),
                "offset": entry.get("offset", 0),
                "status": entry.get("status"),
                "error": entry.get("error", ""),
                "attempts": entry.get("attempts", 0),
            }
        )
    return out


def _mark_evidence_overlap(
    records: Sequence[InducedRecord], ranges: Sequence[Tuple[int, int]]
) -> List[Dict[str, Any]]:
    """标记证据重叠的综合记录对。**只标记，不删除。**

    证据重叠只是「可能重复」的线索：结论相似但证据不同的记录可能是
    有价值的独立支持，因此第一版不做自动合并，也不做 LLM 相似度判断。
    """
    flags: List[Dict[str, Any]] = []
    seen: Dict[EvidenceKey, int] = {}
    for pos, rec in enumerate(records):
        hit = sorted({seen[k] for k in rec.evidence if k in seen})
        for other in hit:
            flags.append({"a": other, "b": pos, "reason": "evidence_overlap"})
        for k in rec.evidence:
            seen.setdefault(k, pos)
    return flags


def synthesize_insights(
    original: Sequence[InducedRecord],
    lookup: Dict[EvidenceKey, str],
    *,
    batch_limit: int = DEFAULT_BATCH_LIMIT,
    concurrency: int = DEFAULT_CONCURRENCY,
    max_attempts: int = MAX_SLICE_ATTEMPTS,
    backoff_sec: float = DEFAULT_BACKOFF_SEC,
    sleep: Callable[[float], None] = time.sleep,
    llm_factory: LLMFactory = _default_llm_factory,
    cache_get: Optional[CacheGet] = None,
    cache_put: Optional[CachePut] = None,
) -> Tuple[List[InducedRecord], Dict[str, Any]]:
    """对原始洞察做**一次**跨记录综合，返回 (综合记录, 指标)。

    ## 契约（见 `docs/DESIGN_b_layer_synthesis_contract.md`）

    - **原始记录不经过 LLM**：由调用方原样保留，本函数只返回**新增**的综合记录。
    - **不要求每条输入都被认领**：一批可能产出 0 条。
    - 综合记录必须通过 `check_synthesis_refs`（`merged_from` 指向真实输入）
      与 `check_evidence_grounded`（证据不得超出输入并集）。
    - **无多轮**：批次只是上下文限制，不是反复归纳。
    - **保留重试，不做二分恢复**：二分会改变原本的综合范围，破坏跨记录关联。

    单批失败不影响其他批；失败输入完整记入 `isolated`。
    """
    template = _load_prompt(SYNTHESIS_PROMPT_FILE)
    template_sha = prompt_sha(SYNTHESIS_PROMPT_FILE)
    markers = minority_markers([r.evidence for r in original])

    isolated_all: List[Dict[str, Any]] = []
    batches_in = len(original)
    slices = [
        original[i : i + batch_limit] for i in range(0, len(original), batch_limit)
    ]
    offset = 0
    ranges: List[Tuple[int, int]] = []
    for sl in slices:
        ranges.append((offset, offset + len(sl)))
        offset += len(sl)

    batch_log: List[Dict[str, Any]] = []
    t0 = time.time()

    def _attempt(sl: Sequence[InducedRecord], base: int) -> Tuple[List[InducedRecord], str, int, Dict[str, Any]]:
        """跑一个批次直到成功或用尽尝试。返回 (结果, 错误, 次数, 统计)。

        `base` 是该批在**全局原始记录**中的起始下标：模型给的
        `merged_from` 是批内相对下标，必须加上 `base` 才能指回原始记录。
        """
        last_err = ""
        attempts = 0
        stat: Dict[str, Any] = {}
        for attempt in range(1, max_attempts + 1):
            attempts = attempt
            try:
                outs, stat = induce_slice(
                    sl,
                    lookup,
                    llm_factory=llm_factory,
                    template=template,
                    cache_get=cache_get,
                    cache_put=cache_put,
                    template_sha=template_sha,
                )
                shifted = [
                    InducedRecord(
                        observation=r.observation,
                        evidence=list(r.evidence),
                        label=r.label,
                        relation=r.relation,
                        distinction=r.distinction,
                        merged_from=[m + base for m in r.merged_from],
                        layer=r.layer,
                        kind="synthesis",
                    )
                    for r in outs
                ]
                return shifted, "", attempts, stat
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc) or exc.__class__.__name__
                if attempt < max_attempts:
                    sleep(backoff_sec * (2 ** (attempt - 1)))
        return [], last_err, attempts, stat

    def _run_slice(si: int, sl: Sequence[InducedRecord]) -> Dict[str, Any]:
        base = ranges[si][0]
        entry: Dict[str, Any] = {"slice": si, "inputs": len(sl), "offset": base}
        outs, err, attempts, stat = _attempt(sl, base)
        entry.update(
            {
                "outputs": len(outs),
                "attempts": attempts,
                "cache_hit": bool(stat.get("cache_hit")),
            }
        )
        if err:
            entry["status"] = "failed"
            entry["error"] = err
        else:
            entry["status"] = "ok"
        return {"entry": entry, "outs": outs, "inputs": sl}

    if concurrency > 1 and len(slices) > 1:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            results = list(
                pool.map(lambda p: _run_slice(*p), list(enumerate(slices)))
            )
    else:
        results = [_run_slice(si, sl) for si, sl in enumerate(slices)]

    merged: List[InducedRecord] = []
    for res in results:
        entry = res["entry"]
        batch_log.append(entry)
        if entry["status"] != "ok":
            # 失败批次的输入完整保留，不静默丢弃；其他批次继续。
            isolated_all.append(
                {
                    "slice": entry["slice"],
                    "offset": entry.get("offset", 0),
                    "status": entry["status"],
                    "error": entry.get("error", ""),
                    "attempts": entry.get("attempts", 0),
                    "inputs": [r.to_dict() for r in res["inputs"]],
                }
            )
            continue
        merged.extend(res["outs"])

    batch_log.sort(key=lambda e: e["slice"])

    # 跨批去重：只标记证据重叠，不自动删除。
    overlap_flags = _mark_evidence_overlap(merged, ranges)

    metrics: Dict[str, Any] = {
        "original_records": batches_in,
        "synthesis_records": len(merged),
        "batches": len(slices),
        "batches_without_output": sum(
            1 for e in batch_log if e["status"] == "ok" and e["outputs"] == 0
        ),
        "failed_batches": len(isolated_all),
        "avg_evidence_per_synthesis": round(
            sum(len(r.evidence) for r in merged) / len(merged), 2
        )
        if merged
        else 0.0,
        "evidence_overlap_flags": len(overlap_flags),
        "seconds": round(time.time() - t0, 1),
        "batch_log": batch_log,
        "minority_markers": len(markers),
    }
    return merged, metrics


# ── 入口 ──────────────────────────────────────────────────────────────────


@dataclass
class InductionResult:
    """一次全量归纳的完整结果。**不含任何存储路径。**"""

    leaf_records: List[InducedRecord] = field(default_factory=list)
    final_records: List[InducedRecord] = field(default_factory=list)
    #: 综合阶段**新增**的记录（`kind="synthesis"`）。
    synthesis_records: List[InducedRecord] = field(default_factory=list)
    layers: List[Dict[str, Any]] = field(default_factory=list)
    isolated: List[Dict[str, Any]] = field(default_factory=list)
    ledger: Dict[str, Any] = field(default_factory=dict)
    summary: Dict[str, Any] = field(default_factory=dict)

    @property
    def chain_complete(self) -> bool:
        return bool(self.summary.get("chain_complete"))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "leaf_records": [r.to_dict() for r in self.leaf_records],
            "final_records": [r.to_dict() for r in self.final_records],
            "layers": self.layers,
            "isolated": self.isolated,
            "ledger": self.ledger,
            "summary": self.summary,
        }


def run_induction(
    corpus: InsightCorpus,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    batch_limit: int = DEFAULT_BATCH_LIMIT,
    concurrency: int = DEFAULT_CONCURRENCY,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    max_slice_attempts: int = MAX_SLICE_ATTEMPTS,
    backoff_sec: float = DEFAULT_BACKOFF_SEC,
    sleep: Callable[[float], None] = time.sleep,
    llm_factory: LLMFactory = _default_llm_factory,
    cache_get: Optional[CacheGet] = None,
    cache_put: Optional[CachePut] = None,
) -> InductionResult:
    """跑完整链路：提取 → 一次综合分析。

    原始洞察**原样保留**，综合只做增量。不读写文件；缓存由调用方注入。
    """
    t0 = time.time()
    leaf_records, runs = extract_leaf_records(
        corpus,
        batch_size=batch_size,
        concurrency=concurrency,
        max_attempts=max_attempts,
        backoff_sec=backoff_sec,
        sleep=sleep,
        llm_factory=llm_factory,
    )
    ledger = ledger_summary(runs)

    lookup: Dict[EvidenceKey, str] = {
        (n.note_id, i): t for n in corpus.notes for i, t in n.indexed()
    }
    leaf = leaf_to_induced(leaf_records)
    markers = minority_markers([r.evidence for r in leaf])

    synthesis, synth_metrics = synthesize_insights(
        leaf,
        lookup,
        batch_limit=batch_limit,
        concurrency=concurrency,
        max_attempts=max_slice_attempts,
        llm_factory=llm_factory,
        cache_get=cache_get,
        cache_put=cache_put,
    )

    # 原始记录（不变）+ 综合记录（增量）。原始记录从不经过 LLM。
    final = list(leaf) + list(synthesis)

    chain_complete = bool(ledger.get("all_complete", False))

    summary = {
        "model": settings.openai_model,
        "temperature": TEMPERATURE,
        "prompt_version": PROMPT_VERSION,
        "extract_prompt_sha": prompt_sha(EXTRACT_PROMPT_FILE),
        "synthesis_prompt_sha": prompt_sha(SYNTHESIS_PROMPT_FILE),
        "batch_size": batch_size,
        "batch_limit": batch_limit,
        "concurrency": concurrency,
        "corpus_notes": len(corpus.notes),
        "corpus_comments": corpus.total_comments,
        "leaf_records": len(leaf),
        "minority_markers": len(markers),
        "synthesis_records": len(synthesis),
        "synthesis_batches": synth_metrics.get("batches"),
        "synthesis_batches_without_output": synth_metrics.get("batches_without_output"),
        "synthesis_failed_batches": synth_metrics.get("failed_batches"),
        "evidence_overlap_flags": synth_metrics.get("evidence_overlap_flags"),
        "synthesis_seconds": synth_metrics.get("seconds"),
        "final_records": len(final),
        "chain_complete": chain_complete,
        "total_seconds": round(time.time() - t0, 1),
    }

    return InductionResult(
        leaf_records=leaf,
        final_records=final,
        synthesis_records=synthesis,
        layers=[synth_metrics],
        isolated=isolated_from_metrics(synth_metrics),
        ledger=ledger,
        summary=summary,
    )
