"""为浏览器走查创建**隔离**测试 Session（20 篇材料 + accepted Finding）。

⚠️ 不污染现有 S8 Session —— 使用独立的 Session id 前缀标记。
运行：python -X utf8 scripts/_ab_walkthrough_session.py
输出：打印 session_id，供浏览器打开。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.research import handoff_store, session_store
from app.services.research.research_topics_service import (
    compute_current_input_fingerprint,
)
from app.services.research.run_store import (
    create_run_record,
    new_run_id,
    save_result,
)

TOTAL = 20
BRIEF = {
    "status": "ready",
    "subject": "某游戏角色争议",
    "domain": "游戏",
    "task_goal": "研究角色争议",
    "content_angle": "",
    "search_keywords": ["角色 争议"],
    "creation_goal": "写一篇面向新玩家的角色争议梳理",
}


def main() -> None:
    rid = new_run_id()
    create_run_record(run_id=rid, request_payload={}, research_brief=BRIEF)
    # ⚠️ note_id 必须与 url **一致**（真实场景：note_id 由 url 派生）
    note_ids = [f"{i:024x}" for i in range(TOTAL)]
    save_result(
        rid,
        {
            "target_count": TOTAL,
            "count": TOTAL,
            "used_keywords": [],
            "items": [
                {
                    "title": f"角色争议笔记 {i}",
                    "content": f"这是第 {i} 篇笔记的正文，讨论该角色的表现与定位。" * 3,
                    "author": f"玩家{i}",
                    "likes": 100 + i,
                    "favorites": 10 + i,
                    "comments": 20 + i,
                    "tags": ["游戏", "讨论"],
                    # ⚠️ url 末段 = note_id（与后端 extract_note_id 同规则）
                    "url": f"https://www.xiaohongshu.com/explore/{note_ids[i]}",
                }
                for i in range(TOTAL)
            ],
        },
    )

    sess = session_store.create_session(user_goal_raw="研究一下这个角色的争议")
    sid = sess["research_session_id"]
    session_store.patch_session(
        sid,
        {
            "research_brief": BRIEF,
            "stage": "evidence_ready",
            "append_run_id": rid,
            "material_refs": {
                "run_id": rid,
                "run_ids": [rid],
                "note_ids": list(note_ids),
                "notes": [
                    {
                        "note_id": nid,
                        "crawl_phase": "exploratory",
                        "selected_for_writing": True,
                        "run_id": rid,
                    }
                    for nid in note_ids
                ],
            },
        },
    )
    fp = compute_current_input_fingerprint(session_store.load_session(sid))
    version = "walkthrough-v1"
    session_store.patch_session(
        sid,
        {
            "research_topics_result_version": version,
            "research_topics_input_fingerprint": fp,
            "research_topics": {
                "summary": "玩家对该角色的评价存在明显分歧。",
                "findings": [
                    {
                        "finding_id": "rf_01",
                        "title": "角色定位存在分歧",
                        "finding": "玩家对该角色的定位理解不一致，有人认为是工具人，有人认为是核心。",
                        "why": "多个来源提到类似观点",
                        "limits": "仅覆盖部分样本",
                        "confidence_text": "证据有限（存在反例）",
                        "note_count": 3,
                        "evidence_count": 3,
                        "supporting_evidence": [
                            {
                                "note_id": note_ids[0],
                                "kind": "body",
                                "locator": "L1",
                                "excerpt": f"支持摘录A-{note_ids[0][:6]}",
                            },
                            {
                                "note_id": note_ids[1],
                                "kind": "body",
                                "locator": "L2",
                                "excerpt": f"支持摘录B-{note_ids[1][:6]}",
                            },
                        ],
                        "counter_evidence": [
                            {
                                "note_id": note_ids[TOTAL - 1],
                                "kind": "body",
                                "locator": "L3",
                                "excerpt": f"反例摘录C-{note_ids[-1][:6]}",
                            }
                        ],
                    },
                    {
                        "finding_id": "rf_02",
                        "title": "剧情权重感知差异大",
                        "finding": "多数玩家认为该角色在主线中的权重低于预期。",
                        "why": "剧情向讨论占多数",
                        "limits": "样本集中在剧情向讨论",
                        "confidence_text": "证据相对充分",
                        "note_count": 4,
                        "evidence_count": 4,
                        "supporting_evidence": [
                            {
                                "note_id": note_ids[2],
                                "kind": "body",
                                "locator": "L4",
                                "excerpt": f"支持摘录D-{note_ids[2][:6]}",
                            },
                            {
                                "note_id": note_ids[3],
                                "kind": "body",
                                "locator": "L5",
                                "excerpt": f"支持摘录E-{note_ids[3][:6]}",
                            },
                        ],
                        "counter_evidence": [],
                    },
                ],
                "scope": {},
                "limits": [],
                "degraded": [],
                "note_ids_used": note_ids[:4],
            },
            "research_findings_selection": {
                "result_version": version,
                "input_fingerprint": fp,
                "selections": [{"finding_id": "rf_01", "status": "accepted"}],
            },
        },
    )
    print(sid)


if __name__ == "__main__":
    main()
