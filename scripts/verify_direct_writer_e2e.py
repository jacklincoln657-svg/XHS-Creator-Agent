"""Direct 链路端到端验收：验证材料真正进入 Writer Prompt。

用真实笔记跑完整 Direct 链路（含真实 Writer 调用），落盘
`04_writer_prompt.txt`，核对：
1. Writer Prompt 里出现【内容材料】与【受众洞察】两个块（物理分区）
2. 内容材料来自正文分析（不是 280 字符截断）
3. Prompt 总长与各段长度被测量落盘
4. 成稿是否用上了材料里的信息

用法：
    python -m scripts.verify_direct_writer_e2e
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models.schemas import AgentRunRequest, NoteItem  # noqa: E402
from app.services.direct.writer_service import (  # noqa: E402
    run_direct_content_pipeline,
)
from app.services.material_blocks import (  # noqa: E402
    AUDIENCE_BLOCK_HEADER,
    CONTENT_BLOCK_HEADER,
)

NOTE_STEM = "6ad66e7a000000002902e6fb"

# 该笔记里"280 字符之后"才出现的信息，用于验证 Writer 真的拿到了
TAIL_MARKERS = [
    "ACE Studio",   # AI 歌姬工作站
    "midi",         # 能力说明
    "神经",         # 声库技术路线
]


def main() -> int:
    bundle_path = Path(f"data/raw/notes/{NOTE_STEM}.json")
    if not bundle_path.exists():
        print(f"bundle not found: {bundle_path}")
        return 1
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))

    url = bundle.get("url") or f"https://www.xiaohongshu.com/explore/{NOTE_STEM}"
    title = bundle.get("title") or ""

    req = AgentRunRequest(
        audience="对虚拟歌手技术感兴趣的用户",
        tone="",
        topic_count=1,
        content_count_per_topic=1,
        items=[
            NoteItem(
                title=title,
                content=bundle.get("raw_content") or "",
                url=url,
            )
        ],
        material_source="items",
        research_subject="虚拟歌手与 AI 歌手的区别",
        task_goal="讲清楚虚拟歌手、AI 歌声生成、一键生成式 AI 的区别",
    )

    resp, trace = run_direct_content_pipeline(req, creator_experience="")

    run_dir = Path("data/debug/runs")
    latest = max(
        (p for p in run_dir.glob("direct_writer_*") if p.is_dir()),
        key=lambda p: p.stat().st_mtime,
    )
    prompt_txt = latest / "04_writer_prompt.txt"
    prompt_json = latest / "04_writer_prompt.json"

    prompt = prompt_txt.read_text(encoding="utf-8") if prompt_txt.exists() else ""
    meta = (
        json.loads(prompt_json.read_text(encoding="utf-8"))
        if prompt_json.exists()
        else {}
    )

    # ── 核对 ───────────────────────────────────────────────────────────
    checks = {
        "content_block_in_prompt": CONTENT_BLOCK_HEADER in prompt,
        "audience_block_in_prompt": AUDIENCE_BLOCK_HEADER in prompt,
        "content_header_count": prompt.count(CONTENT_BLOCK_HEADER),
        "audience_header_count": prompt.count(AUDIENCE_BLOCK_HEADER),
        "tail_markers_in_prompt": {m: (m in prompt) for m in TAIL_MARKERS},
        "no_truncated_marker": ("扫到的帖子" not in prompt),
        "writer_prompt_chars": len(prompt),
        "material_block_chars": meta.get("material_block_chars"),
        "audience_block_chars": meta.get("audience_block_chars"),
        "total_chars": meta.get("writer_prompt_chars"),
        "estimated_tokens": meta.get("writer_prompt_estimated_tokens"),
        "run_dir": str(latest),
        "contents": [
            c.body for c in (resp.results[0].contents if resp.results else [])
        ],
    }

    out = Path("data/debug/body_analysis_e2e")
    out.mkdir(parents=True, exist_ok=True)
    (out / "direct_e2e.json").write_text(
        json.dumps(checks, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(json.dumps(checks, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
