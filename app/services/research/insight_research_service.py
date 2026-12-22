"""模块 C · 洞察研究编排（P2 · 2.8）。

## 定位

洞察路径的**编排层** —— 对应创作路径的 `research_topics_service.run_research`。

## ⚠️ 为什么**不复制** `run_research`（940 行）

`run_research` 里绝大部分是**创作语义**，与洞察无关：

| `run_research` 的机制 | 洞察需要吗 |
|---|---|
| 创作方向承诺（`creation_commit` / `intent_pack.confirmed_title`） | ❌ 洞察没有「创作方向」 |
| 用户授权 + 任务身份（`research_authorization` / `task_id`） | ❌ 洞察无写稿交接 |
| 补采闭环（`research_supplement` / 轮数上限） | ❌ 洞察无「补弹药去写稿」 |
| 首次摸底 → 定向二轮（`FIRST_ROUND_FIELD`） | ❌ 洞察无「定向弹药」 |
| Findings 用户取舍（`research_findings_selection`） | ❌ 洞察报告**不交接给 Writer** |
| 指纹复用（`_input_fingerprint`） | ✅ 需要（省 LLM） |
| 材料加载 | ✅ 需要，但**走统一素材入口** `load_insight_corpus(run_id)`（与 B 层同一份语料），不走 `_load_materials`（依赖 bundle） |
| 评论快照补跑（`_ensure_comment_snapshots`） | ❌ 快照依赖 bundle，洞察语料无该产物 ⇒ `singles` 如实留空 |
| 采集启动（`_start_crawl`） | ✅ 需要 |
| run 等待（`_await_run`） | ✅ 需要 |
| 材料同步（`_sync_run_materials`） | ✅ 需要 |

⇒ **复用中立机制**（复用既有函数），**不复制创作语义**。

## ⚠️ 本模块**不做**的事

- ⛔ 不引入创作方向承诺 / 授权 / 任务身份 / 补采闭环。
- ⛔ 不产出 `research_findings_selection`（洞察不交接给 Writer）。
- ⛔ 不调用 `creation_commit`（洞察没有创作承诺）。

## ⚠️ 与创作路径的**物理隔离**

| 项 | 隔离方式 |
|---|---|
| 结果存储 | `report_layer.json` + 会话的 `report_run_id`（不写 `research_topics`） |
| 路径判定 | 服务端按 `session.research_path` 强制（`assert_insight_session`） |
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

Checkpoint = Callable[[Dict[str, Any]], None]

#: 进程内正在执行的会话（同一会话不允许并发启动洞察管道）。
#: ⚠️ 依据：`run.py` 的 `uvicorn.run(...)` **没有**传 `workers` ⇒ 单进程单 worker
#:    ⇒ 进程内集合足以防止「重复点击重试」造成的并发执行与产物覆盖。
#:    若将来改为多 worker，这里必须换成文件锁。
_ACTIVE_SESSIONS: Set[str] = set()

from app.models.module_b_analysis import SingleNoteCommentAnalysis
from app.models.own_account import OwnCommentRecord, OwnWorkRecord

logger = logging.getLogger(__name__)


def _emit_checkpoint(checkpoint: Optional[Checkpoint], **event: Any) -> None:
    """发一个 B 链路检查点事件。回调自身出错不得影响主流程。

    ⚠️ 没有外部回调时**写日志**，而不是静默丢弃：A/B 层是分钟级同步等待，
    若中间不落任何痕迹，外部只能看到「一直没动静」，无法区分「在算」与「挂住」。
    """
    if checkpoint is None:
        _log_checkpoint(event)
        return
    payload = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **event}
    try:
        checkpoint(payload)
    except Exception:  # noqa: BLE001 - 记录进度不能成为新的失败源
        logger.warning("检查点回调失败：%s", event.get("stage"), exc_info=True)


def _log_checkpoint(event: Dict[str, Any]) -> None:
    """把检查点事件压成一行日志（error 级别为 WARNING，其余 INFO）。"""
    kind = str(event.get("event") or "")
    parts = [f"[insight] {event.get('stage')}"]
    for key in ("unit", "index", "total", "records", "notes", "comments",
                "targets", "seconds"):
        if key in event and event[key] is not None:
            parts.append(f"{key}={event[key]}")
    if event.get("error"):
        parts.append(f"error={str(event['error'])[:200]}")
    line = " ".join(parts)
    if kind == "error":
        logger.warning(line)
    else:
        logger.info(line)

#: B 层归纳切片缓存目录（按 run 分文件）。
#: ⚠️ 缓存键由 `insight_pipeline.slice_cache_key` 决定（切片内容 + 提示词
#:   sha + 模型 + 温度），**不是** `run_id`；目录按 run 分只是便于清理。
B_LAYER_CACHE_DIR = Path("data/raw/insight_slice_cache")


def assert_insight_session(session: Dict[str, Any]) -> None:
    """断言这是**洞察路径**会话，否则拒绝。

    ⚠️ **服务端强制** —— 前端传什么都不能把创作会话变成洞察会话。
    """
    path = str(session.get("research_path") or "creation").strip().lower()
    if path != "insight":
        raise ValueError("insight_path_required")


def _find_synced_run(session: Dict[str, Any]) -> str:
    """找一个**已完成、且材料已并入本会话**的 run（避免重复采集）。

    ## ⚠️ 为什么需要（模块 C · P4 核对）

    `/research-sessions/{id}/sync-run-materials` 在合并完材料后会**清掉**
    `active_run_id`（见 `routes_research_session.sync_run_materials`）。
    前端真实流程是 **先 sync 后 `/insight-research`** ⇒ 编排层读到
    `active_run_id` 为空 ⇒ 走 `_start_crawl` **再采一次**
    （还会再调一次意图分析 LLM）。

    ⇒ 这里从 `session.run_ids` 里挑**最近一个**「终态非失败 + 材料已并入」的
    run 直接复用 ⇒ 不重复采集。

    ⚠️ **只复用「材料已同步」的 run** —— 否则会把「有 run 但材料没落地」
    的会话误判为可复用（材料缺失 ⇒ 报告必然为空）。
    """
    from app.services.research.run_store import load_run

    refs = session.get("material_refs")
    synced: Set[str] = set()
    if isinstance(refs, dict):
        synced = {
            str(x).strip() for x in (refs.get("run_ids") or []) if str(x).strip()
        }
    for raw in reversed(list(session.get("run_ids") or [])):
        rid = str(raw or "").strip()
        if not rid or rid not in synced:
            continue
        record = load_run(rid) or {}
        status = str(record.get("status") or "").strip().lower()
        if status in ("done", "succeeded", "partial"):
            return rid
    return ""


def _run_b_layer(
    run_id: str,
    checkpoint: Optional[Checkpoint] = None,
    concurrency: int = 1,
) -> Dict[str, Any]:
    """跑一次 B 层分析并**落盘**（同步，由调用方放进工作线程）。

    输入是本次 run 的完整评论语料（`insight_comments.json`），
    **不是** `SingleNoteCommentAnalysis`（每篇 50 条上限）。

    流程：原始提取 → Stage 1 同篇整理 → Stage 2 跨篇关联 → Stage 3 上下文核实
    → 撤回台账 → 落盘 `b_layer.json`（schema v4）。

    记录本体写入 `data/raw/research_runs/{run_id}/b_layer.json`，
    返回的摘要继续进 trace。**落盘失败即返回 `ok=False`**，
    不允许 trace 显示成功而文件不存在。
    """
    from app.services.research.insight_b_layer_store import save_b_layer
    from app.services.research.insight_b_stages import (
        PROMPT_STAGE1,
        PROMPT_STAGE1_BACKFILL,
        PROMPT_STAGE2,
        PROMPT_STAGE2_CROSS,
        PROMPT_STAGE3,
        run_b_stages,
    )
    from app.services.research.insight_corpus import load_insight_corpus
    from app.services.research.insight_batch_analysis import ledger_summary
    from app.services.research.insight_pipeline import (
        _load_prompt,
        extract_leaf_records,
    )

    corpus = load_insight_corpus(run_id)
    if not corpus.notes:
        return {"ok": False, "error": "empty corpus", "run_id": run_id}

    request = _request_of(run_id)
    brief = request.get("research_brief") or {}

    # 0) 语料与提取：B 链路最前面的一段，也会耗时和失败，必须有检查点。
    _emit_checkpoint(
        checkpoint,
        stage="corpus",
        unit=f"run:{run_id}",
        event="ok",
        notes=len(corpus.notes),
        comments=corpus.total_comments,
    )
    started = time.time()
    _emit_checkpoint(checkpoint, stage="extract", unit="leaf", event="start")
    try:
        records, runs = extract_leaf_records(corpus)
    except Exception as exc:
        _emit_checkpoint(
            checkpoint,
            stage="extract",
            unit="leaf",
            event="error",
            error=f"{type(exc).__name__}: {exc}",
            seconds=round(time.time() - started, 1),
        )
        raise
    ledger = ledger_summary(runs)
    _emit_checkpoint(
        checkpoint,
        stage="extract",
        unit="leaf",
        event="ok",
        records=len(records),
        seconds=round(time.time() - started, 1),
    )

    # ⚠️ 提取阶段**容忍单个批次失败**（失败计入账本，不抛异常）。因此必须在这里
    #    核对账本：否则所有批次都失败时（实测：API key 失效，全部 401），
    #    B 层会带着空结果继续跑，最后以 `ok=True` **覆盖掉上一份成功产物**。
    if not ledger.get("all_complete"):
        error = (
            f"叶记录提取不完整：覆盖 {ledger.get('analyzed_comments')}/"
            f"{ledger.get('total_comments')} 条评论，"
            f"{ledger.get('failed_batches')} 个批次失败"
        )
        logger.warning("B layer 终止：%s", error)
        return {
            "ok": False,
            "run_id": run_id,
            "error": error,
            "leaf_records": len(records),
            "coverage": ledger.get("coverage"),
        }

    prompts = {
        PROMPT_STAGE1: _load_prompt(PROMPT_STAGE1),
        PROMPT_STAGE1_BACKFILL: _load_prompt(PROMPT_STAGE1_BACKFILL),
        PROMPT_STAGE2: _load_prompt(PROMPT_STAGE2),
        PROMPT_STAGE2_CROSS: _load_prompt(PROMPT_STAGE2_CROSS),
        PROMPT_STAGE3: _load_prompt(PROMPT_STAGE3),
    }

    # 2) 三阶段整理。
    stages = run_b_stages(
        corpus,
        records,
        brief,
        prompts=prompts,
        llm_factory=_stage_llm_factory(),
        checkpoint=checkpoint,
        concurrency=concurrency,
    )

    summary = {
        "ok": True,
        "run_id": run_id,
        "corpus_notes": len(corpus.notes),
        "corpus_comments": corpus.total_comments,
        "leaf_records": len(records),
        "insights": stages["insight_count"],
        "cross_group": stages["cross_group_count"],
        "coverage": stages["coverage"],
        "withdrawals": stages["withdrawals"],
        "chain_complete": bool(ledger_summary(runs).get("all_complete", False)),
    }

    artifacts = {
        "stage1": stages["stage1"],
        "stage2": stages["stage2"],
        "stage3": stages["stage3"],
        # 统一清单：下游只需读这一份，不必在跨组与局部跨篇之间做取舍。
        "final_insights": stages["final_insights"],
        "withdrawals": stages["withdrawals"],
        "withdrawal_ledger": stages["withdrawal_ledger"],
        "status": stages["status"],
    }

    try:
        save_started = time.time()
        _emit_checkpoint(checkpoint, stage="save", unit="b_layer", event="start")
        path = save_b_layer(run_id, records, summary, artifacts)
        _emit_checkpoint(
            checkpoint,
            stage="save",
            unit="b_layer",
            event="ok",
            seconds=round(time.time() - save_started, 1),
        )
    except Exception as exc:  # noqa: BLE001
        _emit_checkpoint(
            checkpoint,
            stage="save",
            unit="b_layer",
            event="error",
            error=f"{type(exc).__name__}: {exc}",
        )
        # ⚠️ 落盘失败必须显式上报：不能留下「成功」的假象。
        logger.warning("B layer result save failed: %s", exc)
        summary["ok"] = False
        summary["error"] = f"save failed: {str(exc)[:300]}"
        return summary

    summary["result_path"] = str(path)
    summary["saved_records"] = len(records)
    return summary


def _stage_llm_factory():
    """按阶段温度取模型客户端。温度由各阶段常量决定，不在这里统一写死。

    ⚠️ 只复用项目既有的 `build_comment_llm` 工厂，不自己拼 `ChatOpenAI` 参数。
    """
    from app.core.config import settings
    from app.services.comment.comment_analyzer import build_comment_llm

    cache: Dict[float, Any] = {}

    def factory(temperature: float):
        if temperature not in cache:
            # ⚠️ 显式传超时与重试上限：SDK 默认 read=600s × 3 次会让
            #    单条无响应请求挂住整个 B 层，且中途没有任何可见进度。
            cache[temperature] = build_comment_llm(
                temperature=temperature,
                timeout=float(getattr(settings, "insight_llm_timeout_sec", 180.0) or 180.0),
                max_retries=int(getattr(settings, "insight_llm_max_retries", 1) or 0),
            )
        return cache[temperature]

    return factory


def _request_of(run_id: str) -> Dict[str, Any]:
    """本次 run 的 request.json（研究简报等），读不到时返回空。"""
    from app.services.research.run_store import run_dir

    path = run_dir(run_id) / "request.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _corpus_note_ids(run_id: str) -> List[str]:
    """run 侧车里**实际进入分析**的 note_id（按原顺序）。

    ⚠️ 指纹必须反映真正送进 LLM 的语料，不能用 recall 候选全集。
    读不到侧车 ⇒ 返回空列表（调用方按「无 run 可用」处理）。
    """
    from app.services.research.insight_corpus import load_insight_corpus

    try:
        corpus = load_insight_corpus(run_id)
    except FileNotFoundError:
        return []
    return [n.note_id for n in corpus.notes]


def _load_insight_materials(
    run_id: str,
) -> Tuple[List[OwnWorkRecord], List[SingleNoteCommentAnalysis], List[str]]:
    """从统一素材入口加载 A 层材料 → `(works, singles, failed_note_ids)`。

    ⚠️ **唯一素材来源**是 `load_insight_corpus(run_id)`（run 侧车），
    与 B 层完全同一份集合。**不再**按 bundle 是否存在决定素材能否进入分析。

    | 目标字段 | 来源 | 说明 |
    |---|---|---|
    | `note_id` / `title` | `CorpusNote` | 直取 |
    | `content` | `CorpusNote.body` | 正文；可为空 |
    | `body_status` | `body` 非空 → success，否则 failed | 与 `bundle_to_work` 同语义 |
    | `comments` | `CorpusNote.comments` | 评论原文（不预先去重） |
    | `comments_status` | 评论非空 → success | |
    | `author` | **无数据源** | 置 None，**不推断** |

    `singles` 恒为空：评论摘要快照依赖 bundle，洞察语料没有该产物 ⇒
    **如实留空**，不冒充。A 的材料块仍会包含评论原文。
    """
    from app.services.research.insight_corpus import load_insight_corpus

    try:
        corpus = load_insight_corpus(run_id)
    except FileNotFoundError:
        return [], [], []

    works: List[OwnWorkRecord] = []
    failed: List[str] = []
    for note in corpus.notes:
        if not note.comments:
            # 统一入口已过滤；此处为防御性判断（无评论 ⇒ 不是分析素材）。
            failed.append(note.note_id)
            continue
        body = (note.body or "").strip()
        works.append(
            OwnWorkRecord(
                note_id=note.note_id,
                public_url=note.url or None,
                title=note.title or None,
                content=body,
                body_status="success" if body else "failed",
                comments_status="success",
                comments_count_fetched=len(note.comments),
                comments=[
                    OwnCommentRecord(note_id=note.note_id, text=t)
                    for t in note.comments
                ],
            )
        )
    return works, [], failed


def _run_a_layer(
    run_id: str,
    checkpoint: Optional[Checkpoint] = None,
    concurrency: int = 1,
) -> Dict[str, Any]:
    """跑一次新 A 层（A1 按篇画像 → A2 跨篇综合）并**落盘**。

    与新 B 层并列：输入同样是 `load_insight_corpus(run_id)`，结果是独立的
    `a_layer.json`。**不写** `session.exploration_report`（那是旧 A 的容器）。

    A2 失败不丢 A1：失败台账写进同一个文件，`ok=False` 如实上报。
    """
    from app.core.config import settings
    from app.services.research.insight_a_layer_store import save_a_layer
    from app.services.research.insight_a_stages import (
        PROMPT_A1,
        PROMPT_A2,
        run_a_stages,
    )
    from app.services.research.insight_corpus import load_insight_corpus
    from app.services.research.insight_pipeline import _load_prompt

    corpus = load_insight_corpus(run_id)
    if not corpus.notes:
        return {"ok": False, "error": "empty corpus", "run_id": run_id}

    request = _request_of(run_id)
    brief = request.get("research_brief") or {}

    _emit_checkpoint(
        checkpoint,
        stage="a_corpus",
        unit=f"run:{run_id}",
        event="ok",
        notes=len(corpus.notes),
        comments=corpus.total_comments,
    )

    prompts = {PROMPT_A1: _load_prompt(PROMPT_A1), PROMPT_A2: _load_prompt(PROMPT_A2)}
    result = run_a_stages(
        corpus,
        brief,
        prompts=prompts,
        llm_factory=_stage_llm_factory(),
        concurrency=concurrency,
        max_output_tokens=int(
            getattr(settings, "insight_a2_max_output_tokens", 64000) or 64000
        ),
        checkpoint=checkpoint,
    )

    summary: Dict[str, Any] = {
        "ok": bool(result.get("ok")),
        "run_id": run_id,
        "corpus_notes": len(corpus.notes),
        "corpus_comments": corpus.total_comments,
        "a1_profiles": len(result["a1"]["profiles"]),
        "a1_failed": len(result["a1"]["failed"]),
        "a1_problems": len(result["a1"]["rejects"]),
        "a2_topics": len((result.get("a2") or {}).get("topics") or []),
        "a2_error": (result.get("a2_error") or {}).get("message"),
    }

    try:
        _emit_checkpoint(checkpoint, stage="save", unit="a_layer", event="start")
        started = time.time()
        path = save_a_layer(run_id, result)
        _emit_checkpoint(
            checkpoint,
            stage="save",
            unit="a_layer",
            event="ok",
            seconds=round(time.time() - started, 1),
        )
    except Exception as exc:  # noqa: BLE001
        _emit_checkpoint(
            checkpoint,
            stage="save",
            unit="a_layer",
            event="error",
            error=f"{type(exc).__name__}: {exc}",
        )
        # ⚠️ 落盘失败必须显式上报：不能留下「成功」的假象。
        logger.warning("A layer result save failed: %s", exc)
        summary["ok"] = False
        summary["error"] = f"save failed: {str(exc)[:300]}"
        return summary

    summary["result_path"] = str(path)
    return summary


def _run_c_layer(run_id: str, checkpoint: Optional[Checkpoint] = None) -> Dict[str, Any]:
    """跑一次 C 层（创作机会分析）并**落盘**。

    输入是 A、B 两层的最终成果（读已落盘的 `a_layer.json` / `b_layer.json`），
    因此必须在 A、B 都结束之后执行，不能与它们并行。

    缺任一份输入时**不抛异常打断整体**：返回 `{"ok": False, "error": ...}` 并如实记录。
    """
    from app.core.config import settings
    from app.services.research.insight_a_layer_store import load_a_layer
    from app.services.research.insight_b_layer_store import load_b_layer
    from app.services.research.insight_c_layer_store import save_c_layer
    from app.services.research.insight_c_stages import PROMPT_C, run_c
    from app.services.research.insight_pipeline import _load_prompt

    try:
        a_payload = load_a_layer(run_id)
        b_payload = load_b_layer(run_id)
    except FileNotFoundError as exc:
        return {"ok": False, "error": f"missing input: {exc}"}

    if not (a_payload.get("a2")):
        return {"ok": False, "error": "a_layer has no a2 result (A failed); C not run"}
    if not (b_payload.get("final_insights")):
        return {"ok": False, "error": "b_layer has no final_insights; C not run"}

    request = _request_of(run_id)
    brief = request.get("research_brief") or {}

    try:
        result = run_c(
            a_payload,
            b_payload,
            brief,
            prompts={PROMPT_C: _load_prompt(PROMPT_C)},
            llm_factory=_stage_llm_factory(),
            max_output_tokens=int(
                getattr(settings, "insight_c_max_output_tokens", 32000) or 32000
            ),
            checkpoint=checkpoint,
        )
    except Exception as exc:  # noqa: BLE001 - 如实记录，不伪装成功
        logger.warning("C layer opportunity analysis failed: %s", exc)
        summary: Dict[str, Any] = {
            "ok": False,
            "run_id": run_id,
            "error": f"{type(exc).__name__}: {str(exc)[:300]}",
        }
        violations = getattr(exc, "violations", None)
        if violations:
            summary["violations"] = list(violations)[:20]
        return summary

    summary = {
        "ok": True,
        "run_id": run_id,
        "opportunities": len(result.get("opportunities") or []),
        "warnings": len(result.get("warnings") or []),
        "finish_reason": result.get("finish_reason"),
    }
    try:
        _emit_checkpoint(checkpoint, stage="save", unit="c_layer", event="start")
        started = time.time()
        path = save_c_layer(run_id, result)
        _emit_checkpoint(
            checkpoint,
            stage="save",
            unit="c_layer",
            event="ok",
            seconds=round(time.time() - started, 1),
        )
    except Exception as exc:  # noqa: BLE001
        _emit_checkpoint(
            checkpoint,
            stage="save",
            unit="c_layer",
            event="error",
            error=f"{type(exc).__name__}: {exc}",
        )
        logger.warning("C layer result save failed: %s", exc)
        summary["ok"] = False
        summary["error"] = f"save failed: {str(exc)[:300]}"
        return summary

    summary["result_path"] = str(path)
    return summary


def _run_report_layer(
    run_id: str,
    checkpoint: Optional[Checkpoint] = None,
) -> Dict[str, Any]:
    """跑一次整理层（A+B+C ⇒ 研究报告）并**落盘** `report_layer.json`。

    ⚠️ 只读已落盘的 `a_layer.json` / `b_layer.json` / `c_layer.json`，
    不重跑任何分析层，也不改它们的结果。
    ⚠️ 缺任一份输入或某层为空时**不抛异常打断整体**：返回
    `{"ok": False, "error": ...}`，由调用方如实记录（报告归属不写）。
    """
    from app.core.config import settings
    from app.services.research.insight_a_layer_store import load_a_layer
    from app.services.research.insight_b_layer_store import load_b_layer
    from app.services.research.insight_c_layer_store import load_c_layer
    from app.services.research.insight_pipeline import _load_prompt
    from app.services.research.insight_report_stages import (
        PROMPT_REPORT,
        run_report,
    )
    from app.services.research.insight_report_store import save_report_layer

    try:
        a_payload = load_a_layer(run_id)
        b_payload = load_b_layer(run_id)
        c_payload = load_c_layer(run_id)
    except FileNotFoundError as exc:
        return {"ok": False, "error": f"missing input: {exc}", "run_id": run_id}

    brief = _request_of(run_id).get("research_brief") or {}
    try:
        result = run_report(
            a_payload,
            b_payload,
            c_payload,
            brief,
            prompts={PROMPT_REPORT: _load_prompt(PROMPT_REPORT)},
            llm_factory=_stage_llm_factory(),
            max_output_tokens=int(
                getattr(settings, "insight_report_max_output_tokens", 32000) or 32000
            ),
            checkpoint=checkpoint,
        )
    except Exception as exc:  # noqa: BLE001 - 如实记录，不伪装成功
        logger.warning("Report layer failed: %s", exc)
        summary: Dict[str, Any] = {
            "ok": False,
            "run_id": run_id,
            "error": f"{type(exc).__name__}: {str(exc)[:300]}",
        }
        violations = getattr(exc, "violations", None)
        if violations:
            summary["violations"] = list(violations)[:20]
        return summary

    try:
        path = save_report_layer(run_id, result)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Report layer save failed: %s", exc)
        return {
            "ok": False,
            "run_id": run_id,
            "error": f"save failed: {type(exc).__name__}: {str(exc)[:300]}",
        }

    return {
        "ok": True,
        "run_id": run_id,
        "sections": len(result.get("sections") or []),
        "warnings": len(result.get("warnings") or []),
        "finish_reason": result.get("finish_reason"),
        "result_path": str(path),
    }


async def run_insight_research(
    session_id: str,
    *,
    crawl_fn=None,
    await_timeout_sec: float = 180.0,
    from_stage: Optional[str] = None,
) -> Dict[str, Any]:
    """执行一次**洞察研究**（编排层）。

    ## 参数 `from_stage`

    指定从哪一阶段重跑（``materials`` / ``a_layer`` / ``b_layer`` /
    ``c_layer`` / ``report_layer``）。为空 ⇒ 全流程。

    ⚠️ 指定后：
    - 该阶段**及其所有下游**的旧产物被删除（避免旧结果冒充新结果）；
    - 该阶段**上游**的有效检查点被复用（A 完成、B 失败 ⇒ 只重跑 B 之后）；
    - 「已有报告」守卫让位于本次请求（否则用户永远无法重跑报告层）。

    ## 返回

    `{status, run_id, report_run_id, message, error, agent_trace}`。

    ## ⚠️ 流程（比创作**短得多** —— 洞察没有方向/授权/补采轮次）

    1. 校验会话是洞察路径 + 开关已开
    2. 已有新报告 ⇒ 直接返回（不采集、不调 LLM）
    3. 读 brief（`needs_clarification` ⇒ 直接返回，不采集）
    4. 材料解析（无材料 ⇒ 返回 `empty`）
    5. 采集（无 run ⇒ 启动一次采集并等待）
    6. A / B 层并行分析 ⇒ C 层创作机会 ⇒ 整理层生成 `report_layer.json`
    7. 写报告归属 `report_run_id` 与阶段
    """
    from app.services.research import session_store

    # ── 1. 路径校验（服务端强制）────────────────────────────────────
    session = session_store.load_session(session_id)
    if not session:
        raise ValueError("session_not_found")
    assert_insight_session(session)

    # ── 0. 并发占用（同一会话不允许并发执行）────────────────────────
    # ⚠️ 单进程（run.py 未设 workers）⇒ 进程内集合足够；不是分布式锁。
    if session_id in _ACTIVE_SESSIONS:
        return {
            "status": "busy",
            "run_id": None,
            "error": "该会话的研究任务正在执行中，请等待当前任务结束",
            "agent_trace": {"mode": "insight", "busy": True},
        }
    _ACTIVE_SESSIONS.add(session_id)
    try:
        return await _run_insight_locked(
            session_id,
            session=session,
            crawl_fn=crawl_fn,
            await_timeout_sec=await_timeout_sec,
            from_stage=from_stage,
        )
    finally:
        _ACTIVE_SESSIONS.discard(session_id)


async def _run_insight_locked(
    session_id: str,
    *,
    session: Dict[str, Any],
    crawl_fn=None,
    await_timeout_sec: float,
    from_stage: Optional[str],
) -> Dict[str, Any]:
    """持占用锁执行的主体（调用方已确保同会话无并发）。"""
    from app.services.research import session_store
    from app.services.research.research_topics_service import (
        _await_run,
        _start_crawl,
        _sync_run_materials,
        _brief_of,
        brief_status_of,
        resolve_material_note_ids,
    )

    # `from_stage` 归一：未知值直接拒绝，避免悄悄按全流程跑。
    from app.services.research.insight_checkpoint import STAGES

    wanted = str(from_stage or "").strip().lower()
    if wanted and wanted not in STAGES:
        raise ValueError(f"unknown_from_stage: {from_stage}")
    retry = bool(wanted)

    trace: Dict[str, Any] = {"mode": "insight"}
    if retry:
        trace["from_stage"] = wanted

    # ── 2. 「一个会话只生成一份新报告」守卫 ─────────────────────────
    # ⚠️ 判据是**新报告**（`report_layer.json`）是否已生成。
    #    ⚠️ 已有报告 ⇒ 直接返回现有报告入口：**不采集、不综合、不调 LLM**。
    #    会话不结束，后续聊天仍开放（围绕这份报告追问）。
    # ⚠️ 指定 `from_stage` 时**让位**：用户明确要求重跑，不能拿旧报告挡回去。
    from app.services.research import insight_report_read

    reported_run = insight_report_read.existing_report_run_id(session)
    if reported_run and not retry:
        if insight_report_read.report_run_id_of(session) != reported_run:
            # 归属补全：历史会话没有该字段 ⇒ 此刻固定下来，之后不再扫描目录。
            try:
                session = session_store.patch_session(
                    session_id, {"report_run_id": reported_run}
                )
            except Exception:  # noqa: BLE001
                pass
        trace["report_run_id"] = reported_run
        trace["already_reported"] = True
        return {
            "status": "already_reported",
            "run_id": reported_run,
            "report_run_id": reported_run,
            "message": (
                "本会话的研究报告已生成。如需研究其他主题或重新采集，请新建会话。"
            ),
            "error": None,
            "agent_trace": trace,
        }

    # ── 3. brief 门禁 ────────────────────────────────────────────────
    brief = _brief_of(session)
    brief_status = brief_status_of(brief)
    trace["brief_status"] = brief_status
    if brief_status != "ready":
        # ⚠️ 澄清态 ⇒ **不采集、不综合、不虚构结果**（与创作同纪律）。
        return {
            "status": "needs_clarification",
            "run_id": None,
            "error": None,
            "agent_trace": trace,
        }

    # ── 3. 材料解析 ──────────────────────────────────────────────────
    note_ids = resolve_material_note_ids(session)
    if not note_ids:
        return {
            "status": "empty",
            "run_id": None,
            "error": "本次洞察没有可用材料",
            "agent_trace": trace,
        }

    # ── 4. 复用已同步材料的 run（不重新采集）─────────────────────────
    # ⚠️ 幂等边界由上面的「已有新报告」守卫负责：本会话一旦生成过
    #    `report_layer.json` 就直接返回，不再走到这里。
    run_hint = str(session.get("active_run_id") or "").strip() or _find_synced_run(session)

    # ── 5. 采集（无 run 时启动一次）──────────────────────────────────
    run_id = run_hint
    if run_id:
        # 复用既有 run（不重新采集）⇒ 如实标记，便于前端与测试核对。
        trace["run_reused"] = True
    else:
        # ⚠️ 模块 C · P4 核对：`active_run_id` 为空**不等于**「没采过」——
        #    前端流程是 `sync-run-materials` → `/insight-research`，
        #    而 sync 会**清掉** `active_run_id`。
        #    ⇒ 先找「材料已同步」的历史 run 复用，**不要重新采集**。
            run_id, err = await _start_crawl(session, crawl_fn=crawl_fn)
            if err:
                return {
                    "status": "failed",
                    "run_id": None,
                    "error": err,
                    "agent_trace": trace,
                }
            try:
                session_store.patch_session(session_id, {"append_run_id": run_id})
            except Exception:  # noqa: BLE001
                pass
            trace["crawl_started"] = True

    run_status, _run_rec = await _await_run(run_id, timeout_sec=await_timeout_sec)
    trace["run_status"] = run_status
    if run_status == "running":
        try:
            session_store.patch_session(session_id, {"active_run_id": run_id})
        except Exception:  # noqa: BLE001
            pass
        return {
            "status": "running",
            "run_id": run_id,
            "error": None,
            "agent_trace": trace,
        }
    if run_status in ("failed", "interrupted"):
        return {
            "status": "failed",
            "run_id": run_id,
            "error": "采集未成功完成",
            "agent_trace": trace,
        }

    # 采集完成 ⇒ 同步材料
    # ⚠️ **必须 await** —— `_sync_run_materials` 是 `async def`。
    #    ⚠️ 漏了 `await` ⇒ 协程**从未执行** ⇒ `material_refs` 没被写
    #    ⇒ 紧接着的 `resolve_material_note_ids` 读不到笔记
    #    ⇒ 洞察报告永远 `empty`（"材料加载失败"）。
    #    （创作路径 `research_topics_service.run_research` 里是 `await` 的。）
    await _sync_run_materials(session_id, run_id)
    try:
        session = session_store.load_session(session_id) or session
    except Exception:  # noqa: BLE001
        pass
    note_ids = resolve_material_note_ids(session)
    works, singles, failed = _load_insight_materials(run_id)
    if not note_ids and not works:
        return {
            "status": "empty",
            "run_id": run_id,
            "error": "本次洞察没有可用材料",
            "agent_trace": trace,
        }

    # ── 6. 加载材料（统一入口：与 B 层同一份语料）────────────────────
    # ⚠️ 不再走 `_load_materials`（依赖 bundle 存在），也不再补评论快照
    #    （快照依赖 bundle；洞察语料无该产物 ⇒ singles 如实留空）。
    if failed:
        trace["failed_note_ids"] = list(failed)
    trace["materials"] = {
        "notes": len(works),
        "comments": sum(len(w.comments or []) for w in works),
    }

    allowed = {w.note_id for w in works}
    if not allowed:
        return {
            "status": "empty",
            "run_id": run_id,
            "error": "材料加载失败",
            "agent_trace": trace,
        }

    # ── 6b. 阶段起点：材料已就绪（第一阶段的真实完成依据）─────────────
    from app.services.research import insight_checkpoint as _ckpt_init

    _ckpt_init.patch_pipeline(
        run_id,
        session_id=session_id,
        started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        from_stage=wanted or "",
        stage="a_layer+b_layer",
        stages={"materials": "done"},
        last_error="",
    )

    # ── 7. A / B / C 层分析与整理层（旧报告已退出，不再做综合）──────────
    # ⚠️ B 层归纳 与 新 A 层**并行**（两层互不依赖，各自读语料、各自落盘）。
    # ⚠️ 两层都是分钟级同步等待（CPU/IO + LLM），必须放到工作线程，
    #    否则会阻塞 FastAPI 事件循环，导致其它请求全部卡死。
    # ⚠️ 两层互不依赖（各自读语料、各自落盘 b_layer.json / a_layer.json），
    #    因此并行执行，总耗时约等于较慢的那一层。
    # ⚠️ 并行**不改变失败语义**：任一层失败都只记录在 trace，不影响另一层，
    #    也不让已生成的洞察报告丢失。
    from app.core.config import settings
    from app.services.research import insight_checkpoint as ckpt

    # ── 7a. 指定重跑 ⇒ 先让该层与全部下游的旧产物失效 ────────────────
    # ⚠️ **不能只靠指纹**：重跑 B 不改变报告层的输入指纹，
    #    旧报告会被判为「有效」而直接返回，用户看到的是上一轮的结果。
    if retry:
        trace["invalidated"] = ckpt.invalidate_from(run_id, wanted)

    def _decision(stage: str) -> Dict[str, Any]:
        """复用判断：只有指纹匹配的产物才跳过执行。"""
        fp = ckpt.stage_fingerprint(run_id, stage)
        status = ckpt.stage_status(run_id, stage, fp)
        return {"fingerprint": fp, "status": status, "reuse": status == "valid"}

    a_dec = _decision("a_layer")
    b_dec = _decision("b_layer")
    trace["checkpoints"] = {
        "a_layer": a_dec["status"],
        "b_layer": b_dec["status"],
    }
    # A/B 同时开始 ⇒ 前端两个阶段同时是「执行中」（真实并行，不是线性）。
    # ⚠️ C/报告层是**顺序**阶段：此刻必须显式标为「等待执行」，
    #    否则复用上一轮 pipeline 里残留的 done/failed 会被当成本轮状态。
    ckpt.patch_pipeline(
        run_id,
        stage="a_layer+b_layer",
        stages={
            "a_layer": "reused" if a_dec["reuse"] else "running",
            "b_layer": "reused" if b_dec["reuse"] else "running",
            "c_layer": "pending",
            "report_layer": "pending",
        },
    )

    async def _run_b_guarded() -> Dict[str, Any]:
        if b_dec["reuse"]:
            ckpt.patch_pipeline(run_id, stages={"b_layer": "reused"})
            return {"ok": True, "reused": True, "run_id": run_id}
        _t = time.monotonic()
        with ckpt.stage_span(run_id, "b_layer") as span:
            try:
                summary = await asyncio.to_thread(
                    _run_b_layer,
                    run_id,
                    concurrency=int(getattr(settings, "insight_b_concurrency", 4) or 4),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("B layer induction failed: %s", exc)
                # ⚠️ 必须显式置 failed：`return` 也会走 `__exit__`，
                #    否则默认写成 done（把失败伪装成成功）。
                span.state = "failed"
                return {"ok": False, "error": str(exc)[:300]}
            span.state = "done" if summary.get("ok") else "failed"
        # 耗时记录：写入 pipeline 子对象（不影响 status/stage 语义）。
        _elapsed_ms = int((time.monotonic() - _t) * 1000)
        summary["elapsed_ms"] = _elapsed_ms
        ckpt.patch_pipeline(run_id, timings={"b_layer_ms": _elapsed_ms})
        trace["b_layer"] = summary
        if summary.get("ok"):
            ckpt.mark_stage(run_id, "b_layer", b_dec["fingerprint"])
        else:
            # ⚠️ 失败 ⇒ 删旧产物：否则 C 会拿上一轮的 B 结果继续跑并"成功"。
            ckpt.mark_failed(run_id, "b_layer", str(summary.get("error") or ""))
        return summary

    async def _run_a_guarded() -> Dict[str, Any]:
        if a_dec["reuse"]:
            ckpt.patch_pipeline(run_id, stages={"a_layer": "reused"})
            return {"ok": True, "reused": True, "run_id": run_id}
        _t = time.monotonic()
        with ckpt.stage_span(run_id, "a_layer") as span:
            try:
                summary = await asyncio.to_thread(
                    _run_a_layer,
                    run_id,
                    concurrency=int(getattr(settings, "insight_a_concurrency", 4) or 4),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("A layer analysis failed: %s", exc)
                # ⚠️ 必须显式置 failed：`return` 也会走 `__exit__`。
                span.state = "failed"
                return {"ok": False, "error": str(exc)[:300]}
            span.state = "done" if summary.get("ok") else "failed"
        _elapsed_ms = int((time.monotonic() - _t) * 1000)
        summary["elapsed_ms"] = _elapsed_ms
        ckpt.patch_pipeline(run_id, timings={"a_layer_ms": _elapsed_ms})
        trace["a_layer"] = summary
        if summary.get("ok"):
            ckpt.mark_stage(run_id, "a_layer", a_dec["fingerprint"])
        else:
            ckpt.mark_failed(run_id, "a_layer", str(summary.get("error") or ""))
        return summary

    b_summary, a_summary = await asyncio.gather(_run_b_guarded(), _run_a_guarded())
    trace["b_layer"] = b_summary
    trace["a_layer"] = a_summary
    ckpt.patch_pipeline(
        run_id,
        stage="c_layer",
        stages={
            "a_layer": "done" if a_summary.get("ok") else "failed",
            "b_layer": "done" if b_summary.get("ok") else "failed",
        },
    )

    # ── 7d. C 层：创作机会分析（**顺序**执行，依赖 A 与 B）────────────
    # ⚠️ C 读的是 A、B 的最终成果，不能与它们并行。
    # ⚠️ 失败语义与 A/B 一致：只记 trace，不影响已完成的 A/B 与报告落盘。
    c_dec = _decision("c_layer")
    # ⚠️ 上游本次失败 ⇒ 即使 C 的指纹匹配也不复用：否则会用旧 C 掩盖本次 A/B 的失败。
    upstream_ab_ok = bool(a_summary.get("ok")) and bool(b_summary.get("ok"))
    if c_dec["reuse"] and not upstream_ab_ok:
        c_dec["reuse"] = False
        c_dec["status"] = "upstream_failed"
    trace["checkpoints"]["c_layer"] = c_dec["status"]
    ckpt.patch_pipeline(run_id, stage="c_layer")

    async def _run_c_guarded() -> Dict[str, Any]:
        if c_dec["reuse"]:
            ckpt.patch_pipeline(run_id, stages={"c_layer": "reused"})
            return {"ok": True, "reused": True, "run_id": run_id}
        if not upstream_ab_ok:
            # ⚠️ 上游本次失败 ⇒ **不跑 C**：否则会拿陈旧的 A/B 结果产出
            #    「看起来成功」的 C，掩盖真实失败。
            ckpt.patch_pipeline(run_id, stages={"c_layer": "skipped"})
            return {
                "ok": False,
                "skipped": True,
                "error": "A/B 本次未全部成功，C 未执行（避免使用陈旧结果）",
            }
        _t = time.monotonic()
        with ckpt.stage_span(run_id, "c_layer") as span:
            try:
                summary = await asyncio.to_thread(_run_c_layer, run_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("C layer opportunity analysis failed: %s", exc)
                span.state = "failed"
                return {"ok": False, "error": str(exc)[:300]}
            span.state = "done" if summary.get("ok") else "failed"
        _elapsed_ms = int((time.monotonic() - _t) * 1000)
        summary["elapsed_ms"] = _elapsed_ms
        ckpt.patch_pipeline(run_id, timings={"c_layer_ms": _elapsed_ms})
        trace["c_layer"] = summary
        if summary.get("ok"):
            ckpt.mark_stage(run_id, "c_layer", c_dec["fingerprint"])
        else:
            ckpt.mark_failed(run_id, "c_layer", str(summary.get("error") or ""))
        return summary

    trace["c_layer"] = await _run_c_guarded()
    ckpt.patch_pipeline(run_id, stage="report_layer")

    # ── 7e. 整理层：A+B+C ⇒ 研究报告（`report_layer.json`）─────────────
    # ⚠️ 读的是刚落盘的 A/B/C 成果，不重跑它们。
    # ⚠️ 失败只记 trace：不影响旧报告落盘，也**不写**报告归属。
    r_dec = _decision("report_layer")
    # ⚠️ 任一层本次失败 ⇒ 不复用旧报告：旧报告不能冒充本轮结果。
    layers_ok = (
        bool(a_summary.get("ok"))
        and bool(b_summary.get("ok"))
        and bool(trace["c_layer"].get("ok"))
    )
    if r_dec["reuse"] and not layers_ok:
        r_dec["reuse"] = False
        r_dec["status"] = "upstream_failed"
    trace["checkpoints"]["report_layer"] = r_dec["status"]
    if not layers_ok:
        # ⚠️ 上游不全成功 ⇒ **不生成报告**：否则会把一次失败包装成成功，
        #    并写入 `evidence_ready` + `report_run_id` 的假归属。
        trace["report_layer"] = {
            "ok": False,
            "skipped": True,
            "error": "A/B/C 本次未全部成功，报告未生成（避免使用陈旧结果）",
        }
        ckpt.patch_pipeline(run_id, stages={"report_layer": "skipped"})
    elif r_dec["reuse"]:
        trace["report_layer"] = {"ok": True, "reused": True, "run_id": run_id}
        ckpt.patch_pipeline(run_id, stages={"report_layer": "reused"})
    else:
        _t = time.monotonic()
        with ckpt.stage_span(run_id, "report_layer") as span:
            try:
                trace["report_layer"] = await asyncio.to_thread(_run_report_layer, run_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Report layer orchestration failed: %s", exc)
                trace["report_layer"] = {"ok": False, "error": str(exc)[:300]}
                span.state = "failed"
            span.state = "done" if (trace["report_layer"] or {}).get("ok") else "failed"
        _elapsed_ms = int((time.monotonic() - _t) * 1000)
        if isinstance(trace.get("report_layer"), dict):
            trace["report_layer"]["elapsed_ms"] = _elapsed_ms
        ckpt.patch_pipeline(run_id, timings={"report_layer_ms": _elapsed_ms})
        if (trace.get("report_layer") or {}).get("ok"):
            ckpt.mark_stage(run_id, "report_layer", r_dec["fingerprint"])
        else:
            ckpt.mark_failed(
                run_id, "report_layer", str((trace.get("report_layer") or {}).get("error") or "")
            )
    ckpt.patch_pipeline(
        run_id,
        stage="done" if (trace.get("report_layer") or {}).get("ok") else "report_layer",
        last_error=str((trace.get("report_layer") or {}).get("error") or "")[:300],
    )


    # ── 8. 落盘阶段与报告归属（**不写** `research_topics`）─────────────
                # ⚠️ 模块 C · P4 · A1：报告落盘 ⇒ 阶段推进到「证据就绪」。
                #    ⚠️ 用**已有枚举值** `evidence_ready`（不新增状态）。
                #    ⚠️ 语义：本次洞察已有可回溯的证据结果（≠ 创作路径的
                #    「定向弹药就绪」语境 —— 洞察没有定向弹药）。
    patch: Dict[str, Any] = {}
    # ⚠️ 阶段推进**只在报告真的落盘成功后**进行：
    #    此前 `stage` 无条件写 `evidence_ready`，而 C 层失败、报告未生成时
    #    `report_run_id` 仍为 None ⇒ 会话显示「证据就绪」但实际没有报告。
    #    `report_layer.json` 是「报告是否生成」的权威依据，
    #    `report_run_id` 是「这份报告属于哪个 run」的固定依据。
    #    ⇒ 保存失败时绝不写一个看似有效的归属，也不推进阶段。
    if (trace.get("report_layer") or {}).get("ok"):
        patch["stage"] = "evidence_ready"
        patch["report_run_id"] = run_id
    if patch:
        try:
            session_store.patch_session(session_id, patch)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[insight] 洞察报告归属写入失败: %s", exc)

    return {
        "status": "ok",
        "run_id": run_id,
        "error": None,
        "agent_trace": trace,
    }


__all__ = [
    "assert_insight_session",
    "run_insight_research",
]
