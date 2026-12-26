# -*- coding: utf-8 -*-
"""从 `data/` 生成**脱敏**样例目录 `samples/`（可复现）。

⚠️ 设计原则：
-   样例是「公开可见内容」的小红书笔记/评论 + 本项目自己的分析产物；
-   **必须剥离** `xsec_token`（可访问他人主页的临时凭证）；
-   **绝不**包含 cookie / API key / 登录态；
-   脚本**幂等**（重复跑结果一致）。

用法（项目根目录）：
    python tools/make_samples.py
"""
from __future__ import annotations

import json
import pathlib
import shutil
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_NOTES = ROOT / "data/raw/notes"
SRC_SESSIONS = ROOT / "data/raw/research_sessions"
SRC_HANDOFFS = ROOT / "data/raw/creation_handoffs"
DST = ROOT / "samples"

N_NOTES = 12          # 笔记样例数
N_SESSIONS = 2
N_HANDOFFS = 1

# URL 里必须剥离的参数（临时访问凭证）
STRIP_QUERY_KEYS = {"xsec_token", "xsec_source", "xsecappid"}


def strip_url(url: str) -> str:
    """剥离 URL 中的访问凭证参数，只保留可公开的路径部分。"""
    if not url:
        return url
    base = url.split("?", 1)[0]
    return base


def sanitize_note(raw: dict) -> dict:
    """脱敏单篇笔记 bundle。"""
    out = dict(raw)
    if out.get("url"):
        out["url"] = strip_url(out["url"])
    # 评论原文保留（公开内容），但逐条剥离 URL 型凭证
    comments = out.get("comments_raw")
    if isinstance(comments, list):
        cleaned = []
        for c in comments:
            if isinstance(c, dict):
                c = dict(c)
                for k in ("url", "link", "share_url"):
                    if c.get(k):
                        c[k] = strip_url(str(c[k]))
            cleaned.append(c)
        out["comments_raw"] = cleaned
    # 快照里的金句理论上已是原文，但保险起见过一遍 URL
    snap = out.get("comment_snapshot")
    if isinstance(snap, dict):
        snap = dict(snap)
        for k in ("golden_quotes", "core_viewpoints"):
            if isinstance(snap.get(k), list):
                snap[k] = [strip_url(str(x)) if "http" in str(x) else x for x in snap[k]]
        out["comment_snapshot"] = snap
    return out


def pick_notes() -> list:
    """挑样例：有标题 + 有评论分析快照 + 评论数量足 ⇒ 最有说服力。"""
    cands = []
    for p in SRC_NOTES.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not (d.get("title") or "").strip():
            continue
        if not d.get("comment_snapshot"):
            continue
        n_comments = len(d.get("comments_raw") or [])
        n_views = len(d.get("comment_snapshot", {}).get("core_viewpoints") or [])
        cands.append((n_comments, n_views, p))
    cands.sort(key=lambda x: (-x[0], -x[1], x[2].name))
    return [c[2] for c in cands[:N_NOTES]]


def pick_sessions() -> list:
    """挑样例：会话文件（含 Findings 与证据）。"""
    cands = []
    for p in SRC_SESSIONS.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        rt = d.get("research_topics") or {}
        findings = rt.get("findings") or []
        if len(findings) >= 3:
            cands.append((len(findings), p))
    cands.sort(key=lambda x: (-x[0], x[1].name))
    return [c[1] for c in cands[:N_SESSIONS]]


def pick_handoffs() -> list:
    cands = []
    for p in SRC_HANDOFFS.glob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if d.get("evidence_resolve_ok") and (d.get("research_findings_snapshot") or {}).get("findings"):
            cands.append(p)
    cands.sort(key=lambda x: x.name)
    return cands[:N_HANDOFFS]


def sanitize_generic(d: dict) -> dict:
    """通用脱敏：递归剥离 URL 里的凭证参数。"""
    if isinstance(d, dict):
        return {k: sanitize_generic(v) for k, v in d.items()}
    if isinstance(d, list):
        return [sanitize_generic(v) for v in d]
    if isinstance(d, str) and "http" in d and "?" in d:
        return strip_url(d)
    return d


def write_json(path: pathlib.Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    if DST.exists():
        shutil.rmtree(DST)
    DST.mkdir(parents=True, exist_ok=True)

    notes = pick_notes()
    for p in notes:
        d = json.loads(p.read_text(encoding="utf-8"))
        write_json(DST / "notes" / p.name, sanitize_note(d))
    print(f"  notes: {len(notes)} 篇")

    sessions = pick_sessions()
    for p in sessions:
        d = json.loads(p.read_text(encoding="utf-8"))
        write_json(DST / "research_sessions" / p.name, sanitize_generic(d))
    print(f"  research_sessions: {len(sessions)} 份")

    handoffs = pick_handoffs()
    for p in handoffs:
        d = json.loads(p.read_text(encoding="utf-8"))
        write_json(DST / "creation_handoffs" / p.name, sanitize_generic(d))
    print(f"  creation_handoffs: {len(handoffs)} 份")

    total = sum(1 for _ in DST.rglob("*.json"))
    print(f"  合计 {total} 个样例文件 -> {DST}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
