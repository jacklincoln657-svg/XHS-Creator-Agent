"""整理层实测：复用已落盘的 A、B、C 成果，只跑整理层（ABC → 研究报告）。

## 用途

验证整理层的三件事（不是「程序能返回 JSON」）：

1. **组织能力**：能否把 A/B/C 中相互关联的内容组织成自然、清晰的报告。
2. **信息保真**：有没有丢失重要的独立发现、矛盾、反例和限定。
3. **边界控制**：有没有自行推导新结论，或重新创造 C 没有提出的创作机会。

**不重跑 A/B/C**：直接读 `a_layer.json` / `b_layer.json` / `c_layer.json`。

事件与报告写进：

    data/raw/research_runs/{run_id}/report_layer_check/

    events.jsonl        检查点事件
    prompt.txt          完整 Prompt（便于复查输入）
    raw_response.txt    原始模型响应（含重试的每一次）
    report.json         最终报告 + 运行信息 + 校验结果
    report_layer_result.json  与生产落盘同构的结果

## 用法

    python experiments/report_layer_check.py <run_id>
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.config import settings  # noqa: E402
from app.services.research.insight_a_layer_store import load_a_layer  # noqa: E402
from app.services.research.insight_b_layer_store import load_b_layer  # noqa: E402
from app.services.research.insight_c_layer_store import load_c_layer  # noqa: E402
from app.services.research.insight_pipeline import _load_prompt  # noqa: E402
from app.services.research.insight_report_stages import (  # noqa: E402
    PROMPT_REPORT,
    build_report_prompt,
    layer_states,
    merged_index,
    run_report,
)
from app.services.research.insight_research_service import (  # noqa: E402
    _request_of,
    _stage_llm_factory,
)

RUNS_DIR = ROOT / "data" / "raw" / "research_runs"


class _RecordingLLM:
    """包一层真实客户端：把每次请求/响应原样记下来，行为不变。"""

    def __init__(self, inner: Any, log: List[Dict[str, Any]]):
        self._inner = inner
        self._log = log

    def invoke(self, prompt: str, **kwargs: Any) -> Any:
        entry: Dict[str, Any] = {"prompt_chars": len(prompt), "prompt": prompt}
        started = time.time()
        try:
            resp = self._inner.invoke(prompt, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 记录后原样抛出
            entry["error"] = f"{type(exc).__name__}: {exc}"
            entry["seconds"] = round(time.time() - started, 1)
            self._log.append(entry)
            raise
        entry["seconds"] = round(time.time() - started, 1)
        entry["finish_reason"] = str(
            (getattr(resp, "response_metadata", None) or {}).get("finish_reason") or ""
        )
        entry["response"] = str(getattr(resp, "content", "") or "")
        self._log.append(entry)
        return resp


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python experiments/report_layer_check.py <run_id>", file=sys.stderr)
        return 2
    run_id = sys.argv[1]
    out_dir = RUNS_DIR / run_id / "report_layer_check"
    out_dir.mkdir(parents=True, exist_ok=True)
    events_path = out_dir / "events.jsonl"
    events_path.write_text("", encoding="utf-8")

    a_payload = load_a_layer(run_id)
    b_payload = load_b_layer(run_id)
    c_payload = load_c_layer(run_id)
    brief = _request_of(run_id).get("research_brief") or {}

    template = _load_prompt(PROMPT_REPORT)
    states = layer_states(a_payload, b_payload, c_payload)
    index = merged_index(a_payload, b_payload, c_payload)
    prompt = build_report_prompt(template, a_payload, b_payload, c_payload, brief)
    (out_dir / "prompt.txt").write_text(prompt, encoding="utf-8")

    print(f"run_id={run_id}", flush=True)
    print(f"层状态={states}", flush=True)
    print(
        f"可引用编号={len(index)} "
        f"（A 议题 {sum(1 for k in index if k[0] == 'A')} / "
        f"X {sum(1 for k in index if k[0] == 'X')} / "
        f"P {sum(1 for k in index if k[0] == 'P')} / "
        f"N {sum(1 for k in index if k[0] == 'N')} / "
        f"B {sum(1 for k in index if k[0] == 'B')} / "
        f"C {sum(1 for k in index if k[0] == 'C')}）",
        flush=True,
    )
    print(f"Prompt 字符数={len(prompt)}", flush=True)
    print(f"输出上限={settings.insight_report_max_output_tokens}", flush=True)

    t0 = time.time()
    calls: List[Dict[str, Any]] = []

    def write_event(ev: Dict[str, Any]) -> None:
        payload = {"elapsed": round(time.time() - t0, 1), **ev}
        with events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        extra = " ".join(
            f"{k}={ev[k]}"
            for k in (
                "seconds",
                "finish_reason",
                "sections",
                "themes",
                "warnings",
                "violations",
                "error",
                "prompt_chars",
            )
            if ev.get(k) not in (None, "")
        )
        print(
            f"[{payload['elapsed']:>7.1f}s] {ev.get('stage')} {ev.get('unit')} "
            f"{ev.get('event')} {extra}",
            flush=True,
        )

    base_factory = _stage_llm_factory()

    def recording_factory(temperature: float) -> _RecordingLLM:
        return _RecordingLLM(base_factory(temperature), calls)

    result: Dict[str, Any]
    try:
        result = run_report(
            a_payload,
            b_payload,
            c_payload,
            brief,
            prompts={PROMPT_REPORT: template},
            llm_factory=recording_factory,
            max_output_tokens=int(settings.insight_report_max_output_tokens),
            checkpoint=write_event,
        )
    except Exception as exc:  # noqa: BLE001 - 如实记录，不伪装成功
        total = round(time.time() - t0, 1)
        violations = list(getattr(exc, "violations", None) or [])
        report = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "violations": violations,
            "finish_reason": str(getattr(exc, "finish_reason", "") or ""),
            "seconds": total,
            "prompt_chars": len(prompt),
            "layer_states": states,
            "llm_calls": [
                {k: v for k, v in call.items() if k != "prompt"} for call in calls
            ],
        }
        (out_dir / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        _dump_raw(out_dir, calls)
        print(f"\n=== 失败（{total}s）===", flush=True)
        print(json.dumps(report, ensure_ascii=False, indent=2)[:3000], flush=True)
        return 1

    total = round(time.time() - t0, 1)
    sections = result.get("sections") or []
    themes = [
        th
        for sec in sections
        for th in (sec.get("themes") or [])
        if isinstance(th, dict)
    ]
    # 校验结果：run_report 已通过校验才会返回，这里复述一遍统计。
    cited: Dict[str, int] = {"a": 0, "b": 0, "c": 0}
    for th in themes:
        for key, refs in (th.get("source_refs") or {}).items():
            if key in cited:
                cited[key] += len(refs or [])

    report = {
        "ok": True,
        "seconds": total,
        "prompt_chars": len(prompt),
        "finish_reason": result.get("finish_reason"),
        "max_output_tokens": result.get("max_output_tokens"),
        "layer_states": result.get("layer_states"),
        "summary": result.get("summary"),
        "section_count": len(sections),
        "theme_count": len(themes),
        "cited_refs": cited,
        "warnings": result.get("warnings"),
        "retry_errors": result.get("retry_errors"),
        "open_questions": result.get("open_questions"),
        "limitations": result.get("limitations"),
        "llm_calls": [{k: v for k, v in call.items() if k != "prompt"} for call in calls],
        "sections": sections,
    }
    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    # 与生产落盘同构的结果，便于人工比对
    (out_dir / "report_layer_result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _dump_raw(out_dir, calls)

    print(f"\n=== 完成（{total}s）===", flush=True)
    print(
        f"章节={len(sections)} 主题={len(themes)} "
        f"引用 A/B/C={cited['a']}/{cited['b']}/{cited['c']} "
        f"警告={len(result.get('warnings') or [])} finish={result.get('finish_reason')}",
        flush=True,
    )
    print(f"\n一句话结论：{result.get('summary')}", flush=True)
    for sec in sections:
        print(f"\n## {sec.get('title')}", flush=True)
        for th in sec.get("themes") or []:
            refs = th.get("source_refs") or {}
            flat = [f"{k}:{','.join(v or [])}" for k, v in refs.items()]
            print(f"  - {th.get('title')}  [{' '.join(flat)}]", flush=True)
    print(f"\n报告: {out_dir / 'report.json'}", flush=True)
    return 0


def _dump_raw(out_dir: Path, calls: List[Dict[str, Any]]) -> None:
    """把每次调用的完整 Prompt 与原始响应写盘（供人工复查）。"""
    chunks: List[str] = []
    for i, call in enumerate(calls, start=1):
        chunks.append(f"===== 调用 {i}（{call.get('seconds')}s, finish={call.get('finish_reason')}）=====")
        chunks.append("--- PROMPT ---")
        chunks.append(str(call.get("prompt") or ""))
        chunks.append("--- RESPONSE ---")
        chunks.append(str(call.get("response") or call.get("error") or ""))
        chunks.append("")
    (out_dir / "raw_response.txt").write_text("\n".join(chunks), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
