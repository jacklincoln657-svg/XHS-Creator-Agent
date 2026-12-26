# -*- coding: utf-8 -*-
"""上线前敏感信息与仓库范围校验。

⚠️ **本脚本绝不打印任何凭据值** —— 只报「文件:行」与「匹配类型」。

用法（项目根目录）：
    python tools/prepublish_check.py

退出码：0 = 通过；1 = 发现必须处理的问题。
"""
from __future__ import annotations

import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]

# 不扫描的目录（缓存 / 运行数据 / 虚拟环境）
SKIP_DIRS = {".venv", "venv", "env", "__pycache__", ".pytest_cache", ".codegraph",
             ".git", "node_modules", "data"}

# ── 1. 文件名含敏感词 ────────────────────────────────────────────────────
NAME_PAT = re.compile(r"(cookie|secret|token|credential|password|\.pem$|\.key$)", re.I)

# ── 2. 疑似硬编码密钥（只匹配，不取值）──────────────────────────────────
SECRET_PATS = {
    "openai_sk": re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    "tavily": re.compile(r"tvly-[A-Za-z0-9_\-]{16,}"),
    "bearer": re.compile(r"""["'][Bb]earer\s+[A-Za-z0-9._\-]{20,}"""),
    "xsec_token": re.compile(r"xsec_token=[A-Za-z0-9_\-]{10,}"),
    "web_session_val": re.compile(r"""["']web_session["']\s*[:=]\s*["'][A-Za-z0-9_\-]{10,}"""),
}

# ── 3. .gitignore 必须覆盖的规则 ─────────────────────────────────────────
REQUIRED_IGNORE = [
    ".env", "data/", ".venv/", "__pycache__/", ".pytest_cache/",
    ".codegraph/", ".cursor/", "cookies.json", "*.exe", "*.db", "*.log",
]


def _rel(p: pathlib.Path) -> str:
    try:
        return str(p.relative_to(ROOT)).replace("\\", "/")
    except ValueError:
        return str(p)


def _skip(p: pathlib.Path) -> bool:
    return any(part in SKIP_DIRS for part in p.parts)


def check_sensitive_names() -> list:
    hits = []
    for p in ROOT.rglob("*"):
        if not p.is_file() or _skip(p):
            continue
        if NAME_PAT.search(p.name):
            hits.append("%s  [%d KB]" % (_rel(p), p.stat().st_size // 1024))
    return hits


def check_hardcoded_secrets() -> list:
    hits = []
    for pat in ("*.py", "*.html", "*.js", "*.mjs", "*.txt", "*.md", "*.json"):
        for p in ROOT.rglob(pat):
            if _skip(p):
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            for i, line in enumerate(text.splitlines(), 1):
                for name, rx in SECRET_PATS.items():
                    if rx.search(line):
                        hits.append("%s:%d  [%s]" % (_rel(p), i, name))
    return hits


def check_ignore_rules() -> list:
    ig_path = ROOT / ".gitignore"
    if not ig_path.is_file():
        return [".gitignore 不存在"]
    lines = [ln.strip() for ln in ig_path.read_text(encoding="utf-8").splitlines()]
    missing = []
    for rule in REQUIRED_IGNORE:
        if rule not in lines:
            key = rule.replace("*.", "")
            if not any(key in ln for ln in lines):
                missing.append(rule)
    return missing


def check_git_scope():
    if not (ROOT / ".git").is_dir():
        return 0, ["（尚未 git init —— 跳过）"]
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=str(ROOT), capture_output=True, timeout=120,
        )
        # ⚠️ Windows 默认 GBK 解码会炸（git 输出含 UTF-8 文件名）⇒ 强制 utf-8
        out = proc.stdout.decode("utf-8", errors="replace").splitlines()
    except Exception as e:
        return 0, ["git 调用失败：%s" % e]
    risky = []
    for f in out:
        low = f.lower()
        if (low.endswith("cookies.json") or low == ".env" or low.endswith(".exe")
                or low.startswith(".cursor/") or low.startswith(".codegraph/")):
            risky.append(f)
            continue
        # ⚠️ data/ 下**允许**放行两类脱敏文件（见 .gitignore）：
        #    - data/accounts/*.example.yaml  脱敏后的账号档案示例
        #    - data/accounts/sim_*.yaml       内部模拟身份档案
        #    - data/fixtures/module_b/*.csv   合成夹具（synthetic）
        #    其余 data/ 内容（真实采集数据、真实账号档案）一律高危。
        if low.startswith("data/"):
            allowed = (
                (low.startswith("data/accounts/") and
                 (low.endswith(".example.yaml") or
                  pathlib.PurePosixPath(low).name.startswith("sim_"))) or
                (low.startswith("data/fixtures/module_b/") and low.endswith(".csv"))
            )
            if not allowed:
                risky.append(f)
    return len(out), risky


def main() -> int:
    print("=" * 72)
    print("  上线前校验（prepublish check）")
    print("=" * 72)

    ok = True

    print("\n[1] 敏感文件名")
    names = check_sensitive_names()
    if names:
        for n in names:
            print("  ! %s" % n)
        print("     -> 确认它们已被 .gitignore 排除（见下方 [3]）")
    else:
        print("  OK 无")

    print("\n[2] 疑似硬编码密钥（只报位置，不报值）")
    secrets = check_hardcoded_secrets()
    if secrets:
        for s in secrets:
            print("  ! %s" % s)
        print("     -> 逐个确认是否为测试夹具（假值可接受），真值必须移除")
    else:
        print("  OK 无")

    print("\n[3] .gitignore 规则覆盖")
    missing = check_ignore_rules()
    if missing:
        ok = False
        for m in missing:
            print("  MISSING: %s" % m)
    else:
        print("  OK 全部覆盖")

    print("\n[4] Git 实际纳入范围")
    count, risky = check_git_scope()
    if risky and risky != ["（尚未 git init —— 跳过）"]:
        ok = False
        print("  RISK: %d 个文件中含高风险项：" % count)
        for r in risky[:20]:
            print("     %s" % r)
    else:
        print("  OK %s —— 无高风险项" % (count if count else "尚未 init"))

    print()
    print("=" * 72)
    print("  结果：", "通过" if ok else "有必须处理的问题")
    print("=" * 72)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
