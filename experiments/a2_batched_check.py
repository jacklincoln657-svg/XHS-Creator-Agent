"""A2 分批流程的真语料实测：复用已落盘的 A1 画像，只跑 A2。

## 为什么要它

`topics` 那一路现在是「全局规划 → 按实际议题数分批补详情」。
单元测试只能证明逻辑正确，不能证明**真实模型服务**上的容量、合并正确性、
顺序一致性与调用成本。本脚本走生产的 `run_a2`，并在工厂外侧记录每次调用：

    python experiments/a2_batched_check.py <run_id>

读取 `a_layer.json` 的 A1 画像（**不重跑 A1**），报告写入
`data/raw/research_runs/{run_id}/a2_batched/`（不覆盖已有的 a2_debug 结果）。
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.config import settings  # noqa: E402
from app.services.research.insight_a_layer_store import load_a_layer  # noqa: E402
from app.services.research.insight_a_stages import (  # noqa: E402
    PROMPT_A2,
    A2ValidationError,
    allowed_evidence,
    json_complete,
    parse_coord,
    run_a2,
)
from app.services.research.insight_pipeline import _load_prompt  # noqa: E402
from app.services.research.insight_research_service import (  # noqa: E402
    _request_of,
    _stage_llm_factory,
)

RUNS_DIR = ROOT / "data" / "raw" / "research_runs"
OUT_NAME = "a2_batched"

_INDEX_LINE = re.compile(r"^- index=(\d+) \| name=(.*?) \| merged_from=(.*)$")


def call_kind(prompt: str) -> str:
    """按 Prompt 里的输出范围标记识别这次调用属于哪一段。"""
    if "全局议题规划" in prompt:
        return "plan"
    if "全局议题已经确定" in prompt:
        return "batch"
    if "只输出这些字段" in prompt:
        return "patterns"
    return "other"


class RecordingLLM:
    """包住真实客户端：记录 Prompt/响应/用量/耗时，不改动任何行为。"""

    def __init__(self, inner: Any, log: List[Dict[str, Any]], lock: threading.Lock):
        self._inner = inner
        self._log = log
        self._lock = lock

    def invoke(self, prompt: str, **kwargs: Any) -> Any:
        started = time.time()
        resp = self._inner.invoke(prompt, **kwargs)
        elapsed = time.time() - started
        content = getattr(resp, "content", None)
        raw = "" if content is None else str(content)
        meta = getattr(resp, "response_metadata", None) or {}
        usage = getattr(resp, "usage_metadata", None) or {}
        with self._lock:
            self._log.append(
                {
                    "kind": call_kind(prompt),
                    "prompt_chars": len(prompt),
                    "raw_chars": len(raw),
                    "finish_reason": meta.get("finish_reason"),
                    "usage": dict(usage) if isinstance(usage, dict) else {},
                    "seconds": round(elapsed, 1),
                    "complete": json_complete(raw),
                    "prompt": prompt,
                    "raw": raw,
                }
            )
        return resp


def plan_from_record(calls: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """从记录的规划调用里取回规划结果（用于核对详情阶段没有篡改它）。"""
    for call in calls:
        if call["kind"] != "plan":
            continue
        try:
            return json.loads(call["raw"])
        except json.JSONDecodeError:
            continue
    return None


def plan_topics_of(plan: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return list((plan or {}).get("topics") or [])


def batch_assignments(calls: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """每一批 Prompt 里被分配的议题（index/name/merged_from）。"""
    out = []
    for call in calls:
        if call["kind"] != "batch":
            continue
        rows = []
        for line in call["prompt"].splitlines():
            m = _INDEX_LINE.match(line.strip())
            if m:
                rows.append(
                    {
                        "index": int(m.group(1)),
                        "name": m.group(2),
                        "merged_from": json.loads(m.group(3)),
                    }
                )
        out.append(rows)
    return out


def check_structure(result: Dict[str, Any], profiles: List[Dict[str, Any]]) -> List[str]:
    """独立复核：合并关系、来源覆盖、证据坐标。不依赖生产校验的结论。"""
    known = {t["local_topic_id"] for p in profiles for t in (p.get("local_topics") or [])}
    allowed = allowed_evidence(profiles)
    problems: List[str] = []
    seen: Dict[str, int] = {}
    for ti, topic in enumerate(result.get("topics") or [], start=1):
        merged = topic.get("merged_from") or []
        if not merged:
            problems.append(f"topics[{ti}] merged_from 为空")
        for lid in merged:
            if lid not in known:
                problems.append(f"topics[{ti}] merged_from 引用不存在的 ID: {lid}")
            elif lid in seen:
                problems.append(f"{lid} 被重复合并：topics[{seen[lid]}] 与 topics[{ti}]")
            else:
                seen[lid] = ti
        sources = {lid.rsplit("-t", 1)[0] for lid in merged}
        listed = {s.get("note_id") for s in topic.get("by_source") or []}
        for missing in sorted(sources - listed):
            problems.append(f"topics[{ti}] by_source 缺少来源: {missing}")
        for ref in topic.get("evidence_refs") or []:
            note, idx = parse_coord(ref)
            if not note or idx is None:
                problems.append(f"topics[{ti}] 坐标格式非法: {ref!r}")
            elif note not in allowed:
                problems.append(f"topics[{ti}] 引用了未参与分析的笔记: {note}")
            elif idx not in allowed[note]:
                problems.append(f"topics[{ti}] 坐标不在 A1 证据内: {ref}")
    unmerged = sorted(known - set(seen))
    return problems + [f"未被任何议题合并: {lid}" for lid in unmerged]


def check_consistency(
    result: Dict[str, Any], plan_topics: List[Dict[str, Any]]
) -> List[str]:
    """顺序与来源必须与规划阶段逐项一致（详情阶段不得改写）。"""
    topics = result.get("topics") or []
    problems: List[str] = []
    if len(topics) != len(plan_topics):
        problems.append(f"议题数不一致：规划 {len(plan_topics)}，最终 {len(topics)}")
    for i, (got, want) in enumerate(zip(topics, plan_topics)):
        if got.get("name") != want.get("name"):
            problems.append(f"topics[{i}] name 被改写：{got.get('name')!r} != {want.get('name')!r}")
        if list(got.get("merged_from") or []) != list(want.get("merged_from") or []):
            problems.append(f"topics[{i}] merged_from 被改写")
    # 详情是否错位：每个议题的来源必须真的出现在它自己的 by_source 里
    for i, topic in enumerate(topics):
        sources = {lid.rsplit("-t", 1)[0] for lid in topic.get("merged_from") or []}
        listed = {s.get("note_id") for s in topic.get("by_source") or []}
        if not sources <= listed:
            problems.append(f"topics[{i}] by_source 与 merged_from 不匹配（可能错位）")
    return problems


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python experiments/a2_batched_check.py <run_id>", file=sys.stderr)
        return 2
    run_id = sys.argv[1]
    out_dir = RUNS_DIR / run_id / OUT_NAME
    out_dir.mkdir(parents=True, exist_ok=True)

    profiles = (load_a_layer(run_id).get("a1") or {}).get("profiles") or []
    if not profiles:
        print("a_layer.json 里没有 A1 画像", file=sys.stderr)
        return 2
    print(f"A1 画像: {len(profiles)} 篇（不重跑 A1）", flush=True)

    brief = _request_of(run_id).get("research_brief") or {}
    prompts = {PROMPT_A2: _load_prompt(PROMPT_A2)}
    max_tokens = int(getattr(settings, "insight_a2_max_output_tokens", 64000) or 64000)

    calls: List[Dict[str, Any]] = []
    lock = threading.Lock()
    base_factory = _stage_llm_factory()

    def factory(temperature: float):
        return RecordingLLM(base_factory(temperature), calls, lock)

    def checkpoint(event: dict) -> None:
        if event.get("stage") != "a2":
            return
        keys = ("unit", "event", "index", "total", "topics", "seconds", "finish_reason", "error")
        print(
            "  " + " ".join(f"{k}={event[k]}" for k in keys if k in event),
            flush=True,
        )

    t0 = time.time()
    try:
        result = run_a2(
            profiles,
            brief,
            prompts=prompts,
            llm_factory=factory,
            max_output_tokens=max_tokens,
            checkpoint=checkpoint,
        )
    except A2ValidationError as exc:
        elapsed = time.time() - t0
        print(f"\n=== A2 失败（{elapsed:.1f}s）：{exc}", flush=True)
        for v in exc.violations:
            print(f"  - {v}", flush=True)
        for i, call in enumerate(calls, start=1):
            print(
                f"  call{i} {call['kind']} chars={call['raw_chars']} "
                f"finish={call['finish_reason']!r} complete={call['complete']} "
                f"{call['seconds']}s",
                flush=True,
            )
        (out_dir / "failed_calls.json").write_text(
            json.dumps(
                [{k: v for k, v in c.items() if k != "prompt"} for c in calls],
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return 1
    elapsed = time.time() - t0

    plan = plan_from_record(calls)
    plan_topics = plan_topics_of(plan)
    structure = check_structure(result, profiles)
    consistency = check_consistency(result, plan_topics)
    assignments = batch_assignments(calls)

    per_call = [
        {
            "call": i,
            "kind": c["kind"],
            "prompt_chars": c["prompt_chars"],
            "raw_chars": c["raw_chars"],
            "finish_reason": c["finish_reason"],
            "complete": c["complete"],
            "seconds": c["seconds"],
            "usage": c["usage"],
        }
        for i, c in enumerate(calls, start=1)
    ]
    truncations = [c for c in per_call if not c["complete"]]
    retries = len(per_call) - (1 + len(assignments) + 1)  # 规划 + 每批 + patterns

    report = {
        "run_id": run_id,
        "profiles": len(profiles),
        "elapsed_seconds": round(elapsed, 1),
        "max_output_tokens": max_tokens,
        "calls": per_call,
        "batches": assignments,
        "plan_topics": len(plan_topics),
        "final_topics": len(result.get("topics") or []),
        "truncated_calls": truncations,
        "extra_calls_beyond_plan": retries,
        "structure_problems": structure,
        "consistency_problems": consistency,
        "warnings": result.get("warnings") or [],
        "corrections": result.get("corrections") or [],
        "finish_reasons": result.get("finish_reasons") or {},
    }
    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"\n=== 完成（{elapsed:.1f}s）", flush=True)
    for c in per_call:
        usage = c["usage"]
        print(
            f"  call{c['call']:<2} {c['kind']:<9} prompt={c['prompt_chars']:>6} "
            f"out={c['raw_chars']:>6} finish={c['finish_reason']!r} "
            f"complete={c['complete']} {c['seconds']:>6}s usage={usage}",
            flush=True,
        )
    print(f"规划议题={len(plan_topics)} 最终议题={len(result.get('topics') or [])}", flush=True)
    print(f"批次数={len(assignments)} 超额调用={retries} 截断={len(truncations)}", flush=True)
    print(f"结构问题={len(structure)} 一致性问题={len(consistency)}", flush=True)
    for p in structure + consistency:
        print(f"  - {p}", flush=True)
    print(f"报告: {out_dir / 'report.json'}", flush=True)
    return 0 if not structure and not consistency else 1


if __name__ == "__main__":
    raise SystemExit(main())
