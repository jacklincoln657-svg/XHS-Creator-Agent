# -*- coding: utf-8 -*-
"""社区探索 · **真实采集基线**（一次性，非产品功能，非回归测试）。

## 目的

用**真实** `XHSCrawler` + **真实** LLM 跑通一次社区探索采集链路，落盘完整漏斗，
作为后续「调查策略设计」的事实基线。

> ⚠️ **本次运行不代表样本具有代表性，也不能据此确定最终采集数量。**
> 目的是「看清楚真实采集到底能做到什么」，不是质量验收。

## 边界（用户 2026-12-08 授权）

- ✅ 只跑 **1 次**，不批量
- ✅ 用真实采集器，不用替身
- ✅ 只采集公开可访问内容
- ✅ 完整记录 搜索 / 去重 / 筛选 / 正文 / 评论 / 保存 / 进 LLM 的数量与失败原因
- ⛔ 不增加采集预算（不改 `max_comment_reads` / `limit_per_note` / `A6_POOL_TARGET`）
- ⛔ 不改动 `app/` 下任何文件（本文件是独立脚本）
- ✅ 参与者统计优先用**本地匿名化标识**（不落盘原始昵称）

## 用法

```powershell
cd xhs_content_agent-main\\xhs_content_agent-main
.\\.venv\\Scripts\\python.exe tools\\insight_real_baseline.py
```

产出：`data/debug/baseline/insight_baseline_<ts>.json`（完整漏斗）
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

QUESTION = "独居青年生活日常困扰"
DEADLINE_SEC = 1800  # 30 分钟上限（真实采集 + 真实 LLM 可能较慢）


def main() -> None:
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.main import app

    client = TestClient(app)
    out: Dict[str, Any] = {
        "question": QUESTION,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "note": "本次为真实采集基线，不代表样本代表性，不用于确定最终采集数量。",
    }

    # ⚠️ **必须用 `with` 保持同一个事件循环**。
    #    `TestClient` 每次请求都开/关一个 portal（`starlette/testclient.py:349`
    #    `with self.portal_factory() as portal`）⇒ 不进 `with` 的话，采集后台任务
    #    会在下一次请求时被事件循环关闭 ⇒ run 立刻变 `interrupted`。
    with client:
        try:
            _run_all(client, out)
        except AssertionError as e:
            out["fatal"] = str(e)[:2000]
            print("[baseline] FATAL:", e)
        except Exception as e:  # noqa: BLE001
            out["fatal"] = f"{type(e).__name__}: {e}"[:2000]
            print("[baseline] FATAL:", type(e).__name__, e)
    _dump(out)
    print("[baseline] done.")


def _run_all(client, out: Dict[str, Any]) -> None:
    from app.services.research import session_store
    from app.services.research.run_executor import load_run

    # ── 1. 建洞察会话 ────────────────────────────────────────────────
    r = client.post(
        "/research-sessions/insight",
        json={"user_goal_raw": "我想了解" + QUESTION},
    )
    assert r.status_code == 200, r.text
    sid = r.json()["research_session_id"]
    out["session_id"] = sid
    print("[baseline] session:", sid, flush=True)

    # ── 2. 意图分析（真实 LLM）→ 预览 ────────────────────────────────
    body = {
        "user_query": "我想了解" + QUESTION,
        "research_path": "insight",
        "target_count": 20,
        "account_id": None,
        "use_creator_memory": False,
    }
    r = client.post("/local-crawl/previews", json=body)
    print("[baseline] preview http:", r.status_code, flush=True)
    if r.status_code != 200:
        out["preview_error"] = r.text[:2000]
        return
    preview = r.json()
    brief = dict(preview["research_brief"])
    brief["creation_goal"] = ""
    out["brief"] = {
        "subject": brief.get("subject"),
        "task_goal": brief.get("task_goal"),
        "search_keywords": brief.get("search_keywords"),
        "confidence": brief.get("confidence"),
        "relevance_terms": brief.get("relevance_terms"),
        "aliases": brief.get("aliases"),
    }
    out["effective_keywords"] = preview.get("effective_keywords") or []
    out["keyword_count"] = len(out["effective_keywords"])
    print("[baseline] keywords:", out["effective_keywords"], flush=True)

    # ── 3. brief 落盘（否则报告永远出不来）────────────────────────────
    r = client.patch(
        f"/research-sessions/{sid}",
        json={
            "research_brief": brief,
            "stage": "brief_ready",
            "crawl_preview": {
                "preview_id": preview["preview_id"],
                "scope_fingerprint": preview["scope_fingerprint"],
                "composed_query": preview.get("composed_query") or "",
                "effective_keywords": preview.get("effective_keywords") or [],
                "scope_body": body,
                "expires_at": preview.get("expires_at"),
            },
        },
    )
    assert r.status_code == 200, r.text

    # ── 4. **真实采集** ──────────────────────────────────────────────
    print("[baseline] 启动真实采集（Playwright + 真实小红书）…", flush=True)
    t0 = time.time()
    r = client.post(
        "/local-crawl/runs",
        json={
            "preview_id": preview["preview_id"],
            "scope_fingerprint": preview["scope_fingerprint"],
            "research_path": "insight",
            "user_query": "我想了解" + QUESTION,
            "scope_body": body,
        },
    )
    assert r.status_code == 200, r.text
    run_id = r.json()["run_id"]
    out["run_id"] = run_id
    print("[baseline] run_id:", run_id, flush=True)

    # ── 5. 轮询到终态（**同事件循环内**，`client.get` 不阻塞后台任务）─────
    deadline = time.time() + DEADLINE_SEC
    final = None
    while time.time() < deadline:
        rr = client.get(f"/local-crawl/runs/{run_id}")
        if rr.status_code == 200:
            final = rr.json()
            st = final.get("status")
            print(
                "[baseline] stage=%s status=%s recalled=%s deep=%s" % (
                    final.get("stage"),
                    st,
                    (final.get("progress") or {}).get("recalled"),
                    (final.get("progress") or {}).get("deep_fetched"),
                ),
                flush=True,
            )
            if st in ("succeeded", "partial", "failed", "interrupted"):
                break
        time.sleep(3.0)
    out["crawl_seconds"] = round(time.time() - t0, 1)
    out["run_status"] = (final or {}).get("status")
    out["run_stage"] = (final or {}).get("stage")
    out["run_error"] = (final or {}).get("error")
    out["run_progress"] = (final or {}).get("progress")
    print(
        "[baseline] run done: status=%s %ss"
        % (out["run_status"], out["crawl_seconds"]),
        flush=True,
    )

    # ── 6. 读取漏斗（result.json 是唯一来源）──────────────────────────
    rec = load_run(run_id)
    result = (rec or {}).get("result") or {}
    bu = result.get("budget_used") or {}
    out["funnel"] = {
        "candidate_funnel": bu.get("candidate_funnel"),
        "keyword_pool_stats": bu.get("keyword_pool_stats"),
        "keyword_coverage": bu.get("keyword_coverage"),
        "round_robin_allocation": bu.get("round_robin_allocation"),
        "material_gate": _trim_gate(bu.get("material_gate")),
        "comment_fetch": _trim_comments(bu.get("comment_fetch")),
        "comment_analysis": bu.get("comment_analysis"),
        "candidate_pool_target": bu.get("candidate_pool_target"),
        "dropped_keywords": bu.get("dropped_keywords"),
        "body_prefetch": bu.get("body_prefetch"),
        "stage_timings_ms": bu.get("stage_timings_ms"),
        "metrics_unknown_notes": bu.get("metrics_unknown_notes"),
    }
    out["counts"] = {
        "recalled": result.get("recalled"),
        "preranked": result.get("preranked"),
        "deep_fetched": result.get("deep_fetched"),
        "count": result.get("count"),
        "items": len(result.get("items") or []),
        "used_keywords": result.get("used_keywords"),
        "effective_search_keywords": result.get("effective_search_keywords"),
        "research_status": result.get("research_status"),
    }
    gate = bu.get("material_gate") or {}
    for k in (
        "v7_selected_count",
        "rejected_count",
        "over_cap_count",
        "gate_rejected_count",
        "all_failed",
    ):
        out["counts"]["gate_" + k] = gate.get(k)

    reasons = Counter()
    for rej in (gate.get("rejects") or [])[:500]:
        reasons[str(rej.get("reason"))] += 1
    out["v7_reject_reasons"] = dict(reasons)

    # ── 7. 评论完整性实测（从落盘的 Bundle 反查）──────────────────────
    out["comment_audit"] = _audit_comments(result)

    # ── 8. 材料同步 + 进 LLM 的量 ───────────────────────────────────
    r = client.post(
        f"/research-sessions/{sid}/sync-run-materials",
        json={"run_id": run_id, "merge": True, "crawl_phase": "exploratory"},
    )
    out["sync_status"] = r.status_code
    out["sync_error"] = (r.text or "")[:500] if r.status_code != 200 else ""
    sess = session_store.load_session(sid) or {}
    refs = sess.get("material_refs") or {}
    out["material_refs"] = {
        "note_ids_count": len(refs.get("note_ids") or []),
        "note_ids": (refs.get("note_ids") or [])[:20],
        "run_ids": refs.get("run_ids") or [],
    }

    # 模拟综合器实际会看到的量（复用真实常量，不改代码）
    from app.services.research.research_synthesis import _MAX_COMMENTS_SHOWN

    llm_notes = []
    for nid in (refs.get("note_ids") or []):
        bp = ROOT / "data" / "raw" / "notes" / f"{nid}.json"
        if not bp.is_file():
            continue
        b = json.loads(bp.read_text(encoding="utf-8"))
        raw = b.get("comments_raw") or []
        llm_notes.append(
            {
                "note_id": nid,
                "platform_comments": (b.get("meta_metrics") or {}).get("comments"),
                "stored_comments": len(raw),
                "shown_to_llm": min(len(raw), _MAX_COMMENTS_SHOWN),
                "has_snapshot": bool(b.get("comment_snapshot")),
            }
        )
    out["llm_input"] = {
        "_max_comments_shown": _MAX_COMMENTS_SHOWN,
        "notes": llm_notes,
        "total_stored": sum(x["stored_comments"] for x in llm_notes),
        "total_shown": sum(x["shown_to_llm"] for x in llm_notes),
        "total_platform": sum((x["platform_comments"] or 0) for x in llm_notes),
    }
    print(
        "[baseline] 评论: 平台 %s / 存储 %s / 进LLM %s"
        % (
            out["llm_input"]["total_platform"],
            out["llm_input"]["total_stored"],
            out["llm_input"]["total_shown"],
        ),
        flush=True,
    )


def _trim_gate(gate: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not gate:
        return None
    keep = (
        "evaluated_count,selected_count,v7_selected_count,rejected_count,"
        "high_count,medium_count,low_count,incomplete_count,failed_count,"
        "over_cap_count,unknown_metrics_count,all_failed,"
        "min_likes,min_favorites,min_comments,max_n,target_count,prompt_version"
    ).split(",")
    return {k: gate.get(k) for k in keep if k in gate}


def _trim_comments(cf: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not cf:
        return None
    keep = (
        "candidates,attempted,ok,failed,empty,merged,new_comments,"
        "skipped_budget,skipped_by_guard,session_guard,elapsed_sec"
    ).split(",")
    out = {k: cf.get(k) for k in keep if k in cf}
    per = cf.get("per_note") or []
    out["per_note"] = [
        {
            "ok": p.get("ok"),
            "mode": p.get("mode"),
            "count": p.get("count"),
            "merged_total": p.get("merged_total"),
            "error": (p.get("error") or "")[:160],
        }
        for p in per
    ]
    return out


def _audit_comments(result: Dict[str, Any]) -> Dict[str, Any]:
    """从真实落盘的 Bundle 反查评论采集完整性。"""
    notes_dir = ROOT / "data" / "raw" / "notes"
    ids: List[str] = []
    for it in result.get("items") or []:
        url = str(it.get("url") or "")
        if "/explore/" in url or "/discovery/item/" in url or "/search_result/" in url:
            nid = url.split("/")[-1].split("?")[0]
            if nid:
                ids.append(nid)
    rows = []
    for nid in ids[:25]:
        bp = notes_dir / f"{nid}.json"
        if not bp.is_file():
            continue
        b = json.loads(bp.read_text(encoding="utf-8"))
        raw = b.get("comments_raw") or []
        plat = (b.get("meta_metrics") or {}).get("comments")
        rows.append(
            {
                "note_id": nid,
                "platform_comments": plat,
                "stored_comments": len(raw),
                "coverage_ratio": (
                    round(len(raw) / plat, 3)
                    if isinstance(plat, int) and plat
                    else None
                ),
                "has_snapshot": bool(b.get("comment_snapshot")),
                "comment_entries_are_dict": sum(1 for c in raw if isinstance(c, dict)),
            }
        )
    stored = [r["stored_comments"] for r in rows]
    plat = [
        r["platform_comments"]
        for r in rows
        if isinstance(r["platform_comments"], int)
    ]
    return {
        "notes_with_comments": sum(1 for r in rows if r["stored_comments"] > 0),
        "notes_total": len(rows),
        "stored_median": sorted(stored)[len(stored) // 2] if stored else None,
        "stored_max": max(stored) if stored else None,
        "platform_median": sorted(plat)[len(plat) // 2] if plat else None,
        "rows": rows,
    }


def _dump(out: Dict[str, Any]) -> None:
    ts = time.strftime("%Y%m%d_%H%M%S")
    d = ROOT / "data" / "debug" / "baseline"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"insight_baseline_{ts}.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[baseline] 落盘:", p, flush=True)


if __name__ == "__main__":
    main()
