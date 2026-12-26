# -*- coding: utf-8 -*-
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KEYS = ("分享", "实测", "亲历", "体验", "真实分享", "游记", "安利")
paths = sorted((ROOT / "data/raw/direct_tasks").glob("*.json"))
print(f"total={len(paths)}")
for p in paths:
    raw = json.loads(p.read_text(encoding="utf-8"))
    tr = raw.get("writer_input_trace") or {}
    goal = str(tr.get("task_goal") or raw.get("user_goal") or "")
    angle = str(tr.get("content_angle") or raw.get("content_angle") or "")
    tone = str(tr.get("tone") or "")
    subject = str(tr.get("research_subject") or raw.get("subject") or "")
    topic = ""
    wr = raw.get("writer_result") or raw.get("writer_result_pre_critic") or {}
    results = wr.get("results") or []
    if results and isinstance(results[0], dict):
        topic = str((results[0].get("topic") or {}).get("title") or "")
    blob = " ".join([goal, angle, tone, topic, subject])
    hits = [k for k in KEYS if k in blob]
    aligned = bool(str(tr.get("aligned_intent_context") or "").strip())
    insights = bool(str(wr.get("audience_insights") or "").strip())
    print(
        f"{p.name}\ttone={tone}\thits={hits}\taligned={aligned}\tinsights={insights}"
        f"\tgoal={goal[:36]}\tangle={angle[:36]}\ttopic={topic[:36]}\tsubject={subject[:24]}"
    )
