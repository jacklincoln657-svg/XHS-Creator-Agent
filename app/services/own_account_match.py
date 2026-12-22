"""自有作品关联：noteId 优先，规范化 URL 次之；禁止标题相似度合并。"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from app.models.own_account import MatchStatus
from app.services.own_account_urls import extract_note_id, normalize_url_key


def _nid(row: Dict[str, Any]) -> str:
    for k in ("note_id", "id", "noteId"):
        v = row.get(k)
        if v:
            s = str(v).strip()
            if s:
                return s
    url = row.get("url") or row.get("public_url") or ""
    return extract_note_id(str(url))


def join_public_and_creator(
    public_rows: List[Dict[str, Any]],
    creator_rows: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """返回统一行：note_id, public, creator, match_status, match_method。

    不按标题 / 话题 / 发布时间合并。同 noteId 只保留首次出现的行。
    """
    pub_by_id: Dict[str, Dict[str, Any]] = {}
    pub_order: List[str] = []
    for row in public_rows or []:
        if not isinstance(row, dict):
            continue
        nid = _nid(row)
        if not nid or nid in pub_by_id:
            continue
        pub_by_id[nid] = row
        pub_order.append(nid)

    cre_by_id: Dict[str, Dict[str, Any]] = {}
    cre_order: List[str] = []
    for row in creator_rows or []:
        if not isinstance(row, dict):
            continue
        nid = _nid(row)
        if not nid or nid in cre_by_id:
            continue
        cre_by_id[nid] = row
        cre_order.append(nid)

    # URL 次级索引（仅当公开 URL 可抽出 noteId 键）
    cre_by_url_key: Dict[str, str] = {}
    for nid, row in cre_by_id.items():
        key = normalize_url_key(str(row.get("url") or ""))
        if key and key not in cre_by_url_key:
            cre_by_url_key[key] = nid

    out: List[Dict[str, Any]] = []
    seen: set = set()

    for nid in pub_order:
        pub = pub_by_id[nid]
        cre = cre_by_id.get(nid)
        method: str | None = "note_id" if cre is not None else None
        status: MatchStatus = "MATCHED" if cre is not None else "PUBLIC_ONLY"

        if cre is None:
            key = normalize_url_key(str(pub.get("url") or ""))
            alt = cre_by_url_key.get(key) if key else None
            if alt and alt in cre_by_id:
                cre = cre_by_id[alt]
                method = "public_url"
                status = "MATCHED"

        seen.add(nid)
        out.append(
            {
                "note_id": nid,
                "public": pub,
                "creator": cre,
                "match_status": status,
                "match_method": method,
            }
        )

    for nid in cre_order:
        if nid in seen:
            continue
        seen.add(nid)
        out.append(
            {
                "note_id": nid,
                "public": None,
                "creator": cre_by_id[nid],
                "match_status": "CREATOR_ONLY",
                "match_method": None,
            }
        )

    return out


def summarize_matches(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    out = {
        "MATCHED": 0,
        "PUBLIC_ONLY": 0,
        "CREATOR_ONLY": 0,
        "UNMATCHED": 0,
        "AMBIGUOUS": 0,
        "total": len(rows or []),
    }
    for r in rows or []:
        st = str(r.get("match_status") or "UNMATCHED")
        if st in out:
            out[st] += 1
        else:
            out["UNMATCHED"] += 1
    return out


def assert_comment_belongs(
    *,
    requested_note_id: str,
    comment: Dict[str, Any],
) -> Tuple[bool, str]:
    """评论归属：请求侧 noteId 为准；若评论自带 noteId 且冲突则失败。"""
    req = (requested_note_id or "").strip()
    if not req:
        return False, "missing_requested_note_id"
    if not isinstance(comment, dict):
        return False, "invalid_comment"
    for k in ("note_id", "noteId", "target_note_id"):
        raw = comment.get(k)
        if raw is None or str(raw).strip() == "":
            continue
        got = str(raw).strip()
        if got != req:
            return False, f"comment_note_id_mismatch:{got}"
    return True, "requested_note_id"
