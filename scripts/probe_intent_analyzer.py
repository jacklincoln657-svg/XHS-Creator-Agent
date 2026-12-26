"""
独立探测：意图分析（不挂检索主流程）

用法（项目根 + .venv）：
  python scripts/probe_intent_analyzer.py              # 只跑 Schema/门禁本地用例
  python scripts/probe_intent_analyzer.py --live       # 真调 LLM（需 OPENAI_*）
  python scripts/probe_intent_analyzer.py --live --account reading_account.example
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.models.schemas import ResearchBrief  # noqa: E402
from app.services.intent_analyzer import (  # noqa: E402
    IntentAnalysisError,
    RetrievalGateError,
    analyze_intent,
    brief_allows_retrieval,
    load_account_profile,
    run_with_retrieval_gate,
)

CASES = [
    {
        "id": "ambiguous_sanin",
        "query": "萨宁",
        "expect_status": "needs_clarification",
        "note": "歧义输入：应确认，不允许开搜",
    },
    {
        "id": "clear_novel",
        "query": "小说《萨宁》，作者阿尔志跋绥夫",
        "expect_status": "ready",
        "note": "明确对象：文学领域 Brief",
    },
    {
        "id": "clear_goal_reviews",
        "query": "找小说《萨宁》的读者评价",
        "expect_status": "ready",
        "note": "明确目标：检索词应偏读者评价",
    },
    {
        "id": "clear_exclude_esports",
        "query": "找小说《萨宁》的读者评价，不要电竞相关内容",
        "expect_status": "ready",
        "note": "明确排除：exclude 可含电竞",
    },
    {
        "id": "insufficient_work",
        "query": "帮我研究一下这个作品",
        "expect_status": "needs_clarification",
        "note": "信息不足：应追问作品是什么",
    },
]


def _local_gate_demos() -> list[dict]:
    """不依赖 LLM：验证门禁与 Schema。"""
    rows = []
    # 1) needs_clarification → 不得调用检索
    called = {"n": 0}

    def retrieve():
        called["n"] += 1
        return "SEARCHED"

    brief_clarify = ResearchBrief(
        status="needs_clarification",
        clarifying_question="你指的是小说《萨宁》，还是其他同名对象？",
        ambiguity_notes="可能指小说/电竞选手等同名",
        confidence="low",
        need_user_confirm=True,
    )
    try:
        run_with_retrieval_gate(brief_clarify, retrieve)
        rows.append({"case": "gate_clarify", "ok": False, "error": "should have blocked"})
    except RetrievalGateError as e:
        rows.append(
            {
                "case": "gate_clarify",
                "ok": called["n"] == 0,
                "retrieve_called": called["n"],
                "error": str(e),
            }
        )

    # 2) 解析失败 → 不得调用
    called["n"] = 0
    try:
        run_with_retrieval_gate(None, retrieve, parse_error=ValueError("bad json"))
        rows.append({"case": "gate_parse_error", "ok": False})
    except RetrievalGateError:
        rows.append({"case": "gate_parse_error", "ok": called["n"] == 0, "retrieve_called": called["n"]})

    # 3) ready 完整 → 可调用
    called["n"] = 0
    brief_ready = ResearchBrief(
        status="ready",
        subject="小说《萨宁》（阿尔志跋绥夫）",
        domain="文学阅读",
        task_goal="搜集读者评价与相关讨论素材",
        search_keywords=["萨宁 小说", "萨宁 读后感", "阿尔志跋绥夫"],
        confidence="high",
        need_user_confirm=False,
    )
    out = run_with_retrieval_gate(brief_ready, retrieve)
    rows.append(
        {
            "case": "gate_ready",
            "ok": called["n"] == 1 and out == "SEARCHED",
            "retrieve_called": called["n"],
        }
    )

    # 4) ready 但缺 keywords → Schema 失败
    try:
        ResearchBrief(
            status="ready",
            subject="小说《萨宁》",
            domain="文学",
            task_goal="读者评价",
            search_keywords=[],
        )
        rows.append({"case": "schema_ready_no_keywords", "ok": False})
    except Exception as e:
        rows.append({"case": "schema_ready_no_keywords", "ok": True, "error": str(e)[:200]})

    # 5) clarify 却带 exclude → Schema 失败
    try:
        ResearchBrief(
            status="needs_clarification",
            clarifying_question="你指的是哪一个萨宁？",
            exclude_terms=["电竞"],
        )
        rows.append({"case": "schema_clarify_with_exclude", "ok": False})
    except Exception as e:
        rows.append(
            {"case": "schema_clarify_with_exclude", "ok": True, "error": str(e)[:200]}
        )

    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="真调 LLM")
    parser.add_argument(
        "--account",
        default="",
        help="账号 id 或 example 文件名 stem，如 reading_account.example",
    )
    args = parser.parse_args()

    out_dir = ROOT / "data" / "debug" / "intent"
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    local = _local_gate_demos()
    payload: dict = {
        "ts": ts,
        "mode": "live" if args.live else "local",
        "local_gate_tests": local,
        "cases": [],
    }

    if not args.live:
        payload["hint"] = "加 --live 才会把用例送给 LLM"
        path = out_dir / f"probe_local_{ts}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        print(f"\n已写入 {path}")
        return

    account_id = args.account.strip() or None
    profile = load_account_profile(account_id) if account_id else None
    # 允许直接指向 example
    if profile is None and account_id and "example" in account_id:
        profile = load_account_profile(
            path=ROOT / "data" / "accounts" / f"{account_id}.yaml"
        )

    for case in CASES:
        row: dict = {
            "id": case["id"],
            "query": case["query"],
            "expect_status": case["expect_status"],
            "note": case["note"],
        }
        retrieve_called = {"n": 0}

        def retrieve():
            retrieve_called["n"] += 1
            return {"mock_search": True, "query": case["query"]}

        try:
            brief = analyze_intent(
                case["query"],
                account_profile=profile,
                temperature=0.2,
            )
            row["brief"] = brief.model_dump()
            row["status_match"] = brief.status == case["expect_status"]
            row["allows_retrieval"] = brief_allows_retrieval(brief)
            try:
                run_with_retrieval_gate(brief, retrieve)
                row["gate"] = {
                    "blocked": False,
                    "retrieve_called": retrieve_called["n"],
                }
            except RetrievalGateError as ge:
                row["gate"] = {
                    "blocked": True,
                    "retrieve_called": retrieve_called["n"],
                    "error": str(ge),
                }
            # 验收：expect clarify → 必须 blocked 且未调用检索
            if case["expect_status"] == "needs_clarification":
                row["gate_ok"] = (
                    row["gate"]["blocked"] is True and retrieve_called["n"] == 0
                )
            else:
                row["gate_ok"] = (
                    brief.status == "ready"
                    and row["gate"]["blocked"] is False
                    and retrieve_called["n"] == 1
                )
        except IntentAnalysisError as e:
            row["error"] = str(e)
            try:
                run_with_retrieval_gate(None, retrieve, parse_error=e)
                row["gate_ok"] = False
            except RetrievalGateError:
                row["gate"] = {"blocked": True, "retrieve_called": retrieve_called["n"]}
                row["gate_ok"] = retrieve_called["n"] == 0

        payload["cases"].append(row)
        print(
            f"[{case['id']}] status={row.get('brief', {}).get('status') or 'ERR'} "
            f"gate_ok={row.get('gate_ok')} retrieve={retrieve_called['n']}",
            flush=True,
        )

    path = out_dir / f"probe_live_{ts}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    # 便捷别名
    (out_dir / "probe_live_latest.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"\n已写入 {path}")


if __name__ == "__main__":
    main()
