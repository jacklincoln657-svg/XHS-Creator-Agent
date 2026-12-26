"""A2 小规模真实验证：把 A1 的逐篇画像综合成跨来源分析。

只做验证，不接入生产链路。用法：
    .venv\\Scripts\\python.exe experiments\\a2_smoke.py

读取 data/raw/a1_smoke/*.raw.txt（A1 已产出的 11 篇画像），
程序生成 local_topic_id、校验 merged_from、并按原始评论坐标去重计算统计。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PROMPT = ROOT / "app" / "prompts" / "insight_corpus_synthesis_prompt.txt"
A1_DIR = ROOT / "data" / "raw" / "a1_smoke"
OUT_DIR = ROOT / "data" / "raw" / "a2_smoke"
RUN_ID = "9cb3ca28a59643eca183a28b9060f72a"
#: A2 单次输出的 token 上限。长 JSON（多议题 × 每来源一句）实测会超过默认上限。
#: 第一轮（topics 有 8–15 的数量上限）约 6.4k；取消数量上限后，模型的 reasoning
#: 会先吃掉全部额度（output_token_details.reasoning 占满）⇒ 必须留足余量。
A2_MAX_OUTPUT_TOKENS = 64000
#: 本次运行的输出文件名。⚠️ 不覆盖 a2.json（第四轮结果），便于前后对比。
A2_OUT_NAME = "a2_round6"


def load_a1_profiles() -> dict[str, dict]:
    """读取 A1 结果，并按篇内顺序生成 local_topic_id。"""
    profiles: dict[str, dict] = {}
    for path in sorted(A1_DIR.glob("*.raw.txt")):
        note_id = path.name[: -len(".raw.txt")]
        raw = path.read_text(encoding="utf-8").strip()
        raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
        data = json.loads(raw)
        topics = []
        for i, t in enumerate(data.get("local_topics") or [], start=1):
            topics.append(
                {
                    "local_topic_id": f"{note_id}-t{i}",
                    "name": t.get("name") or "",
                    "description": t.get("description") or "",
                    "discussion_mode": t.get("discussion_mode") or [],
                    "evidence_refs": t.get("evidence_refs") or [],
                    "comment_indices": t.get("comment_indices") or [],
                }
            )
        profiles[note_id] = {
            "note_id": note_id,
            "atmosphere": data.get("atmosphere") or "",
            "anomalies": data.get("anomalies") or [],
            "local_topics": topics,
        }
    return profiles


def profiles_block(profiles: dict[str, dict]) -> str:
    """构造送进 A2 的画像文本。不包含完整 comment_indices。"""
    parts = []
    for p in profiles.values():
        lines = [f"### note_id={p['note_id']}"]
        if p["atmosphere"]:
            lines.append(f"atmosphere: {p['atmosphere']}")
        if p["anomalies"]:
            for a in p["anomalies"]:
                ev = ", ".join(
                    f"{p['note_id']}#{i}" for i in a.get("evidence_refs") or []
                )
                lines.append(
                    f"anomaly: {a.get('description') or ''} | 证据: {ev}"
                )
        for t in p["local_topics"]:
            modes = " / ".join(t["discussion_mode"])
            ev = ", ".join(f"{p['note_id']}#{i}" for i in t["evidence_refs"])
            lines.append(
                f"- {t['local_topic_id']} | {t['name']} | {t['description']}"
                f" | 讨论形态: {modes} | 证据: {ev}"
            )
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def check_merged_from(result: dict, profiles: dict[str, dict]) -> list[str]:
    """校验 merged_from 引用的 ID 真实存在，且同一局部议题只被合并一次。"""
    known = {t["local_topic_id"] for p in profiles.values() for t in p["local_topics"]}
    problems, seen = [], {}
    for ti, topic in enumerate(result.get("topics") or [], start=1):
        for local_id in topic.get("merged_from") or []:
            if local_id not in known:
                problems.append(f"topics[{ti}] merged_from 引用不存在的 ID: {local_id}")
            elif local_id in seen:
                problems.append(
                    f"{local_id} 被重复合并: topics[{seen[local_id]}] 与 topics[{ti}]"
                )
            else:
                seen[local_id] = ti
        # by_source 覆盖 merged_from 涉及的来源
        sources = {lid.rsplit("-t", 1)[0] for lid in topic.get("merged_from") or []}
        listed = {s.get("note_id") for s in topic.get("by_source") or []}
        for missing in sorted(sources - listed):
            problems.append(f"topics[{ti}] by_source 缺少来源: {missing}")
    return problems


def compute_counts(result: dict, profiles: dict[str, dict]) -> list[dict]:
    """按 merged_from 查 A1 的 comment_indices，去重后计算篇数 / 评论数。"""
    index = {
        t["local_topic_id"]: (p["note_id"], t["comment_indices"])
        for p in profiles.values()
        for t in p["local_topics"]
    }
    rows = []
    for topic in result.get("topics") or []:
        notes, comments = set(), set()
        for local_id in topic.get("merged_from") or []:
            note_id, indices = index.get(local_id, (None, []))
            if note_id:
                notes.add(note_id)
                comments.update((note_id, i) for i in indices)
        rows.append(
            {
                "name": topic.get("name"),
                "note_count": len(notes),
                "comment_count": len(comments),
            }
        )
    return rows


def main() -> None:
    profiles = load_a1_profiles()
    if not profiles:
        raise SystemExit(f"未找到 A1 结果：{A1_DIR}")

    request = json.loads(
        (ROOT / "data" / "raw" / "research_runs" / RUN_ID / "request.json").read_text(
            encoding="utf-8"
        )
    )
    prompt = PROMPT.read_text(encoding="utf-8").format(
        subject=request.get("subject") or "",
        task_goal=request.get("task_goal") or "",
        content_angle=request.get("content_angle") or "",
        note_count=len(profiles),
        profiles_block=profiles_block(profiles),
    )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "a2.prompt.txt").write_text(prompt, encoding="utf-8")

    from app.services.comment.comment_analyzer import build_comment_llm

    # ⚠️ 必须显式给 max_tokens：A2 输出是长 JSON（多议题 × 多来源说明），
    #    默认上限会把 JSON 截断成不可解析的半截字符串（本次实测即如此）。
    llm = build_comment_llm(temperature=0.2)
    resp = llm.invoke(prompt, max_tokens=A2_MAX_OUTPUT_TOKENS)
    raw = str(resp.content)
    meta = getattr(resp, "response_metadata", {}) or {}
    usage = getattr(resp, "usage_metadata", {}) or {}
    print(
        f"finish_reason={meta.get('finish_reason')!r} "
        f"model={meta.get('model_name')!r} usage={usage}"
    )
    (OUT_DIR / f"{A2_OUT_NAME}.raw.txt").write_text(raw, encoding="utf-8")

    cleaned = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    result = json.loads(cleaned)
    (OUT_DIR / f"{A2_OUT_NAME}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"prompt_chars={len(prompt)} raw_chars={len(raw)}")
    print(f"topics={len(result.get('topics') or [])}")
    for row in compute_counts(result, profiles):
        print(f"  {row['note_count']:>2} 篇 / {row['comment_count']:>3} 条评论 | {row['name']}")

    # 契约字段：必须存在且非空（可为「无显著局限」，但不得是空字符串）。
    for key in ("summary", "limitations"):
        value = result.get(key)
        if not isinstance(value, str) or not value.strip():
            print(f"⚠️ 缺少契约字段或为空：{key}")

    problems = check_merged_from(result, profiles)
    print(f"\n结构问题: {len(problems)}")
    for p in problems:
        print(f"  - {p}")


if __name__ == "__main__":
    main()
