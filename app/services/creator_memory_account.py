"""CreatorMemory 账号身份解析（唯一权威来源）。

两条解析路径，**都不接受调用方直接声明的账号键**：

1. **从 Dataset 追溯**（写入侧，唯一权威）
   `dataset_id → AccountPerformanceDataset → account_role / account_user_id
   → build_owner_account_key()`
   可信自有账号判定（**四项全满足**）：
   - `account_role == "own"`
   - `account_user_id` 匹配 24 位十六进制
   - `homepage_url` 解析出的 UID 与 `account_user_id` **完全一致**
   - 与 YAML 显式绑定（若提供）一致

   模拟身份判定（**独立分支，三项全满足**）：
   - `account_role == "simulated"`
   - `simulated_identity` 存在，且 `simulated_identity.account_user_id`
     与 `account_user_id` 一致
   - `homepage_url` 解析出的 UID 与
     `simulated_identity.source_platform_user_id` 一致
     （原型账号必须是可核验的公开账号）

2. **从 YAML 绑定读取**（读取/注入侧）
   `account_id → data/accounts/{account_id}.yaml → owner_account_key`
   **只读显式绑定字段**，绝不根据 YAML 文件名或 account_id 猜测
   小红书账号对应关系。字段缺失 → 返回空串 → 不读、不注入。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from app.services.creator_memory_store import (
    build_owner_account_key,
    is_simulated_owner_key,
    is_valid_owner_account_key,
)

# 小红书主页路径：/user/profile/{uid}
_PROFILE_PATH_RE = re.compile(r"^/user/profile/([a-zA-Z0-9]+)", re.I)


def _accounts_dir():
    from app.services.intent_analyzer import ACCOUNTS_DIR

    return ACCOUNTS_DIR


def parse_homepage_uid(homepage_url: str) -> str:
    """从 homepage_url 解析 UID；解析不出返回空串。

    与 `creator_reference_urls.parse_homepage_url` 同口径：
    `/user/profile/{uid}`（可带后续路径段）。
    """
    raw = (homepage_url or "").strip()
    if not raw:
        return ""
    path = urlparse(raw).path or ""
    m = _PROFILE_PATH_RE.match(path)
    return m.group(1) if m else ""


def check_dataset_identity(ds) -> Tuple[str, str]:
    """校验 Dataset 的账号身份。

    返回 `(owner_account_key, reason)`：
    - 成功：键非空，reason 为空串
    - 失败：键为空串，reason 说明拒绝原因

    `own` 分支规则**完全不变**；`simulated` 走**独立分支**，
    两者产出的键分别落在 `own_*` 与 `sim_*` 命名空间，互不混淆。
    """
    role = (getattr(ds, "account_role", "") or "").strip()
    if role == "simulated":
        return _check_simulated_identity(ds)
    if role != "own":
        return "", (
            f"只允许自有账号（account_role=own）进入长期记忆，"
            f"当前为 {role or '未知'}"
        )

    uid = (getattr(ds, "account_user_id", "") or "").strip().lower()
    key = build_owner_account_key(uid, role)
    if not key:
        return "", f"account_user_id 格式非法，拒绝生成账号键：{uid!r}"

    # homepage_url 解析出的 UID 必须与 account_user_id 完全一致
    homepage_uid = parse_homepage_uid(getattr(ds, "homepage_url", "") or "")
    if not homepage_uid:
        return "", (
            "homepage_url 无法解析出 UID，账号身份无法验证，拒绝写入长期记忆"
        )
    if homepage_uid.lower() != uid:
        return "", (
            f"homepage_url 解析出的 UID（{homepage_uid}）与 "
            f"account_user_id（{uid}）不一致，拒绝写入长期记忆"
        )
    return key, ""


def _check_simulated_identity(ds) -> Tuple[str, str]:
    """模拟身份校验（`account_role == "simulated"` 独立分支）。

    三项全满足才放行：
    1. `account_user_id` 本身是合法的 `sim_*` 键；
    2. `simulated_identity` 存在，且其 `account_user_id` 与之���致；
    3. `homepage_url` 解析出的原型 UID 与
       `simulated_identity.source_platform_user_id` 一致。

    **不要求**原型 UID 是登录用户的账号 —— 原型是他人公开账号，
    模拟身份不构成对该账号的拥有权。
    """
    uid = (getattr(ds, "account_user_id", "") or "").strip()
    key = build_owner_account_key(uid, "simulated")
    if not key:
        return "", (
            f"模拟身份的 account_user_id 格式非法（应为 sim_*），"
            f"拒绝生成账号键：{uid!r}"
        )

    sim = getattr(ds, "simulated_identity", None)
    if sim is None:
        return "", (
            "模拟身份 Dataset 缺少 simulated_identity，"
            "无法核验原型来源，拒绝写入长期记忆"
        )

    sim_uid = (getattr(sim, "account_user_id", "") or "").strip()
    if not sim_uid:
        return "", "simulated_identity 缺少 account_user_id，拒绝写入长期记忆"
    if sim_uid != uid:
        return "", (
            f"simulated_identity.account_user_id（{sim_uid}）与 "
            f"Dataset account_user_id（{uid}）不一致，拒绝写入长期记忆"
        )

    src_uid = (getattr(sim, "source_platform_user_id", "") or "").strip()
    if not src_uid:
        return "", (
            "simulated_identity 缺少 source_platform_user_id（原型账号），"
            "拒绝写入长期记忆"
        )

    homepage_uid = parse_homepage_uid(getattr(ds, "homepage_url", "") or "")
    if not homepage_uid:
        return "", (
            "homepage_url 无法解析出原型 UID，模拟身份来源无法验证，"
            "拒绝写入长期记忆"
        )
    if homepage_uid.lower() != src_uid.lower():
        return "", (
            f"homepage_url 解析出的原型 UID（{homepage_uid}）与 "
            f"simulated_identity.source_platform_user_id（{src_uid}）不一致，"
            "拒绝写入长期记忆"
        )
    return key, ""


def resolve_owner_account_key_from_dataset(
    dataset_id: str,
    *,
    yaml_account_id: str = "",
) -> Tuple[str, str]:
    """从可信 Dataset 解析 owner_account_key。

    返回 `(owner_account_key, reason)`：
    - 成功：键非空，reason 为空串
    - 失败：键为空串，reason 说明拒绝原因
    """
    if not (dataset_id or "").strip():
        return "", "dataset_id 为空，无法追溯账号身份"

    try:
        from app.services.own_account_store import load_dataset

        ds = load_dataset(dataset_id)
    except Exception as e:
        return "", f"dataset 载入失败：{type(e).__name__}"
    if ds is None:
        return "", f"dataset 不存在：{dataset_id}"

    key, reason = check_dataset_identity(ds)
    if not key:
        return "", reason

    # 若提供 YAML 绑定，必须一致
    if (yaml_account_id or "").strip():
        yaml_key = resolve_owner_account_key_from_yaml(yaml_account_id)
        if not yaml_key:
            return "", (
                f"YAML 账号 {yaml_account_id} 未绑定 owner_account_key，"
                "不得写入长期记忆"
            )
        if yaml_key != key:
            return "", f"YAML 绑定与 Dataset 账号不一致：{yaml_key} != {key}"
    return key, ""


def resolve_owner_account_key_from_yaml(account_id: str) -> str:
    """读取 YAML 中的显式 `owner_account_key` 绑定。

    **不做任何猜测**：字段缺失 / 文件不存在 / 格式非法 → 空串。
    """
    aid = (account_id or "").strip()
    if not aid:
        return ""
    try:
        import yaml

        base = _accounts_dir()
        p = base / f"{aid}.yaml"
        if not p.exists():
            alt = base / f"{aid}.example.yaml"
            p = alt if alt.exists() else p
        if not p.exists():
            return ""
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    raw = data.get("owner_account_key")
    key = (raw or "").strip() if isinstance(raw, str) else ""
    if not is_valid_owner_account_key(key):
        return ""
    return key


def verify_same_owner(dataset_key: str, yaml_key: str) -> bool:
    """两处账号键是否指向同一主体（仅在两者都合法且非空时成立）。"""
    a = (dataset_key or "").strip()
    b = (yaml_key or "").strip()
    if not is_valid_owner_account_key(a) or not is_valid_owner_account_key(b):
        return False
    return a == b


def list_bound_accounts() -> list[Dict[str, Any]]:
    """列出所有 YAML 账号及其绑定状态（管理页用）。

    同一 ``account_id`` 同时存在正式 ``<id>.yaml`` 与 ``<id>.example.yaml`` 时，
    仅保留正式文件：示例模板只是配置格式说明，后端解析本身也优先读正式文件，
    并列展示会产生两条同 id 记录并导致前端同时高亮。
    """
    out: list[Dict[str, Any]] = []
    try:
        base = _accounts_dir()
    except Exception:
        return out
    if not base.is_dir():
        return out
    try:
        files = sorted(base.glob("*.yaml"))
    except OSError:
        return out
    # 正式文件存在时，剔除对应的 .example.yaml 模板
    formal_stems = {p.stem for p in files if not p.name.endswith(".example.yaml")}
    files = [
        p for p in files
        if not p.name.endswith(".example.yaml")
        or p.name[:-len(".example.yaml")] not in formal_stems
    ]
    import yaml

    for p in files:
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        aid = str(data.get("account_id") or p.stem).strip()
        raw = data.get("owner_account_key")
        key = (raw or "").strip() if isinstance(raw, str) else ""
        valid = is_valid_owner_account_key(key)
        # 可读名称：取 YAML profile.niche（账号定位方向），供 UI 显示人话名。
        # 取不到就留空，由前端回退到 account_id。
        prof = data.get("profile")
        niche = ""
        if isinstance(prof, dict):
            niche = str(prof.get("niche") or "").strip()
        out.append(
            {
                "account_id": aid,
                "display_name": niche,
                "file": p.name,
                "owner_account_key": key if valid else "",
                "bound": valid,
                # 模拟身份标记：UI 必须据此区分「模拟身份」与「真实账号绑定」
                "simulated": bool(valid and is_simulated_owner_key(key)),
            }
        )
    return out


__all__ = [
    "parse_homepage_uid",
    "check_dataset_identity",
    "resolve_owner_account_key_from_dataset",
    "resolve_owner_account_key_from_yaml",
    "verify_same_owner",
    "list_bound_accounts",
]
