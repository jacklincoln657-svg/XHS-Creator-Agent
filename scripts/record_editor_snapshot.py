"""
把「最终进入小红书编辑器」的标题/正文记入当前（或指定）debug run，便于和组装结果对比。

用法：
  .\\.venv\\Scripts\\python.exe scripts\\record_editor_snapshot.py ^
    --run-id agent_YYYYMMDD_... ^
    --title "编辑器里看到的标题" ^
    --body-file editor_body.txt

或交互输入：
  python scripts/record_editor_snapshot.py --run-id xxx
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.debug_artifacts import (  # noqa: E402
    ARTIFACT_ROOT,
    save_stage,
    set_run_id,
    write_text_compare,
)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", required=True, help="data/debug/runs/<run_id>")
    parser.add_argument("--title", default="")
    parser.add_argument("--body", default="")
    parser.add_argument("--body-file", default="")
    parser.add_argument("--note", action="append", default=[])
    args = parser.parse_args()

    run_dir = ARTIFACT_ROOT / args.run_id
    if not run_dir.exists():
        raise SystemExit(f"run 不存在: {run_dir}")

    set_run_id(args.run_id)
    title = args.title
    body = args.body
    if args.body_file:
        body = Path(args.body_file).read_text(encoding="utf-8")
    if not title:
        title = input("编辑器标题: ").strip()
    if not body:
        print("编辑器正文（空行结束）:")
        lines = []
        while True:
            line = sys.stdin.readline()
            if not line or line.strip() == "":
                break
            lines.append(line.rstrip("\n"))
        body = "\n".join(lines)

    save_stage(
        "07_editor_snapshot",
        {"title": title, "body": body, "source": "manual_or_screenshot"},
        run_id=args.run_id,
    )

    # 若已有组装产物，刷新对比文档
    assembled = run_dir / "03_prepare_assembled_payload.json"
    source = run_dir / "02_prepare_input_content.json"
    import json

    src_title = src_body = asm_title = asm_body = ""
    if source.exists():
        s = json.loads(source.read_text(encoding="utf-8"))["data"]["content"]
        src_title = s.get("title") or ""
        src_body = f"{s.get('body') or ''}\n\n{s.get('cta') or ''}".strip()
    if assembled.exists():
        a = json.loads(assembled.read_text(encoding="utf-8"))["data"]["mcp_args"]
        asm_title = a.get("title") or ""
        asm_body = a.get("content") or ""

    write_text_compare(
        source_title=src_title,
        source_body=src_body,
        assembled_title=asm_title or src_title[:20],
        assembled_body=asm_body or src_body,
        editor_title=title,
        editor_body=body,
        notes=args.note
        or [
            "本文件由 record_editor_snapshot.py 根据编辑器实况刷新。",
        ],
        run_id=args.run_id,
    )
    print(f"已写入 {run_dir / '07_editor_snapshot.json'} 与 TEXT_PIPELINE_COMPARE.md")


if __name__ == "__main__":
    main()
