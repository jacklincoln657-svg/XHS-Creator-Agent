"""步骤 4 实验：B 层分批提取 + 跨批次归纳（note 无关）。

一次性实验脚本，**不进主链路**。

用法（在项目根执行）::

    .venv/Scripts/python.exe experiments/run_step4_induction.py --note 6b0d8e11... --batch-size 40

产物写入 `experiments/out/<note_id>/`：
- `meta.json`：模型、温度、提示词版本、批大小、输入索引
- `batches.json`：每批输入索引与原始输出
- `records.json`：校验后的 B 层记录
- `induction.json`：归纳输入与输出（含完整映射）
- `ledger.json`：覆盖账本

设计约束：
- 归纳接口**与 note 无关**：证据始终是 `(note_id, index)`，不按篇分组。
- 每条最终洞察都能回指原始评论。
- 不修改任何正式链路代码。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import settings  # noqa: E402
from app.services.comment.comment_analyzer import build_comment_llm
from app.services.research.insight_batch_analysis import (
    DEFAULT_BATCH_SIZE,
    ledger_summary,
    run_note_batches,
)
from app.services.research.insight_corpus import CorpusNote, load_insight_corpus
from app.services.research.insight_discovery import (  # noqa: E402
    InsightRecord,
    build_insight_records,
    index_multiplicity,
    validate_record_indices,
)

PROMPT_VERSION = "step4-v1"
TEMPERATURE = 0.2
RUN_ID = "07497440775948d7bfeea2760b1be3e6"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _prompt(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _llm_json(prompt: str) -> Dict[str, Any]:
    """调用模型并解析 JSON。失败时抛异常，由调用方处理。"""
    llm = build_comment_llm(temperature=TEMPERATURE)
    resp = llm.invoke(prompt)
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


def extract_batch(texts: Sequence[str], indices: Sequence[int], title: str) -> Dict:
    block = "\n".join(f"[{i}] {t}" for i, t in zip(indices, texts))
    prompt = _prompt("extract_prompt.txt").format(
        note_title=title or "（未提供标题）",
        start=indices[0] if indices else 0,
        end=indices[-1] if indices else 0,
        count=len(indices),
        comments_block=block,
    )
    return _llm_json(prompt)


def _records_block(records: Sequence[InsightRecord], note: CorpusNote) -> str:
    """归纳输入：记录 + 它引用的评论原文。"""
    parts: List[str] = []
    for i, rec in enumerate(records):
        quotes = "\n".join(
            f"    - ({rec.note_id}, {idx}) {note.comments[idx][:200]}"
            for idx in rec.source_indices
        )
        parts.append(
            f"[{i}] observation={rec.observation}\n"
            f"    label={rec.label} support_count={rec.support_count} batch={rec.batch}\n"
            f"    引用的评论原文:\n{quotes or '    （无）'}"
        )
    return "\n\n".join(parts)


def induce(records: Sequence[InsightRecord], note: CorpusNote) -> Dict:
    prompt = _prompt("induce_prompt.txt").format(
        records_block=_records_block(records, note)
    )
    return _llm_json(prompt)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--note", required=True)
    ap.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    ap.add_argument("--run-id", default=RUN_ID)
    ap.add_argument("--skip-induction", action="store_true")
    args = ap.parse_args(argv)

    corpus = load_insight_corpus(args.run_id)
    note = next((n for n in corpus.notes if n.note_id == args.note), None)
    if note is None:
        print(f"note not found: {args.note}", file=sys.stderr)
        return 2

    out_dir = ROOT / "out" / args.note
    out_dir.mkdir(parents=True, exist_ok=True)

    # ── 分批提取 ──────────────────────────────────────────────────────────
    def _analyze(texts: Sequence[str], title: str) -> Dict:
        return {"texts": list(texts)}

    run = run_note_batches(note, _analyze, batch_size=args.batch_size)
    batches: List[Dict[str, Any]] = []
    all_records: List[InsightRecord] = []
    for outcome in run.outcomes:
        indices = outcome.indices
        texts = [note.comments[i] for i in indices]
        entry: Dict[str, Any] = {
            "batch": outcome.batch_index,
            "indices": indices,
            "status": outcome.status,
        }
        if outcome.status == "ok":
            try:
                raw = extract_batch(texts, indices, note.title)
                entry["raw"] = raw
                recs = build_insight_records(
                    raw.get("insights") or [],
                    note_id=note.note_id,
                    batch=outcome.batch_index,
                    total_comments=note.count,
                )
                entry["records"] = [r.to_dict() for r in recs]
                all_records.extend(recs)
            except Exception as exc:  # noqa: BLE001
                entry["status"] = "failed"
                entry["error"] = str(exc)
        else:
            entry["error"] = outcome.error
        batches.append(entry)
        print(f"batch {outcome.batch_index}: {entry['status']} "
              f"records={len(entry.get('records') or [])}")

    # 覆盖账本按「提取成功」重算
    ok = [b for b in batches if b["status"] == "ok"]
    analyzed = sum(len(b["indices"]) for b in ok)
    ledger = {
        "note_id": note.note_id,
        "total": note.count,
        "analyzed": analyzed,
        "failed_batches": len(batches) - len(ok),
        "failed_comments": note.count - analyzed,
        "coverage": round(analyzed / note.count, 4) if note.count else 0.0,
    }

    validate_record_indices(all_records, note.count)

    (out_dir / "meta.json").write_text(
        json.dumps(
            {
                "run_id": args.run_id,
                "note_id": note.note_id,
                "title": note.title,
                "model": settings.openai_model,
                "base_url": settings.openai_base_url,
                "temperature": TEMPERATURE,
                "prompt_version": PROMPT_VERSION,
                "extract_prompt_sha": _sha(_prompt("extract_prompt.txt")),
                "induce_prompt_sha": _sha(_prompt("induce_prompt.txt")),
                "batch_size": args.batch_size,
                "total_comments": note.count,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (out_dir / "batches.json").write_text(
        json.dumps(batches, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "records.json").write_text(
        json.dumps([r.to_dict() for r in all_records], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (out_dir / "ledger.json").write_text(
        json.dumps(
            {
                **ledger,
                "records": len(all_records),
                "distinct_indices_cited": len(index_multiplicity(all_records)),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(json.dumps(ledger, ensure_ascii=False))

    # ── 跨批次归纳 ────────────────────────────────────────────────────────
    if args.skip_induction or not all_records:
        return 0
    try:
        result = induce(all_records, note)
    except Exception as exc:  # noqa: BLE001
        (out_dir / "induction.json").write_text(
            json.dumps({"error": str(exc)}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"induction failed: {exc}", file=sys.stderr)
        return 1
    (out_dir / "induction.json").write_text(
        json.dumps(
            {
                "input_records": [r.to_dict() for r in all_records],
                "output": result,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"induced insights: {len(result.get('insights') or [])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
