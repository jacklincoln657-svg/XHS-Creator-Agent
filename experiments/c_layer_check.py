"""C 层实测：复用已落盘的 A、B 成果，只跑 C（创作机会分析）。

## 用途

验证 C 在真实语料上的四项：输入规模、结构完整性、证据合法、耗时。
**不重跑 A/B**：直接读 `a_layer.json` 与 `b_layer.json`。

事件与报告写进：

    data/raw/research_runs/{run_id}/c_layer_check/

## 用法

    python experiments/c_layer_check.py <run_id>
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.config import settings  # noqa: E402
from app.services.research.insight_a_layer_store import load_a_layer  # noqa: E402
from app.services.research.insight_b_layer_store import load_b_layer  # noqa: E402
from app.services.research.insight_c_stages import (  # noqa: E402
    PROMPT_C,
    build_c_prompt,
    run_c,
)
from app.services.research.insight_pipeline import _load_prompt  # noqa: E402
from app.services.research.insight_research_service import (  # noqa: E402
    _request_of,
    _stage_llm_factory,
)

RUNS_DIR = ROOT / "data" / "raw" / "research_runs"


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python experiments/c_layer_check.py <run_id>", file=sys.stderr)
        return 2
    run_id = sys.argv[1]
    out_dir = RUNS_DIR / run_id / "c_layer_check"
    out_dir.mkdir(parents=True, exist_ok=True)
    events_path = out_dir / "events.jsonl"
    events_path.write_text("", encoding="utf-8")

    a_payload = load_a_layer(run_id)
    b_payload = load_b_layer(run_id)
    brief = (_request_of(run_id).get("research_brief") or {})

    template = _load_prompt(PROMPT_C)
    prompt = build_c_prompt(template, a_payload, b_payload, brief)
    a2 = a_payload.get("a2") or {}
    b_count = len([x for x in (b_payload.get("final_insights") or []) if isinstance(x, dict)])

    print(f"run_id={run_id}", flush=True)
    print(f"A2 议题={len(a2.get('topics') or [])} 争议轴={len(a2.get('controversy_axes') or [])} "
          f"形态={len(a2.get('discussion_patterns') or [])} 现象={len(a2.get('notable_phenomena') or [])}",
          flush=True)
    print(f"B 洞察={b_count}", flush=True)
    print(f"Prompt 字符数={len(prompt)}", flush=True)
    print(f"输出上限={settings.insight_c_max_output_tokens}", flush=True)

    t0 = time.time()

    def write_event(ev: Dict[str, Any]) -> None:
        payload = {"elapsed": round(time.time() - t0, 1), **ev}
        with events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        extra = " ".join(
            f"{k}={ev[k]}"
            for k in ("seconds", "finish_reason", "opportunities", "warnings",
                      "violations", "error", "prompt_chars")
            if ev.get(k) not in (None, "")
        )
        print(f"[{payload['elapsed']:>7.1f}s] {ev.get('stage')} {ev.get('unit')} "
              f"{ev.get('event')} {extra}", flush=True)

    result: Dict[str, Any]
    try:
        result = run_c(
            a_payload,
            b_payload,
            brief,
            prompts={PROMPT_C: template},
            llm_factory=_stage_llm_factory(),
            max_output_tokens=int(settings.insight_c_max_output_tokens),
            checkpoint=write_event,
        )
    except Exception as exc:  # noqa: BLE001 - 如实记录，不伪装成功
        total = round(time.time() - t0, 1)
        violations = list(getattr(exc, "violations", None) or [])
        report = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "violations": violations,
            "raw_head": str(getattr(exc, "raw", "") or "")[:2000],
            "finish_reason": str(getattr(exc, "finish_reason", "") or ""),
            "seconds": total,
            "prompt_chars": len(prompt),
        }
        (out_dir / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"\n=== 失败（{total}s）===", flush=True)
        print(json.dumps(report, ensure_ascii=False, indent=2)[:3000], flush=True)
        return 1

    total = round(time.time() - t0, 1)
    opps = result.get("opportunities") or []
    report = {
        "ok": True,
        "seconds": total,
        "prompt_chars": len(prompt),
        "finish_reason": result.get("finish_reason"),
        "max_output_tokens": result.get("max_output_tokens"),
        "summary": result.get("summary"),
        "opportunity_count": len(opps),
        "warnings": result.get("warnings"),
        "retry_errors": result.get("retry_errors"),
        "opportunities": opps,
    }
    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    # 与生产落盘同构的结果，便于人工比对
    (out_dir / "c_layer_result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"\n=== 完成（{total}s）===", flush=True)
    print(f"机会数={len(opps)} 警告={len(result.get('warnings') or [])} "
          f"finish={result.get('finish_reason')}", flush=True)
    for i, opp in enumerate(opps, start=1):
        print(f"\n[{i}] {opp.get('title')}", flush=True)
        print(f"    what: {opp.get('what')}", flush=True)
        print(f"    证据 {opp.get('evidence_count')} 条 / {opp.get('note_count')} 篇 "
              f"concentration={opp.get('concentration')}", flush=True)
    print(f"\n报告: {out_dir / 'report.json'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
