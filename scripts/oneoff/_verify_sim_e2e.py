"""Phase E 端到端验证脚本。

验证项：
1. Writer 实际 `task_context` 含模拟经验块（含模拟身份标注）。
2. 选题研究 `brief.creator_memory_context` 含模拟经验。
3. opt-in 关闭 → 零注入。
4. 方向不匹配 → 零注入。
5. 跨身份隔离：sim 账号读不到 own 经验；own 账号读不到 sim 经验。
6. 注入块措辞含「模拟」标注，且不含「真实账号」误导表述。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.creator_memory_injection import (  # noqa: E402
    build_memory_context,
    build_research_memory_context,
    format_memory_block,
    format_research_memory_block,
    load_injectable_memories,
)

SIM_ACCOUNT = "sim_history_creator"
SIM_KEY = "sim_history_creator_001"
OWN_ACCOUNT = "dragon_anime_account"  # 未绑定的真实账号档案
OWN_KEY = "own_69115cd90000000037030b60"

results = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))


# ── 1. 记忆库内容 ─────────────────────────────────────────────
entries = load_injectable_memories(
    SIM_KEY,
    research_subject="中国史入门书单怎么选",
    content_angle="按难度分层给入门读者推荐历史书",
    task_goal="写一篇历史入门书单推荐",
    direction_ids=["dir_9a0187e5da"],
)
check("模拟记忆可被读取（confirmed+assessed）", len(entries) >= 1, f"{len(entries)} 条")
if entries:
    e = entries[0]
    check("记忆角色为 simulated", e.account_role == "simulated", e.account_role)
    check("记忆强度为 assessed（非 established）", e.assertion_level == "assessed", e.assertion_level)
    check("记忆状态为 confirmed", e.status == "confirmed", e.status)
    check("方向 ID 匹配", "dir_9a0187e5da" in (e.direction_ids or []), str(e.direction_ids))

# ── 2. Writer 注入块 ─────────────────────────────────────────
wctx = build_memory_context(
    SIM_ACCOUNT,
    use_creator_memory=True,
    research_subject="中国史入门书单怎么选",
    content_angle="按难度分层给入门读者推荐历史书",
    task_goal="写一篇历史入门书单推荐",
    direction_ids=["dir_9a0187e5da"],
)
check("Writer 注入块非空", bool(wctx.strip()), f"{len(wctx)} 字")
check("Writer 注入块含模拟身份标注", "模拟创作者环境" in wctx)
check("Writer 注入块含经验结论", "经验：" in wctx)

# ── 3. 选题研究注入块 ───────────────────────────────────────
rctx = build_research_memory_context(
    SIM_ACCOUNT,
    use_creator_memory=True,
    research_subject="中国史入门书单怎么选",
    content_angle="按难度分层给入门读者推荐历史书",
    task_goal="写一篇历史入门书单推荐",
    direction_ids=["dir_9a0187e5da"],
)
check("选题研究注入块非空", bool(rctx.strip()), f"{len(rctx)} 字")
check("选题研究注入块含模拟身份标注", "模拟创作者环境" in rctx)

# ── 4. opt-in 关闭 → 零注入 ──────────────────────────────────
off = build_memory_context(
    SIM_ACCOUNT,
    use_creator_memory=False,
    research_subject="中国史入门书单怎么选",
    task_goal="写一篇历史入门书单推荐",
    direction_ids=["dir_9a0187e5da"],
)
check("opt-in 关闭时零注入（Writer）", off.strip() == "", repr(off[:60]))
off_r = build_research_memory_context(
    SIM_ACCOUNT,
    use_creator_memory=False,
    research_subject="中国史入门书单怎么选",
    task_goal="写一篇历史入门书单推荐",
)
check("opt-in 关闭时零注入（选题研究）", off_r.strip() == "", repr(off_r[:60]))

# ── 5. 方向不匹配 → 零注入 ───────────────────────────────────
mismatch = load_injectable_memories(
    SIM_KEY,
    research_subject="中国史入门书单怎么选",
    task_goal="写一篇历史入门书单推荐",
    direction_ids=["dir_totally_unrelated"],
)
check("方向不匹配时零注入", len(mismatch) == 0, f"{len(mismatch)} 条")

# ── 6. 跨身份隔离 ────────────────────────────────────────────
own_read = load_injectable_memories(
    OWN_KEY,
    research_subject="中国史入门书单怎么选",
    task_goal="写一篇历史入门书单推荐",
    direction_ids=["dir_9a0187e5da"],
)
check("own 账号读不到 sim 经验", len(own_read) == 0, f"{len(own_read)} 条")

unbound = build_memory_context(
    OWN_ACCOUNT,
    use_creator_memory=True,
    research_subject="中国史入门书单怎么选",
    task_goal="写一篇历史入门书单推荐",
)
check("未绑定真实账号档案零注入", unbound.strip() == "", repr(unbound[:60]))

# ── 7. 措辞边界 ──────────────────────────────────────────────
if entries:
    blk = format_memory_block(entries)
    check(
        "注入块不得声称是真实账号经营结论",
        "不代表本人真实账号的经营结论" in blk or "不代表真实账号的经营结论" in blk,
    )
    check(
        "注入块不得出现「本人账号经人工确认」以外的越界措辞",
        "本人真实账号" not in blk.replace("不代表本人真实账号的经营结论", ""),
    )
    rblk = format_research_memory_block(entries)
    check("选题研究块含模拟标注", "模拟创作者环境" in rblk)

# ── 8. own 记忆块不受影响（回归） ────────────────────────────
from app.models.creator_memory import CreatorMemoryEntry, MemorySource  # noqa: E402

own_entry = CreatorMemoryEntry(
    memory_id="mem_aaaaaaaaaaaa",
    owner_account_key=OWN_KEY,
    account_user_id="69115cd90000000037030b60",
    account_role="own",
    conclusion="真实账号的一条经验",
    scope_note="仅该账号",
    status="confirmed",
    assertion_level="assessed",
    sources=[
        MemorySource(
            source_kind="experiment",
            source_id="exp_x",
            experiment_conclusion="effective",
        )
    ],
)
own_blk = format_memory_block([own_entry])
check("own 记忆块不含模拟标注", "模拟创作者环境" not in own_blk)
check("own 记忆块保留原有措辞", "【我的创作经验】" in own_blk)

print()
failed = [r for r in results if not r[1]]
print(f"=== {len(results) - len(failed)}/{len(results)} 通过 ===")
if failed:
    for name, _, detail in failed:
        print(f"  FAIL: {name} :: {detail}")
    sys.exit(1)
print("E2E_OK")
