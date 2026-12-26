"""Phase E 验证：真实跑一次 Writer 管线，确认模拟经验**实际进入** task_context。

从落盘的 debug stage 记录（00_input_notes.json）读取 task_context 断言，
而不是只看 API 返回成功。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.models.schemas import AgentRunRequest  # noqa: E402
from app.services.agent_service import run_agent_pipeline  # noqa: E402
from app.services.debug_artifacts import ARTIFACT_ROOT  # noqa: E402

SIM_ACCOUNT = "sim_history_creator"
DIRECTION = "dir_9a0187e5da"
SUBJECT = "中国史入门书单怎么选"
GOAL = "写一篇历史入门书单推荐"


def _latest_ctx() -> str:
    dirs = sorted(
        (p for p in ARTIFACT_ROOT.glob("agent_*") if p.is_dir()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    stage = dirs[0] / "00_input_notes.json"
    data = json.loads(stage.read_text(encoding="utf-8"))
    return data["data"].get("task_context") or ""


def run(use_memory: bool, account_id: str, label: str) -> str:
    req = AgentRunRequest(
        audience="想入门中国史的读者",
        tone="真实分享",
        topic_count=1,
        content_count_per_topic=1,
        material_source="theme_only",
        research_subject=SUBJECT,
        task_goal=GOAL,
        content_angle="按难度分层给入门读者推荐历史书",
        account_id=account_id,
        use_creator_memory=use_memory,
        current_direction_ids=[DIRECTION],
    )
    asyncio.run(run_agent_pipeline(req))
    ctx = _latest_ctx()
    print(f"--- {label} ---")
    print(f"  task_context 长度 = {len(ctx)}")
    print(f"  含模拟经验块 = {'【我的创作经验】' in ctx}")
    print(f"  含模拟身份标注 = {'模拟创作者环境' in ctx}")
    print()
    return ctx


def main() -> int:
    ok = True

    # 1. 开启 CreatorMemory + 模拟账号 → 必须含模拟经验
    ctx_on = run(True, SIM_ACCOUNT, "A. 开启记忆 + 模拟账号")
    if "【我的创作经验】" not in ctx_on:
        print("!! A 失败：task_context 未含模拟经验块")
        ok = False
    if "模拟创作者环境" not in ctx_on:
        print("!! A 失败：task_context 未含模拟身份标注")
        ok = False

    # 2. 关闭 CreatorMemory → 必须零注入
    ctx_off = run(False, SIM_ACCOUNT, "B. 关闭记忆 + 模拟账号")
    if "【我的创作经验】" in ctx_off:
        print("!! B 失败：关闭 opt-in 后仍注入了经验")
        ok = False

    # 3. 开启记忆 + 真实账号档案（未绑定）→ 必须零注入
    ctx_real = run(True, "dragon_anime_account", "C. 开启记忆 + 未绑定真实账号")
    if "【我的创作经验】" in ctx_real:
        print("!! C 失败：未绑定真实账号不应注入任何经验")
        ok = False

    # 4. 开启记忆 + 方向不匹配 → 必须零注入
    req = AgentRunRequest(
        audience="想入门中国史的读者",
        tone="真实分享",
        topic_count=1,
        content_count_per_topic=1,
        material_source="theme_only",
        research_subject=SUBJECT,
        task_goal=GOAL,
        content_angle="按难度分层给入门读者推荐历史书",
        account_id=SIM_ACCOUNT,
        use_creator_memory=True,
        current_direction_ids=["dir_unrelated_xxx"],
    )
    asyncio.run(run_agent_pipeline(req))
    ctx_dir = _latest_ctx()
    print("--- D. 开启记忆 + 方向不匹配 ---")
    print(f"  含模拟经验块 = {'【我的创作经验】' in ctx_dir}")
    print()
    if "【我的创作经验】" in ctx_dir:
        print("!! D 失败：方向不匹配仍注入了经验")
        ok = False

    print("WRITER_E2E_OK" if ok else "WRITER_E2E_FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
