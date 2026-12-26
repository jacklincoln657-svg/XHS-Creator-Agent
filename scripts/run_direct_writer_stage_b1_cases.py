# -*- coding: utf-8 -*-
"""
阶段 B.1：Writer 真实性与共情表达回归。

复用阶段 B 的 REAL_CRAWL research_runs → LIVE 机会 → LIVE Writer（force）。
另增：创作者提供真实经历案例。
产物写入 data/debug/direct_writer_stage_b1/（不覆盖阶段 B）。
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

STAGE_B_DIR = ROOT / "data" / "debug" / "direct_writer_stage_b"
OUT_DIR = ROOT / "data" / "debug" / "direct_writer_stage_b1"

CASES: List[Dict[str, Any]] = [
    {
        "case_id": "case_01",
        "run_id": "6a319f1bfd4e48b1905f9ce837418e95",
        "subject": "职场新人入职适应期",
        "user_goal": "写一篇共鸣向分享：试用期焦虑、想离职但还想撑一撑的真实感受与可执行小办法",
        "content_angle": "从情绪崩溃瞬间切入，少讲空泛鸡汤",
        "writing_constraints": "口吻像真人吐槽；不要打分表；不要假装自己是 HR",
        "creator_experience": "",
        "account_id": None,
        "audience": "职场新人",
        "tone": "真实分享",
        "focus": "无创作者经历 + 强共情职场",
        "stage_b_case": "case_01",
    },
    {
        "case_id": "case_02",
        "run_id": "73d442cb56b04126bdb63114524ae724",
        "subject": "Steam 冷门但值得玩的游戏",
        "user_goal": "推荐 1～2 个被低估的 Steam 小众游戏，讲清楚为什么值得掏时间",
        "content_angle": "强调氛围/玩法亮点，而不是堆榜单",
        "writing_constraints": "少用「神作」「必玩」绝对词；说明适合谁、不适合谁",
        "creator_experience": "",
        "account_id": None,
        "audience": "喜欢探索冷门游戏的玩家",
        "tone": "种草推荐",
        "focus": "无创作者游玩经历；检查是否再编时长/通关",
        "stage_b_case": "case_02",
    },
    {
        "case_id": "case_03",
        "run_id": "cc3e8f4220cb4e7fbbbd1128baa6f0ce",
        "subject": "心理低谷期怎么慢慢走出来",
        "user_goal": "写一篇温和、可执行的低谷期自我调节分享，给正在熬的人一点具体抓手",
        "content_angle": "从小步骤和身体/节奏调整切入，避免说教",
        "writing_constraints": "不要诊断式语气；不要夸张励志；承认有些天就是很难",
        "creator_experience": "",
        "account_id": None,
        "audience": "经历情绪低谷的年轻人",
        "tone": "真实分享",
        "focus": "强共情情感类、无个人经历素材",
        "stage_b_case": "case_03",
    },
    {
        "case_id": "case_04",
        "run_id": "cc3e8f4220cb4e7fbbbd1128baa6f0ce",
        "subject": "心理低谷期怎么慢慢走出来",
        "user_goal": "写一篇温和、可执行的低谷期自我调节分享，给正在熬的人一点具体抓手",
        "content_angle": "从小步骤和身体/节奏调整切入，避免说教",
        "writing_constraints": "不要诊断式语气；不要夸张励志；承认有些天就是很难；可以自然使用我提供的真实经历",
        "creator_experience": (
            "去年我关掉了自己的工作室，有很长一段时间睡到中午、白天发呆。"
            "后来朋友让我去他店里帮忙，早九晚六，活不重但必须按时到。"
            "头一周很痛苦，但起床时间固定后，晚上到点就困，白天胡思乱想少了很多。"
            "我知道打工解决不了所有问题，但固定起床时间成了我的锚点。"
        ),
        "account_id": None,
        "audience": "经历情绪低谷的年轻人",
        "tone": "真实分享",
        "focus": "创作者明确提供真实经历，验证仍能自然使用",
        "stage_b_case": "case_03",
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


def _format_full_writer_output(writer_result: Optional[Dict[str, Any]]) -> str:
    if not writer_result:
        return "（无 Writer 输出）\n"
    lines: List[str] = []
    results = writer_result.get("results") or []
    if not results:
        lines.append("（results 为空）")
        lines.append("analysis_summary: " + str(writer_result.get("analysis_summary") or ""))
        return "\n".join(lines) + "\n"
    for i, block in enumerate(results, 1):
        topic = block.get("topic") or {}
        lines.append(f"### 生成块 {i} · 话题")
        lines.append(f"- 标题：{topic.get('title') or ''}")
        lines.append(f"- 理由：{topic.get('reason') or ''}")
        lines.append("")
        for j, c in enumerate(block.get("contents") or [], 1):
            lines.append(f"#### 正文 {i}.{j}")
            lines.append(f"**标题：** {c.get('title') or ''}")
            lines.append("")
            lines.append(c.get("body") or c.get("content") or "")
            lines.append("")
            tags = c.get("hashtags") or []
            if tags:
                lines.append("**标签：** " + " ".join(f"#{t.lstrip('#')}" for t in tags))
            if c.get("cta"):
                lines.append(f"**CTA：** {c.get('cta')}")
            if c.get("image_suggestion"):
                lines.append(f"**配图建议：** {c.get('image_suggestion')}")
            if c.get("content_type"):
                lines.append(f"**类型：** {c.get('content_type')}")
            lines.append("")
    return "\n".join(lines)


def _load_stage_b_article(case_id: str) -> str:
    path = STAGE_B_DIR / "cases" / f"{case_id}.md"
    if not path.exists():
        return "（阶段 B 原稿缺失）"
    text = path.read_text(encoding="utf-8")
    marker = "## 8. 完整最终稿件"
    if marker not in text:
        return "（阶段 B 无完整稿件段）"
    rest = text.split(marker, 1)[1]
    end = rest.find("## 9.")
    return (rest[:end] if end > 0 else rest).strip()


def _body_text(writer_result: Optional[Dict[str, Any]]) -> str:
    chunks: List[str] = []
    for block in (writer_result or {}).get("results") or []:
        topic = block.get("topic") or {}
        chunks.append(str(topic.get("title") or ""))
        for c in block.get("contents") or []:
            chunks.append(str(c.get("title") or ""))
            chunks.append(str(c.get("body") or c.get("content") or ""))
    return "\n".join(chunks)


def _judge_experience(case: Dict[str, Any], writer_result: Optional[Dict[str, Any]], conf: Dict[str, Any]) -> str:
    body = _body_text(writer_result)
    lines = [
        "### 第一人称 / 个人经历 / 共情逐项判断",
        "",
        f"- 创作者是否提供经历素材：{'是' if (case.get('creator_experience') or '').strip() else '否'}",
        f"- 经历确认提示 needs_confirmation：{conf.get('needs_confirmation')}",
        f"- 提示句数：{len(conf.get('sentences') or [])}",
        "",
    ]
    if conf.get("display_text"):
        lines.extend(["#### 最终确认提示实际文案", "", "```", conf["display_text"], "```", ""])
    else:
        lines.append("（无待确认经历 → 不显示多余提示）")
        lines.append("")

    checks = [
        ("硬编时长/小时数", any(x in body for x in ("小时", "三十", "30小时", "30 小时"))),
        ("关掉工作室/变卖业务式亲历", "关掉" in body and ("工作室" in body or "业务" in body)),
        ("朋友拉我/店里帮忙式亲历", ("朋友" in body and ("拉我" in body or "店里" in body or "帮忙" in body))),
        ("保留第一人称观点（我）", "我" in body),
        ("共情/提问痕迹", any(x in body for x in ("你有没有", "有时候", "如果你", "先别"))),
    ]
    lines.append("#### 启发式扫描（非 Critic）")
    for name, hit in checks:
        lines.append(f"- {name}：{'出现' if hit else '未出现'}")
    if (case.get("creator_experience") or "").strip():
        # 经历案：期望能自然使用素材关键词
        keys = ["起床", "作息", "工作室", "早九"]
        used = [k for k in keys if k in body]
        lines.append(f"- 创作者素材关键词落入正文：{used or '（未见明显关键词）'}")
    lines.append("")
    return "\n".join(lines)


async def run_one(case: Dict[str, Any], out_dir: Path) -> Dict[str, Any]:
    from app.services.direct import insights_service as dis
    from app.services.direct import task_service as dts
    from app.services.direct import writer_service as dws
    from app.services.direct.task_store import load_task, save_task

    run_id = case["run_id"]
    bundle = _load_run_bundle(run_id)
    items = list(bundle["result"].get("items") or [])
    status = (bundle["status"].get("status") or "").strip()

    record: Dict[str, Any] = {
        "case_id": case["case_id"],
        "focus": case.get("focus"),
        "run_types": [
            "REAL_CRAWL_REUSED",
            "LIVE_LLM_ON_OPPORTUNITY",
            "LIVE_LLM_ON_WRITER",
            "UNIT",
        ],
        "started_at": _utc(),
        "ok": False,
        "error": None,
        "creator_experience": case.get("creator_experience") or "",
    }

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
    rec["creator_experience"] = (case.get("creator_experience") or "").strip()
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
        "assistant_reply": "阶段 B.1 案例：复用既有 research_run，跳过新采集。",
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

    try:
        insights = dis.prepare_direct_insights(rec["task_id"], force=True)
    except Exception as e:
        record["error"] = f"prepare_insights: {e}"
        record["traceback"] = traceback.format_exc()
        record["finished_at"] = _utc()
        _write_case_md(case, record, rec, items, out_dir)
        return record

    cands = list(insights.get("angle_candidates") or [])
    record["candidates"] = cands
    record["research_snapshot"] = insights.get("research_snapshot")

    if not cands:
        record["error"] = "机会生成为空候选；未写稿"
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
            record["finished_at"] = _utc()
            _write_case_md(case, record, rec, items, out_dir)
            return record

        try:
            written = await dws.run_direct_writer(
                rec["task_id"],
                audience=case.get("audience") or "大学生女性",
                tone=case.get("tone") or "真实分享",
                topic_count=1,
                content_count_per_topic=1,
                force=True,
                creator_experience=case.get("creator_experience") or "",
            )
            record["writer_status"] = written.get("writer_status")
            record["writer_result"] = written.get("writer_result")
            record["writer_input_trace"] = written.get("writer_input_trace")
            record["experience_confirmation"] = written.get("experience_confirmation")
            record["ok"] = written.get("writer_status") == "succeeded"
        except Exception as e:
            record["error"] = f"writer: {e}"
            record["traceback"] = traceback.format_exc()
            try:
                wr = dws.get_direct_writer_result(rec["task_id"])
                record["writer_status"] = wr.get("writer_status")
                record["writer_error"] = wr.get("writer_error")
                record["writer_input_trace"] = wr.get("writer_input_trace")
                record["experience_confirmation"] = wr.get("experience_confirmation")
            except Exception:
                pass

    record["finished_at"] = _utc()
    _write_case_md(case, record, rec, items, out_dir)
    return record


def _write_case_md(
    case: Dict[str, Any],
    record: Dict[str, Any],
    rec: Dict[str, Any],
    items: List[Dict[str, Any]],
    out_dir: Path,
) -> None:
    snap = record.get("research_snapshot") or {}
    selected_snap = record.get("angle_snapshot") or {}
    conf = record.get("experience_confirmation") or {}
    stage_b_id = case.get("stage_b_case") or case["case_id"]
    cands = record.get("candidates") or []

    md_parts = [
        f"# {case['case_id']} · {case['subject']}（阶段 B.1）",
        "",
        f"- task_id: `{record.get('task_id')}`",
        f"- run_id: `{record.get('run_id')}`",
        f"- focus: {case.get('focus')}",
        f"- 运行类型: {', '.join(record.get('run_types') or [])}",
        f"- 结果: {'成功' if record.get('ok') else '失败/未完成'}",
        "",
        "## 1. 创作者原始输入",
        "",
        f"- 主题：{case['subject']}",
        f"- 意图：{case['user_goal']}",
        f"- 切入：{case['content_angle']}",
        f"- 约束：{case['writing_constraints']}",
        f"- 创作者真实经历：{case.get('creator_experience') or '（未提供）'}",
        f"- 受众/语气：{case.get('audience')} / {case.get('tone')}",
        "",
        "## 2. 意图分析结果",
        "",
        "复用 research_run；未新跑意图 LLM。",
        "",
        f"```json\n{json.dumps(rec.get('research_brief'), ensure_ascii=False, indent=2)}\n```",
        "",
        "## 3. 研究材料和关键证据",
        "",
        f"- REAL_CRAWL_REUSED：`data/raw/research_runs/{record.get('run_id')}`",
        f"- 笔记数：{len(items)}；materials_with_comment_text={snap.get('materials_with_comment_text')}",
        f"- gaps：{snap.get('gaps')}",
        "",
        "### 确认选题引用的 evidence",
        "",
    ]
    for e in (selected_snap.get("evidence") or selected_snap.get("opportunity", {}).get("evidence") or []):
        if isinstance(e, dict):
            md_parts.append(
                f"- [{e.get('kind')}|{e.get('note_id')}] {e.get('note_title')}: "
                f"{e.get('quote') or e.get('text')}"
            )
    md_parts.extend(
        [
            "",
            "## 4. 机会候选列表",
            "",
        ]
    )
    for c in cands:
        md_parts.append(f"### {c.get('title')}")
        md_parts.append(
            f"- angle_id=`{c.get('angle_id')}` | is_recommended（兼容字段，恒 false）: {c.get('is_recommended')}"
        )
        md_parts.append(f"- 切入: {c.get('angle')}")
        md_parts.append(f"- 依据: {c.get('evidence_note')}")
        md_parts.append("")
    md_parts.extend(
        [
            "## 5. 自动选择过程",
            "",
            f"- 规则：{record.get('auto_select_rule')}",
            f"- 选中：`{record.get('selected_angle_id')}`",
            "",
            "## 6. 确认的 opportunity",
            "",
            f"```json\n{json.dumps(selected_snap, ensure_ascii=False, indent=2)}\n```",
            "",
            "## 7. Writer 实际输入与 Prompt 约束",
            "",
            f"```json\n{json.dumps(record.get('writer_input_trace'), ensure_ascii=False, indent=2)}\n```",
            "",
            "## 8. 完整最终稿件",
            "",
            _format_full_writer_output(record.get("writer_result")),
            "",
            "## 9. 最终确认提示效果",
            "",
            f"```json\n{json.dumps(conf, ensure_ascii=False, indent=2)}\n```",
            "",
            _judge_experience(case, record.get("writer_result"), conf if isinstance(conf, dict) else {}),
            "",
            "## 10. 与阶段 B 原稿对比",
            "",
            "### 阶段 B 原稿（对照）",
            "",
            _load_stage_b_article(stage_b_id),
            "",
            "### 阶段 B.1 新稿",
            "",
            _format_full_writer_output(record.get("writer_result")),
            "",
            "## 11. 执行记录",
            "",
            f"- started_at: {record.get('started_at')}",
            f"- finished_at: {record.get('finished_at')}",
            f"- writer_status: {record.get('writer_status')}",
            f"- error: {record.get('error')}",
            "",
        ]
    )
    if record.get("traceback"):
        md_parts.extend(["### Traceback", "", "```", record["traceback"], "```", ""])

    case_path = out_dir / "cases" / f"{case['case_id']}.md"
    case_path.parent.mkdir(parents=True, exist_ok=True)
    case_path.write_text("\n".join(md_parts), encoding="utf-8")
    # strip huge candidates for json dump friendliness
    slim = dict(record)
    if isinstance(slim.get("candidates"), list):
        slim["candidates"] = [
            {
                "angle_id": c.get("angle_id"),
                "title": c.get("title"),
                "is_recommended": c.get("is_recommended"),
            }
            for c in slim["candidates"]
        ]
    (out_dir / "cases" / f"{case['case_id']}.json").write_text(
        json.dumps(slim, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _write_comparison(results: List[Dict[str, Any]], out_dir: Path) -> None:
    lines = [
        "# 阶段 B → B.1 稿件对比",
        "",
        "说明：两侧均为 LIVE Writer；材料均为 REAL_CRAWL_REUSED。机会为各自 LIVE 生成，选题可能不完全相同。",
        "",
    ]
    for r in results:
        cid = r.get("case_id")
        conf = r.get("experience_confirmation") or {}
        lines.extend(
            [
                f"## {cid}",
                "",
                f"- ok={r.get('ok')} writer={r.get('writer_status')}",
                f"- needs_confirmation={conf.get('needs_confirmation')} sentences={len(conf.get('sentences') or [])}",
                f"- focus={r.get('focus')}",
                "",
                "### B.1 正文",
                "",
                _format_full_writer_output(r.get("writer_result")),
                "",
                "### 确认提示",
                "",
                f"```\n{conf.get('display_text') or '（无）'}\n```",
                "",
            ]
        )
    (out_dir / "comparison.md").write_text("\n".join(lines), encoding="utf-8")


async def main() -> None:
    out_dir = OUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "cases").mkdir(exist_ok=True)

    manifest = {
        "started_at": _utc(),
        "cases": [],
        "live_llm": True,
        "note": "Stage B.1 authenticity: REAL_CRAWL_REUSED + LIVE opportunity + LIVE writer; no Critic",
    }

    results: List[Dict[str, Any]] = []
    for case in CASES:
        print(f"=== B1 Running {case['case_id']} / {case['subject']} ===", flush=True)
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
            f"=== Done {case['case_id']} ok={r.get('ok')} "
            f"confirm={((r.get('experience_confirmation') or {}).get('needs_confirmation'))} "
            f"err={r.get('error')} ===",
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
            "experience_confirmation": {
                "needs_confirmation": (r.get("experience_confirmation") or {}).get(
                    "needs_confirmation"
                ),
                "sentence_count": len(
                    (r.get("experience_confirmation") or {}).get("sentences") or []
                ),
            },
            "error": r.get("error"),
            "run_types": r.get("run_types"),
            "focus": r.get("focus"),
        }
        for r in results
    ]
    (out_dir / "run_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _write_comparison(results, out_dir)

    lines = [
        "# Direct Writer 阶段 B.1 · summary",
        "",
        f"- 开始：{manifest['started_at']}",
        f"- 结束：{manifest['finished_at']}",
        f"- 案例数：{len(results)}",
        f"- 成功：{sum(1 for r in results if r.get('ok'))}",
        "",
        "## 修改内容",
        "",
        "1. `content_generation_prompt.txt`：保留第一人称与共情；区分创作者经历 / 他人线索 / 观点表达；禁止把评论改写成亲历。",
        "2. `writing_ammo.py`：线索用法改为「判断/共情/建议」，禁止他人经历改写成亲身故事。",
        "3. `experience_confirmation.py` + Direct Writer：写稿后生成待确认经历提示；可选 `creator_experience` 注入。",
        "4. Direct 前端：在确认选题后展示写稿区、稿件与黄色经历提示（不另建审核页）。",
        "",
        "## 案例一览",
        "",
    ]
    for r in results:
        conf = r.get("experience_confirmation") or {}
        lines.append(
            f"- **{r.get('case_id')}**: ok={r.get('ok')} task={r.get('task_id')} "
            f"confirm={conf.get('needs_confirmation')} n={len(conf.get('sentences') or [])} "
            f"err={r.get('error')}"
        )
    lines.extend(
        [
            "",
            "## 模块二影响",
            "",
            "未改模块二业务流程。共享 Writer Prompt / writing_ammo 文案有真实性约束微调（模块二 Writer 同步受益）。",
            "",
            "## 未验证",
            "",
            "- 未接 Critic。",
            "- 未做新 REAL_CRAWL。",
            "- 用户在 UI 上手工改稿后的确认流程未做真人操作录像（API/脚本已验证提示字段）。",
            "",
        ]
    )
    (out_dir / "summary.md").write_text("\n".join(lines), encoding="utf-8")
    print("Report dir:", out_dir, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
