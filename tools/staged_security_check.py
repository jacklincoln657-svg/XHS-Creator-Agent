"""暂存区安全核查（首次提交前）。

比 prepublish 的粗判据更细：逐类确认**要提交的文件**里
没有 .env / Cookie / 真实数据集 / 真实账号文件。

判据分两层：
  1. **路径层**：是否存在被排除的高危目录（data/raw、data/fixtures/own_account 等）
  2. **内容层**：纳入文件里是否出现真实账号 UID / 登录态特征

⚠️ 真实 UID 出现在**测试代码**里属既有设计（字符串夹具，纯本地），
   这里单独列出供人工确认，不自动判定失败。
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]

# ⚠️ 不硬编码任何真实账号标识。
#    传入真实 UID 做扫描：python tools/staged_security_check.py <uid> [昵称]
#    不传参数则跳过第 [4] 项（真实账号标识检查）。
_args = sys.argv[1:]
REAL_UID = _args[0] if len(_args) >= 1 else ""
REAL_NAME = _args[1] if len(_args) >= 2 else ""

# 绝不允许出现在提交内容里的登录态特征
CRED_PATTERNS = {
    "web_session": re.compile(r"web_session\s*[=:]\s*[\"']?[A-Za-z0-9_\-]{8,}"),
    "a1_token": re.compile(r"\ba1\s*[=:]\s*[\"']?[A-Za-z0-9_\-]{16,}"),
    "id_token": re.compile(r"id_token\s*[=:]\s*[\"']?[A-Za-z0-9_\-]{16,}"),
    "cookie_header": re.compile(r"(?i)cookie:\s*[^\n]{20,}"),
}

# 高危目录前缀（相对仓库根）
FORBIDDEN_PREFIXES = (
    "data/raw/",
    "data/debug/",
    "data/output/",
    "data/data/",
    "data/fixtures/own_account/",
    "tools/xiaohongshu-mcp/cookies.json",
)


def git_files() -> list[str]:
    p = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=str(ROOT), capture_output=True, timeout=180,
    )
    return p.stdout.decode("utf-8", errors="replace").splitlines()


def main() -> int:
    files = [f for f in git_files() if f.strip()]
    ok = True

    print("=" * 68)
    print("  暂存区安全核查")
    print("=" * 68)
    print("待提交文件数：%d" % len(files))

    # --- 1. 路径层 ---
    print("\n[1] 高危路径检查")
    bad_paths = [f for f in files if f.startswith(FORBIDDEN_PREFIXES)]
    if bad_paths:
        ok = False
        for f in bad_paths[:20]:
            print("  ✗ %s" % f)
    else:
        print("  OK 无高危目录内容")

    # --- 2. 凭据层 ---
    print("\n[2] 登录态 / 凭据特征检查")
    cred_hits = []
    for f in files:
        p = ROOT / f
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for name, rx in CRED_PATTERNS.items():
            if rx.search(text):
                cred_hits.append((f, name))
    if cred_hits:
        ok = False
        for f, name in cred_hits[:20]:
            print("  ✗ %s  [%s]" % (f, name))
    else:
        print("  OK 未发现登录态特征")

    # --- 3. .env ---
    print("\n[3] 环境变量文件检查")
    envs = [f for f in files if pathlib.PurePath(f).name == ".env" or f.endswith(".env")]
    if envs:
        ok = False
        for f in envs[:20]:
            print("  ✗ %s" % f)
    else:
        print("  OK 无 .env 文件")

    # --- 4. 真实账号标识（提示人工确认）---
    print("\n[4] 真实账号标识出现位置（**需人工确认**，不自动判失败）")
    if not REAL_UID:
        print("  – 未提供真实标识参数，跳过")
        print("    用法：python tools/staged_security_check.py <uid> [昵称]")
    else:
        uid_files = []
        for f in files:
            p = ROOT / f
            if not p.is_file():
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            if REAL_UID in text or (REAL_NAME and REAL_NAME in text):
                uid_files.append(f)
        if uid_files:
            print("  ⚠ 以下 %d 个文件含真实账号标识：" % len(uid_files))
            for f in uid_files:
                kind = "示例/夹具" if (
                    f.startswith("data/") or f.startswith("tests/") or f.startswith("scripts/")
                ) else "⚠ 文档/其他"
                print("    - %s  (%s)" % (f, kind))
            print("  → 请确认这些位置均为**测试夹具或文档说明**，不含真实数据正文。")
        else:
            print("  OK 未发现真实账号标识")

    print("\n" + "=" * 68)
    print("  结果：", "通过" if ok else "有必须处理的问题")
    print("=" * 68)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
