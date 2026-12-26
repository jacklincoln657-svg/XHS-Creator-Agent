"""步骤 6 实验：全语料（跨篇）分层归纳。

> ⚠️ **旧版多层 Induction 实验脚本，不代表当前 B 层生产实现。**
> 当前生产实现是单轮增量综合（`app/services/research/insight_pipeline.py`
> 的 `synthesize_insights`，见 `docs/DESIGN_b_layer_synthesis_contract.md`）。
> **不得把本脚本的运行结果当作方案 B 的验证结果。**
> 本脚本保留原样，仅用于复现历史分层数据。

一次性实验脚本，**不进主链路**。

用法（在项目根执行）::

    .venv/Scripts/python.exe experiments/run_full_corpus_induction.py --layer-limit 40

设计：
- 提取：复用步骤 2 编排 + 步骤 4 提取提示词，8 篇共 1000 条评论。
- 归纳：**与 note 无关**的分层收敛。每层按 `merged_from` 闭合校验、
  证据不得凭空增加，并逐层统计少数观点存活情况。
- 每层输出条数由模型决定，`--layer-limit` 只是单次调用的输入上限。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import settings  # noqa: E402
from app.services.comment.comment_analyzer import build_comment_llm  # noqa: E402
from app.services.research.insight_batch_analysis import (  # noqa: E402
    DEFAULT_BATCH_SIZE,
    run_corpus_batches,
)
from app.services.research.insight_corpus import (  # noqa: E402
    CorpusNote,
    InsightCorpus,
    load_insight_corpus,
)
from app.services.research.insight_discovery import (  # noqa: E402
    InsightRecord,
    build_insight_records,
    validate_record_indices,
)
from app.services.research.insight_induction import (  # noqa: E402
    EvidenceKey,
    InducedRecord,
    check_evidence_grounded,
    check_mapping_closure,
    evidence_key,
    layer_metrics,
    minority_markers,
)

PROMPT_VERSION = "step6-v2"
TEMPERATURE = 0.2
RUN_ID = "07497440775948d7bfeea2760b1be3e6"
MAX_LAYERS = 6
#: 单个切片的最大尝试次数。失败切片会被隔离，绝不带着不合规输出进入下一层。
MAX_SLICE_ATTEMPTS = 3


def _prompt(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _llm_json(prompt: str, stat: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """调用模型并解析 JSON。若传入 `stat`，记录耗时与 token 用量。"""
    llm = build_comment_llm(temperature=TEMPERATURE)
    t0 = time.time()
    resp = llm.invoke(prompt)
    elapsed = time.time() - t0
    if stat is not None:
        usage = getattr(resp, "usage_metadata", None) or {}
        stat.setdefault("calls", []).append(
            {
                "seconds": round(elapsed, 2),
                "input_tokens": usage.get("input_tokens"),
                "output_tokens": usage.get("output_tokens"),
            }
        )
    raw = resp.content if hasattr(resp, "content") else str(resp)
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("```")[1]
        if text.startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError(f"no JSON in model output: {raw[:200]}")
    return json.loads(text[start : end + 1])


# ── 提取 ──────────────────────────────────────────────────────────────────

def extract_all(
    corpus: InsightCorpus, lookup: Dict[Tuple[str, int], str], batch_size: int
) -> List[InsightRecord]:
    def _analyze(texts: Sequence[str], title: str) -> Dict:
        return {"texts": list(texts)}

    runs = run_corpus_batches(corpus.notes, _analyze, batch_size=batch_size)
    all_records: List[InsightRecord] = []
    for note, run in zip(corpus.notes, runs):
        for outcome in run.outcomes:
            if outcome.status != "ok":
                continue
            indices = outcome.indices
            texts = [note.comments[i] for i in indices]
            block = "\n".join(f"[{i}] {t}" for i, t in zip(indices, texts))
            prompt = _prompt("extract_prompt.txt").format(
                note_title=note.title or "（未提供标题）",
                start=indices[0],
                end=indices[-1],
                count=len(indices),
                comments_block=block,
            )
            try:
                raw = _llm_json(prompt)
            except Exception as exc:  # noqa: BLE001
                print(f"  extract failed {note.note_id}#{outcome.batch_index}: {exc}")
                continue
            recs = build_insight_records(
                raw.get("insights") or [],
                note_id=note.note_id,
                batch=outcome.batch_index,
                total_comments=note.count,
            )
            all_records.extend(recs)
            print(f"  {note.note_id[:8]}#{outcome.batch_index}: {len(recs)} records")
    return all_records


# ── 归纳 ──────────────────────────────────────────────────────────────────

def _records_block(records: Sequence[InducedRecord], lookup) -> str:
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


CACHE_DIR = ROOT / "out" / ".cache" / "slices"


def _slice_cache_key(records: Sequence[InducedRecord], prompt_sha: str) -> str:
    """切片缓存键：切片内容 + 提示词版本 + 模型。内容变了键就变。"""
    payload = json.dumps(
        {
            "prompt": prompt_sha,
            "model": settings.openai_model,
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


def _cache_get(key: str) -> Optional[List[InducedRecord]]:
    path = CACHE_DIR / f"{key}.json"
    if not path.is_file():
        return None
    rows = json.loads(path.read_text(encoding="utf-8"))
    return [
        InducedRecord(
            observation=r["observation"],
            evidence=[(e["note_id"], e["index"]) for e in r["evidence"]],
            label=r.get("label", ""),
            relation=r.get("relation", "merged"),
            distinction=r.get("distinction", ""),
            merged_from=r.get("merged_from") or [],
        )
        for r in rows
    ]


def _cache_put(key: str, outs: Sequence[InducedRecord]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (CACHE_DIR / f"{key}.json").write_text(
        json.dumps([r.to_dict() for r in outs], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def induce_layer(
    records: Sequence[InducedRecord],
    lookup,
    layer: int,
    stat: Optional[Dict[str, Any]] = None,
    *,
    use_cache: bool = True,
) -> List[InducedRecord]:
    prompt = _prompt("induce_prompt.txt").format(
        records_block=_records_block(records, lookup)
    )
    key = _slice_cache_key(records, _sha(prompt))
    if stat is not None:
        stat["cache_key"] = key
    if use_cache:
        cached = _cache_get(key)
        if cached is not None:
            if stat is not None:
                stat["cache_hit"] = True
            return cached
    raw = _llm_json(prompt, stat)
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


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    ap.add_argument("--layer-limit", type=int, default=40,
                    help="单次归纳调用的输入记录上限（不是压缩目标）")
    ap.add_argument("--run-id", default=RUN_ID)
    ap.add_argument("--skip-extract", action="store_true")
    ap.add_argument("--no-cache", action="store_true",
                    help="忽略切片级缓存，强制重新调用模型")
    ap.add_argument("--concurrency", type=int, default=4,
                    help="切片并发数；1 = 串行基准")
    args = ap.parse_args(argv)

    out_dir = ROOT / "out" / "full_corpus"
    out_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    corpus = load_insight_corpus(args.run_id)
    lookup: Dict[Tuple[str, int], str] = {
        (n.note_id, i): t for n in corpus.notes for i, t in n.indexed()
    }
    print(f"corpus: {len(corpus.notes)} notes, {corpus.total_comments} comments")

    # ── 提取（或复用上次结果） ────────────────────────────────────────────
    rec_path = out_dir / "leaf_records.json"
    if args.skip_extract and rec_path.is_file():
        leaf = [
            InducedRecord(
                observation=r["observation"],
                evidence=[(e["note_id"], e["index"]) for e in r["evidence"]],
                label=r.get("label", ""),
                layer=0,
            )
            for r in json.loads(rec_path.read_text(encoding="utf-8"))
        ]
        print(f"reused {len(leaf)} leaf records")
    else:
        t1 = time.time()
        raw_records = extract_all(corpus, lookup, args.batch_size)
        for n in corpus.notes:
            validate_record_indices(
                [r for r in raw_records if r.note_id == n.note_id], n.count
            )
        leaf = [
            InducedRecord(
                observation=r.observation,
                evidence=[(r.note_id, i) for i in r.source_indices],
                label=r.label,
                layer=0,
            )
            for r in raw_records
        ]
        rec_path.write_text(
            json.dumps([r.to_dict() for r in leaf], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"extract done: {len(leaf)} records in {time.time() - t1:.0f}s")

    markers = minority_markers([r.evidence for r in leaf])
    print(f"minority markers fixed: {len(markers)}")

    # ── 分层归纳 ─────────────────────────────────────────────────────────
    layers: List[Dict[str, Any]] = []
    current = leaf
    prev: List[InducedRecord] = leaf
    for layer in range(1, MAX_LAYERS + 1):
        if len(current) <= 1:
            break
        layer_inputs = len(current)
        # 分批：每批是 current 的一个连续切片，批次间独立归纳
        slices = [
            current[i : i + args.layer_limit]
            for i in range(0, len(current), args.layer_limit)
        ]
        merged: List[InducedRecord] = []
        layer_log: List[Dict[str, Any]] = []
        isolated: List[Dict[str, Any]] = []
        t2 = time.time()

        def _run_slice(si: int, sl: Sequence[InducedRecord]) -> Dict[str, Any]:
            """单个切片的归纳 + 校验 + 重试。切片之间完全独立。"""
            outs: List[InducedRecord] = []
            last_err = ""
            attempts = 0
            stat: Dict[str, Any] = {}
            for attempt in range(1, MAX_SLICE_ATTEMPTS + 1):
                attempts = attempt
                try:
                    outs = induce_layer(sl, lookup, layer, stat, use_cache=not args.no_cache)
                    check_mapping_closure(outs, len(sl))
                    check_evidence_grounded(outs, [r.evidence for r in sl])
                    # 只有通过校验的结果才进缓存
                    if not stat.get("cache_hit"):
                        _cache_put(stat["cache_key"], outs)
                    last_err = ""
                    break
                except (AssertionError, ValueError, json.JSONDecodeError) as exc:
                    last_err = str(exc)
                    print(f"  layer {layer} slice {si} attempt {attempt}: {last_err[:90]}")
                    outs = []
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)
                    print(f"  layer {layer} slice {si} attempt {attempt} error: {last_err[:90]}")
                    outs = []
            entry = {
                "slice": si,
                "inputs": len(sl),
                "outputs": len(outs),
                "attempts": attempts,
                "calls": stat.get("calls") or [],
                "cache_hit": bool(stat.get("cache_hit")),
            }
            if last_err:
                entry["status"] = "isolated"
                entry["error"] = last_err
            else:
                entry["status"] = "ok"
            return {"entry": entry, "outs": outs, "inputs": sl}

        if args.concurrency > 1:
            with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                results = list(pool.map(lambda p: _run_slice(*p), list(enumerate(slices))))
        else:
            results = [_run_slice(si, sl) for si, sl in enumerate(slices)]

        for res in results:
            entry = res["entry"]
            if entry["status"] != "ok":
                # ⚠️ 不合规输出**不进入下一层**；失败的输入被隔离并标记，不静默丢弃
                isolated.append(
                    {
                        "slice": entry["slice"],
                        "error": entry.get("error", ""),
                        "inputs": [r.to_dict() for r in res["inputs"]],
                    }
                )
                layer_log.append(entry)
                print(f"  layer {layer} slice {entry['slice']}: ISOLATED after {entry['attempts']} attempts")
                continue
            merged.extend(res["outs"])
            layer_log.append(entry)
            print(f"  layer {layer} slice {entry['slice']}: {entry['inputs']} -> {entry['outputs']} "
                  f"(attempts {entry['attempts']}, cache {entry['cache_hit']})")
        layer_log.sort(key=lambda e: e["slice"])

        current = merged
        metrics = layer_metrics(current, layer_inputs, markers, input_records=prev)
        metrics["layer"] = layer
        metrics["seconds"] = round(time.time() - t2, 1)
        metrics["slices"] = layer_log
        metrics["isolated_slices"] = len(isolated)
        metrics["complete"] = not isolated
        calls = [c for e in layer_log for c in (e.get("calls") or [])]
        metrics["llm_calls"] = len(calls)
        metrics["llm_seconds"] = round(sum(c["seconds"] for c in calls), 1)
        metrics["input_tokens"] = sum(c.get("input_tokens") or 0 for c in calls)
        metrics["output_tokens"] = sum(c.get("output_tokens") or 0 for c in calls)
        metrics["retry_calls"] = sum(max(0, e["attempts"] - 1) for e in layer_log)
        layers.append(metrics)
        prev = current
        (out_dir / f"layer_{layer}.json").write_text(
            json.dumps(
                {
                    "metrics": metrics,
                    "outputs": [r.to_dict() for r in current],
                    "isolated": isolated,
                },
                ensure_ascii=False, indent=2,
            ),
            encoding="utf-8",
        )
        print(f"layer {layer}: {metrics['inputs']} -> {metrics['outputs']} "
              f"complete={metrics['complete']} calls={metrics['llm_calls']} "
              f"tokens={metrics['input_tokens']}/{metrics['output_tokens']}")
        if isolated:
            print(f"⚠️ layer {layer} has {len(isolated)} isolated slices; chain INCOMPLETE")
            break
        if len(slices) == 1 and len(current) == len(slices[0]):
            break

    summary = {
        "run_id": args.run_id,
        "model": settings.openai_model,
        "temperature": TEMPERATURE,
        "prompt_version": PROMPT_VERSION,
        "extract_prompt_sha": _sha(_prompt("extract_prompt.txt")),
        "induce_prompt_sha": _sha(_prompt("induce_prompt.txt")),
        "batch_size": args.batch_size,
        "layer_limit": args.layer_limit,
        "corpus_notes": len(corpus.notes),
        "corpus_comments": corpus.total_comments,
        "leaf_records": len(leaf),
        "minority_markers": len(markers),
        "final_records": len(current),
        "chain_complete": all(m.get("complete", True) for m in layers),
        "layers": layers,
        "total_seconds": round(time.time() - t0, 1),
    }
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "final.json").write_text(
        json.dumps([r.to_dict() for r in current], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(
        {k: v for k, v in summary.items() if k != "layers"}, ensure_ascii=False
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
