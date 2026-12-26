"""跨领域实测：逝水（情感/生活感悟类）→ 账号受众报告。

走完整一步模式（homepage_url → 报告）。
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(os.getcwd())
sys.path.insert(0, str(ROOT))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

from fastapi.testclient import TestClient

from app.main import app

# ⚠️ 2026-12-03 上线隔离：`xsec_token` 是**访问他人主页的临时凭证**，
#    硬编码在源码里会被提交到 GitHub ⇒ 改为从环境变量读取。
#
# 用法：
#   set XHS_XSEC_TOKEN=<token>
#   python scripts/run_cross_domain_audience.py
#
# token 获取：小红书搜索结果页的笔记/主页 URL 上的 `xsec_token` 查询参数。
_PROFILE_ID = os.environ.get("XHS_PROFILE_ID", "66f39ac6000000001d032222")
_XSEC_TOKEN = os.environ.get("XHS_XSEC_TOKEN", "")
if not _XSEC_TOKEN:
    raise SystemExit(
        "缺少环境变量 XHS_XSEC_TOKEN。\n"
        "请从小红书目标主页 URL 的 xsec_token 查询参数取值后设置，\n"
        "例如：set XHS_XSEC_TOKEN=<token>\n"
        "（该凭证可访问他人主页，**不得**硬编码进源码或提交到版本库）"
    )

URL = (
    f"https://www.xiaohongshu.com/user/profile/{_PROFILE_ID}"
    f"?xsec_token={_XSEC_TOKEN}"
    "&xsec_source=pc_search"
)

OUT = Path("data/debug/cross_domain_run.txt")


def main():
    c = TestClient(app)
    t0 = time.time()
    print("═══ 跨领域实测：逝水（情感/生活感悟类）═══", flush=True)
    print(f"URL: {URL[:70]}...", flush=True)

    r = c.post(
        "/api/own-account/audience-report/run",
        json={
            "homepage_url": URL,
            "account_role": "external_public",
            "max_notes": 10,
            "comment_limit": 80,
            "only_text_notes": True,
        },
        timeout=3600,
    )
    print(f"HTTP {r.status_code} | 耗时 {time.time() - t0:.1f} 秒", flush=True)

    if r.status_code != 200:
        print(f"detail: {r.json().get('detail')}", flush=True)
        OUT.write_text(
            json.dumps({"status": r.status_code, "detail": r.json().get("detail")},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return

    j = r.json()
    lines = [
        f"HTTP {r.status_code}",
        f"dataset_id: {j['dataset_id']}",
        f"报告: {j['report_md_path']}",
        f"范围: {json.dumps(j['scope'], ensure_ascii=False)}",
        f"采集: {json.dumps(j['collect'], ensure_ascii=False)}",
        f"清理: {json.dumps(j['cleanup'], ensure_ascii=False)}",
    ]
    print("\n".join(lines), flush=True)

    OUT.write_text(json.dumps(j, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n完整响应已存: {OUT}", flush=True)


if __name__ == "__main__":
    main()
