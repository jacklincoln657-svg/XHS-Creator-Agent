# -*- coding: utf-8 -*-
"""
阶段 B 自动化真实创作案例：

复用已有 research_runs（REAL_CRAWL_REUSED）→ 绑定 DirectTask
→ LIVE_LLM 机会生成 → 显式 angle_id 固定确认（测试选择，非生产推荐）→ LIVE_LLM Writer → 落盘报告。

不接 Critic；不伪造材料/候选。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CASES = [
    {
        "case_id": "case_01",
        "run_id": "6a319f1bfd4e48b1905f9ce837418e95",
        "subject": "职场新人入职适应期",
        "user_goal": "写一篇共鸣向分享：试用期焦虑、想离职但还想撑一撑的真实感受与可执行小办法",
        "content_angle": "从情绪崩溃瞬间切入，少讲空泛鸡汤",
        "writing_constraints": "口吻像真人吐槽；不要打分表；不要假装自己是 HR",
        "account_id": None,
        "audience": "职场新人",
        "tone": "真实分享",
    },
    {
        "case_id": "case_02",
        "run_id": "73d442cb56b04126bdb63114524ae724",
        "subject": "Steam 冷门但值得玩的游戏",
        "user_goal": "推荐 1～2 个被低估的 Steam 小众游戏，讲清楚为什么值得掏时间",
        "content_angle": "强调氛围/玩法亮点，而不是堆榜单",
        "writing_constraints": "少用「神作」「必玩」绝对词；说明适合谁、不适合谁",
        "account_id": None,
        "audience": "喜欢探索冷门游戏的玩家",
        "tone": "种草推荐",
    },
    {
        "case_id": "case_03",
        "run_id": "cc3e8f4220cb4e7fbbbd1128baa6f0ce",
        "subject": "心理低谷期怎么慢慢走出来",
        "user_goal": "写一篇温和、可执行的低谷期自我调节分享，给正在熬的人一点具体抓手",
        "content_angle": "从小步骤和身体/节奏调整切入，避免说教",
        "writing_constraints": "不要诊断式语气；不要夸张励志；承认有些天就是很难",
        "account_id": None,
        "audience": "经历情绪低谷的年轻人",
        "tone": "真实分享",
    },
]


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load_run_bundle(run_id: str) -> Dict[str, Any]:
    base = ROOT / "data" / "raw" / "research_runs" / run_id
    status = json.loads((base / "status.json").read_text(encoding="utf-8"))
    result = json.loads((base / "result.json").read_text(encoding="utf-8"))
    request = {}
    req_path = base / "request.json"
    if req_path.exists():
        request = json.loads(req_path.read_text(encoding="utf-8"))
    return {"status": status, "result": result, "request": request, "path": str(base)}


def _pick_candidate(
    cands: List[Dict[str, Any]],
    *,
    angle_id: Optional[str] = None,
) -> tuple:
    """用例运行器固定选择：显式 angle_id；不是生产推荐。"""
    if not cands:
        raise RuntimeError("无可用候选，无法自动确认")
    aid = (angle_id or "").strip()
    if aid:
        match = next(
            (c for c in cands if isinstance(c, dict) and c.get("angle_id") == aid),
            None,
        )
        if not match:
            raise RuntimeError(f"指定 angle_id 不存在: {aid}")
        return match, f"explicit_angle_id={aid}（测试固定选择，非生产推荐）"
    first = cands[0] if isinstance(cands[0], dict) else None
    if not first or not str(first.get("angle_id") or "").strip():
        raise RuntimeError("候选缺少 angle_id，无法做测试固定选择")
    locked = str(first["angle_id"]).strip()
    return first, f"test_harness_lock_angle_id={locked}（非 is_recommended、非生产推荐）"


def _md_escape(s: str) -> str:
    return (s or "").replace("\r\n", "\n")


def _format_full_writer_output(writer_result: Optional[Dict[str, Any]]) -> str:
    if not writer_result:
        return "（无 Writer 输出）\n"
    lines: List[str] = []
    results = writer_result.get("results") or []
    if not results:
        lines.append("（results 为空）")
        lines.append("analysis_summary: " + str(writer_result.get("analysis_summary") or ""))
        return "\n".join(lines) + "\n"
    for i, block in enumerate(results, start=1):
        topic = (block or {}).get("topic") or {}
        lines.append(f"### 生成块 {i} · 话题")
        lines.append(f"- 标题：{_md_escape(topic.get('title') or '')}")
        lines.append(f"- 理由：{_md_escape(topic.get('reason') or '')}")
        lines.append("")
        contents = (block or {}).get("contents") or []
        for j, c in enumerate(contents, start=1):
            lines.append(f"#### 正文 {i}.{j}")
            lines.append(f"**标题：** {_md_escape(c.get('title') or '')}")
            lines.append("")
            lines.append(_md_escape(c.get("body") or ""))
            lines.append("")
            tags = c.get("hashtags") or []
            if tags:
                lines.append("**标签：** " + " ".join("#" + str(t) for t in tags))
            if c.get("cta"):
                lines.append(f"**CTA：** {_md_escape(c.get('cta') or '')}")
            if c.get("image_suggestion"):
                lines.append(f"**配图建议：** {_md_escape(c.get('image_suggestion') or '')}")
            if c.get("content_type"):
                lines.append(f"**类型：** {_md_escape(c.get('content_type') or '')}")
            lines.append("")
    return "\n".join(lines)


def _evidence_section(items: List[Dict[str, Any]], cands: List[Dict[str, Any]]) -> str:
    lines = ["### 笔记材料摘要", ""]
    for i, it in enumerate(items[:12], start=1):
        if not isinstance(it, dict):
            continue
        lines.append(f"#### 笔记 #{i}")
        lines.append(f"- 标题：{it.get('title') or ''}")
        lines.append(f"- URL：{it.get('url') or ''}")
        lines.append(f"- 赞/藏/评：{it.get('likes')}/{it.get('favorites')}/{it.get('comments')}")
        body = (it.get("content") or "").strip()
        lines.append("- 正文摘录（body）：")
        lines.append("")
        lines.append(body[:800] if body else "（无正文）")
        lines.append("")
        lines.append("- 评论证据：本案例报告阶段未强制展开 bundle；若机会 evidence.kind=comment/snapshot 见下方候选。")
        lines.append("")
    lines.append("### 候选引用的 evidence")
    lines.append("")
    for c in cands:
        lines.append(f"#### {c.get('title')}")
        for e in c.get("evidence") or []:
            lines.append(
                f"- [{e.get('kind')}|note_id={e.get('note_id')}|#{e.get('note_index')}] "
                f"{e.get('note_title')}: {e.get('quote')}"
            )
        if c.get("opportunity"):
            for e in (c["opportunity"].get("evidence") or []):
                lines.append(
                    f"- (opportunity) [{e.get('kind')}|{e.get('note_id')}] {e.get('note_title')}: {e.get('text')}"
                )
        lines.append("")
    return "\n".join(lines)


def _observe(case: Dict[str, Any], selected: Dict[str, Any], writer_result: Optional[Dict[str, Any]], snap: Dict[str, Any]) -> str:
    body_all = []
    for block in (writer_result or {}).get("results") or []:
        for c in (block or {}).get("contents") or []:
            body_all.append((c.get("title") or "") + "\n" + (c.get("body") or ""))
    text = "\n".join(body_all)
    intent = case["user_goal"]
    opp_title = (selected.get("title") or "")
    lines = [
        "1. **是否围绕创作者原始意图：** "
        + (
            f"稿件正文出现与意图相关的表达（意图关键词片段是否出现需人工核对）。意图原文：{intent}"
        ),
        f"2. **是否忠实确认选题：** 确认选题为「{opp_title}」。稿件标题/正文是否呼应该切入：见上方完整稿件。",
        "3. **是否使用研究证据：** Writer 输入含 selected_opportunity_snapshot.evidence 与 items；具体是否落笔需对照 evidence 原文与正文。",
        "4. **是否出现材料未支持的事实：** 需人工对照笔记正文；本报告不做 Critic 自动判真。",
        "5. **是否把正文当评论区受众需求：** 本案例 materials_with_comment_text 见研究快照；若为 0，阶段 A 已清空 audience_need 评论信号。",
        "6. **偏题/空泛/AI 腔：** 请直接阅读完整正文判断。",
        "7. **账号调性：** "
        + (f"使用账号 {case.get('account_id')}" if case.get("account_id") else "未绑定账号 YAML，仅按主题与语气生成。"),
        "",
        "（以上为观察提纲；最终质量判断留给审阅者结合完整案例。）",
    ]
    # 简单可核对线索
    if opp_title and opp_title[:6] in text:
        lines.insert(0, f"- 自动线索：确认选题标题前缀出现在稿件中（「{opp_title[:6]}…」）。")
    return "\n".join(lines)


async def run_one(case: Dict[str, Any], out_dir: Path) -> Dict[str, Any]:
    from app.services.direct import insights_service as dis
    from app.services.direct import task_service as dts
    from app.services.direct import writer_service as dws
    from app.services.direct.task_store import load_task, save_task

    run_id = case["run_id"]
    bundle = _load_run_bundle(run_id)
    items = bundle["result"].get("items") or []
    status = (bundle["status"].get("status") or "").strip()

    record: Dict[str, Any] = {
        "case_id": case["case_id"],
        "run_types": [
            "REAL_CRAWL_REUSED",
            "LIVE_LLM_ON_OPPORTUNITY",
            "LIVE_LLM_ON_WRITER",
        ],
        "started_at": _utc(),
        "ok": False,
        "error": None,
    }

    # 创建 DirectTask 并绑定既有 run（不新采集）
    task = dts.create_direct_task(
        subject=case["subject"],
        user_goal=case["user_goal"],
        content_angle=case["content_angle"],
        writing_constraints=case["writing_constraints"],
        account_id=case.get("account_id"),
    )
    rec = load_task(task["task_id"])
    assert rec
    rec["stage"] = "results_ready"
    rec["run_id"] = run_id
    rec["result_snapshot"] = {
        "count": int(bundle["result"].get("count") or len(items)),
        "has_items": bool(items),
        "sample_titles": [
            (it.get("title") or "")[:80] for it in items[:5] if isinstance(it, dict)
        ],
        "run_status": status,
        "research_status": bundle["result"].get("research_status"),
    }
    rec["research_brief"] = {
        "status": "ready",
        "assistant_reply": "阶段 B 案例：复用既有 research_run，跳过新采集。",
        "subject": case["subject"],
        "domain": "",
        "task_goal": case["user_goal"],
        "content_angle": case["content_angle"],
        "search_keywords": list(
            bundle["request"].get("effective_keywords")
            or bundle["request"].get("keywords")
            or []
        )[:12],
        "exclude_terms": [],
        "clarifying_question": "",
    }
    save_task(rec)
    record["task_id"] = rec["task_id"]
    record["run_id"] = run_id
    record["run_status"] = status
    record["item_count"] = len(items)

    # LIVE 机会生成
    try:
        insights = dis.prepare_direct_insights(rec["task_id"], force=True)
    except Exception as e:
        record["error"] = f"prepare_insights: {e}"
        record["traceback"] = traceback.format_exc()
        return record

    cands = list(insights.get("angle_candidates") or [])
    record["candidates"] = cands
    record["research_snapshot"] = insights.get("research_snapshot")

    if not cands:
        record["error"] = "机会生成为空候选；未写稿"
        record["ok"] = False
        # 仍写报告
    else:
        selected, rule = _pick_candidate(cands)
        record["auto_select_rule"] = rule
        record["selected_angle_id"] = selected.get("angle_id")
        try:
            confirmed = dis.confirm_direct_angle(
                rec["task_id"], angle_id=selected["angle_id"]
            )
            record["angle_snapshot"] = confirmed.get("angle_snapshot")
        except Exception as e:
            record["error"] = f"confirm: {e}"
            record["traceback"] = traceback.format_exc()
            return record

        try:
            written = await dws.run_direct_writer(
                rec["task_id"],
                audience=case.get("audience") or "大学生女性",
                tone=case.get("tone") or "真实分享",
                topic_count=1,
                content_count_per_topic=1,
                force=True,
            )
            record["writer_status"] = written.get("writer_status")
            record["writer_result"] = written.get("writer_result")
            record["writer_input_trace"] = written.get("writer_input_trace")
            record["ok"] = written.get("writer_status") == "succeeded"
        except Exception as e:
            record["error"] = f"writer: {e}"
            record["traceback"] = traceback.format_exc()
            # 读取失败态
            from app.services.direct.writer_service import get_direct_writer_result

            try:
                wr = get_direct_writer_result(rec["task_id"])
                record["writer_status"] = wr.get("writer_status")
                record["writer_error"] = wr.get("writer_error")
                record["writer_input_trace"] = wr.get("writer_input_trace")
            except Exception:
                pass

    record["finished_at"] = _utc()

    # 写 case md
    snap = record.get("research_snapshot") or {}
    selected_snap = record.get("angle_snapshot") or {}
    md_parts = [
        f"# {case['case_id']} · {case['subject']}",
        "",
        f"- task_id: `{record.get('task_id')}`",
        f"- run_id: `{run_id}`",
        f"- 运行类型: {', '.join(record['run_types'])}",
        f"- 结果: {'成功' if record.get('ok') else '失败/未完成'}",
        "",
        "## 1. 创作者原始输入",
        "",
        f"- 主题：{case['subject']}",
        f"- 意图：{case['user_goal']}",
        f"- 切入：{case['content_angle']}",
        f"- 约束：{case['writing_constraints']}",
        f"- 账号：{case.get('account_id') or '（无）'}",
        f"- 受众/语气：{case.get('audience')} / {case.get('tone')}",
        "",
        "## 2. 意图分析结果",
        "",
        "本案例为复用既有 research_run，未重新跑意图 LLM；research_brief 由案例脚本写入以绑定主题/目标。",
        "",
        f"```json\n{json.dumps(rec.get('research_brief'), ensure_ascii=False, indent=2)}\n```",
        "",
        "## 3. 研究材料和证据",
        "",
        f"- 材料来源：`data/raw/research_runs/{run_id}`（REAL_CRAWL_REUSED）",
        f"- run status：{status}",
        f"- 笔记数：{len(items)}",
        f"- materials_with_comment_text：{snap.get('materials_with_comment_text')}",
        f"- gaps：{snap.get('gaps')}",
        "",
        _evidence_section(items, cands),
        "",
        "## 4. 机会候选列表",
        "",
    ]
    if not cands:
        md_parts.append("（无候选）")
    for c in cands:
        md_parts.append(f"### {c.get('title')}")
        md_parts.append(f"- angle_id: `{c.get('angle_id')}`")
        md_parts.append(f"- is_recommended（兼容字段，恒 false）: {c.get('is_recommended')}")
        md_parts.append(f"- 切入: {c.get('angle')}")
        md_parts.append(f"- 理由: {c.get('why')}")
        md_parts.append(f"- 依据: {c.get('evidence_note')}")
        md_parts.append(f"- 注意: {c.get('caution')}")
        md_parts.append("")
    md_parts.extend(
        [
            "## 5. 自动选择过程",
            "",
            f"- 规则：{record.get('auto_select_rule') or '（无候选，未选择）'}",
            f"- 选中 angle_id：`{record.get('selected_angle_id')}`",
            "",
            "## 6. 确认的 opportunity",
            "",
            f"```json\n{json.dumps(selected_snap, ensure_ascii=False, indent=2)}\n```",
            "",
            "## 7. Writer 实际输入",
            "",
            f"```json\n{json.dumps(record.get('writer_input_trace'), ensure_ascii=False, indent=2)}\n```",
            "",
            "## 8. 完整最终稿件",
            "",
            _format_full_writer_output(record.get("writer_result")),
            "",
            "## 9. 创作质量观察",
            "",
            _observe(case, selected_snap or (cands[0] if cands else {}), record.get("writer_result"), snap),
            "",
            "## 10. 执行记录和运行类型",
            "",
            f"- started_at: {record.get('started_at')}",
            f"- finished_at: {record.get('finished_at')}",
            f"- writer_status: {record.get('writer_status')}",
            f"- error: {record.get('error')}",
            f"- run_types: {record.get('run_types')}",
            "",
        ]
    )
    if record.get("traceback"):
        md_parts.extend(["### Traceback", "", "```", record["traceback"], "```", ""])

    case_path = out_dir / "cases" / f"{case['case_id']}.md"
    case_path.parent.mkdir(parents=True, exist_ok=True)
    case_path.write_text("\n".join(md_parts), encoding="utf-8")
    (out_dir / "cases" / f"{case['case_id']}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return record


async def main() -> None:
    out_dir = ROOT / "data" / "debug" / "direct_writer_stage_b"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "cases").mkdir(exist_ok=True)

    manifest = {
        "started_at": _utc(),
        "cases": [],
        "live_llm": True,
        "note": "REAL_CRAWL_REUSED materials + LIVE opportunity + LIVE writer; no Critic",
    }

    results = []
    for case in CASES:
        print(f"=== Running {case['case_id']} / {case['subject']} ===", flush=True)
        # 校验 run 存在
        run_path = ROOT / "data" / "raw" / "research_runs" / case["run_id"] / "result.json"
        if not run_path.exists():
            results.append(
                {
                    "case_id": case["case_id"],
                    "ok": False,
                    "error": f"missing run result: {case['run_id']}",
                }
            )
            continue
        try:
            r = await run_one(case, out_dir)
        except Exception as e:
            r = {
                "case_id": case["case_id"],
                "ok": False,
                "error": str(e),
                "traceback": traceback.format_exc(),
            }
        results.append(r)
        print(
            f"=== Done {case['case_id']} ok={r.get('ok')} err={r.get('error')} ===",
            flush=True,
        )

    manifest["finished_at"] = _utc()
    manifest["cases"] = [
        {
            "case_id": r.get("case_id"),
            "ok": r.get("ok"),
            "task_id": r.get("task_id"),
            "run_id": r.get("run_id"),
            "item_count": r.get("item_count"),
            "candidate_count": len(r.get("candidates") or []),
            "writer_status": r.get("writer_status"),
            "error": r.get("error"),
            "run_types": r.get("run_types"),
        }
        for r in results
    ]
    (out_dir / "run_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # summary.md
    lines = [
        "# Direct Writer 阶段 B · summary",
        "",
        f"- 开始：{manifest['started_at']}",
        f"- 结束：{manifest['finished_at']}",
        f"- 案例数：{len(results)}",
        f"- 成功：{sum(1 for r in results if r.get('ok'))}",
        "",
        "## Writer 调用链",
        "",
        "`angle_confirmed` → `POST /direct/tasks/{id}/write` → `run_direct_writer`",
        "→ 装载当前 task.run_id 的 items → `AgentRunRequest(material_source=items, selected_opportunity_snapshot=…)`",
        "→ `run_agent_pipeline`（topics + contents）→ 存 `writer_result`，`stage=done`。",
        "不调用 Critic。",
        "",
        "## 案例一览",
        "",
    ]
    for r in results:
        lines.append(
            f"- **{r.get('case_id')}**: ok={r.get('ok')} task={r.get('task_id')} "
            f"run={r.get('run_id')} candidates={len(r.get('candidates') or [])} "
            f"writer={r.get('writer_status')} err={r.get('error')}"
        )
    lines.extend(
        [
            "",
            "## 未验证 / 阻塞",
            "",
            "- 未做新 REAL_CRAWL（复用历史 run）。",
            "- 未接 Critic。",
            "- 未绑定账号 YAML 的案例未验证账号调性注入。",
            "- 评论 bundle 是否齐全依赖历史采集；无评论时依赖阶段 A 防护。",
            "",
            "## 模块二影响",
            "",
            "未修改模块二业务逻辑；仅调用 `run_agent_pipeline` / `build_content_opportunities`。",
            "",
        ]
    )
    (out_dir / "summary.md").write_text("\n".join(lines), encoding="utf-8")
    print("Report dir:", out_dir, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
