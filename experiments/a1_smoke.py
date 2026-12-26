"""A1 小规模真实验证：对 2 篇真实笔记跑一次按篇画像。

只做验证，不接入生产链路。用法：
    .venv\\Scripts\\python.exe experiments\\a1_smoke.py <run_id> <note_id> [<note_id> ...]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.research.insight_corpus import load_insight_corpus  # noqa: E402

PROMPT = ROOT / "app" / "prompts" / "insight_corpus_profile_prompt.txt"
#: 单篇正文送进 A1 prompt 的字符上限（每篇各自）。与 B 的正文口径对齐。
BODY_PROMPT_MAX_CHARS = 3000
RUN_ID = sys.argv[1]
NOTE_IDS = sys.argv[2:]

request = json.loads(
    (ROOT / "data" / "raw" / "research_runs" / RUN_ID / "request.json").read_text(
        encoding="utf-8"
    )
)
corpus = load_insight_corpus(RUN_ID)
by_id = {n.note_id: n for n in corpus.notes}

from app.services.comment.comment_analyzer import build_comment_llm  # noqa: E402

template = PROMPT.read_text(encoding="utf-8")
llm = build_comment_llm(temperature=0.2)

for note_id in NOTE_IDS:
    note = by_id[note_id]
    block = "\n".join(f"[{i}] {t}" for i, t in enumerate(note.comments))
    prompt = template.format(
        subject=request.get("subject") or "",
        task_goal=request.get("task_goal") or "",
        content_angle=request.get("content_angle") or "",
        note_title=note.title or "（未提供标题）",
        note_body=(
            (note.body or "")[:BODY_PROMPT_MAX_CHARS] or "（未提供正文）"
        ),
        count=len(note.comments),
        comments_block=block,
    )
    out_dir = ROOT / "data" / "raw" / "a1_smoke"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{note_id}.prompt.txt").write_text(prompt, encoding="utf-8")
    resp = llm.invoke(prompt)
    raw = str(resp.content)
    (out_dir / f"{note_id}.raw.txt").write_text(raw, encoding="utf-8")
    print(f"=== {note_id} comments={len(note.comments)} prompt_chars={len(prompt)} raw_chars={len(raw)}")
    print(raw)
