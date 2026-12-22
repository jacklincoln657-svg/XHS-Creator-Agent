"""自有账号评论资料汇总（M3）。

设计要点
--------
1. **纯数据加工，零 LLM 调用** —— 只做汇总/编号/截断，不做语义判断。
2. **输入与输出解耦**：
   - 输入：Dataset 的 ``work.comments``（原始评论）
   - 可选输入：单篇 ``comment_snapshot``（M2 产出的分析结果）
   - 输出：一份可复用的汇总文件（MD + JSON）
3. **评论编号稳定**：``{作品序号}-{评论序号}``，例如 ``W1-3``。
   LLM 在报告里引用该编号，可直接回溯到汇总文件中的原文。
4. **长文本截断**：默认 200 字，保留原话可引用性，同时控制文件体积。
5. **不写原始评论全文进 JSON**：JSON 版只存截断后的文本。

落盘位置
--------
- 汇总文件：``data/raw/own_account/audience_digest/{dataset_id}.md`` / ``.json``
- 采集产物（临时）：``data/raw/own_account/audience_tmp/{run_id}/`` —— 由 M5 负责清理
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

# ---------------------------------------------------------------- 路径常量

OWN_ACCOUNT_ROOT = Path("data/raw/own_account")
DIGEST_DIR = OWN_ACCOUNT_ROOT / "audience_digest"
TMP_DIR = OWN_ACCOUNT_ROOT / "audience_tmp"

# ---------------------------------------------------------------- 默认参数

#: 评论正文截断长度（保留原话可引用性，同时控制文件体积）
DEFAULT_TEXT_LIMIT = 200

#: 单篇快照里各字段的中文标签（与 CommentAnalysisSnapshot 对齐）
SNAPSHOT_LABELS = (
    ("discussion_topic", "讨论话题"),
    ("consensus", "基本共识"),
    ("controversy", "主要分歧"),
    ("audience_dislikes", "受众雷点"),
    ("core_viewpoints", "补充干货"),
    ("sentiment_trend", "氛围情绪"),
    ("golden_quotes", "典型原话"),
)


@dataclass
class DigestComment:
    """汇总文件里的一条评论。"""

    ref: str  # 稳定编号，如 "W1-3"
    text: str  # 截断后的正文
    likes: Optional[int] = None
    attribution_ok: bool = True
    is_reply: bool = False
    truncated: bool = False
    is_author: bool = False  # 是否为账号本人（作者置顶引导语/链接/活动预告）

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ref": self.ref,
            "text": self.text,
            "likes": self.likes,
            "attribution_ok": self.attribution_ok,
            "is_reply": self.is_reply,
            "truncated": self.truncated,
            "is_author": self.is_author,
        }


@dataclass
class DigestWork:
    """汇总文件里的一篇作品。"""

    index: int  # 1 起
    note_id: str
    title: str
    comments: List[DigestComment] = field(default_factory=list)
    snapshot: Optional[Dict[str, Any]] = None  # 单篇观察（M2 产出，可缺）
    snapshot_status: str = "absent"  # present / absent / failed

    @property
    def ref_prefix(self) -> str:
        return f"W{self.index}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "note_id": self.note_id,
            "title": self.title,
            "comment_count": len(self.comments),
            "comments": [c.to_dict() for c in self.comments],
            "snapshot": self.snapshot,
            "snapshot_status": self.snapshot_status,
        }


@dataclass
class AudienceDigest:
    """账号级评论资料汇总。"""

    dataset_id: str
    account_role: str
    account_label: str
    homepage_url: str
    works: List[DigestWork] = field(default_factory=list)
    known_limits: List[str] = field(default_factory=list)
    generated_at: str = ""
    text_limit: int = DEFAULT_TEXT_LIMIT
    source_note: str = ""
    author_prompts: List[Dict[str, Any]] = field(default_factory=list)
    """账号本人发布的评论（置顶引导语 / 书籍链接 / 活动预告）。

    这些**不是读者反馈**，必须排除在受众分析之外；但对理解"作者如何引导互动"
    有参考价值，故单独留存并在汇总文件中单列一节。
    """

    # ---------------------------------------------------------- 统计

    @property
    def total_comments(self) -> int:
        """采集到的评论总数（含作者本人）。"""
        return sum(len(w.comments) for w in self.works) + self.author_comment_count

    @property
    def attributed_comments(self) -> int:
        return sum(1 for w in self.works for c in w.comments if c.attribution_ok)

    @property
    def works_with_comments(self) -> int:
        return sum(1 for w in self.works if w.comments)

    @property
    def works_without_comments(self) -> int:
        return len(self.works) - self.works_with_comments

    @property
    def works_with_snapshot(self) -> int:
        return sum(1 for w in self.works if w.snapshot_status == "present")

    @property
    def author_comment_count(self) -> int:
        return len(self.author_prompts)

    @property
    def reader_comment_count(self) -> int:
        """真正来自读者的评论数（已排除作者本人）= 纳入分析的数量。"""
        return sum(len(w.comments) for w in self.works)

    # ---------------------------------------------------------- 序列化

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "account_role": self.account_role,
            "account_label": self.account_label,
            "homepage_url": self.homepage_url,
            "generated_at": self.generated_at,
            "text_limit": self.text_limit,
            "source_note": self.source_note,
            "stats": {
                "works_total": len(self.works),
                "works_with_comments": self.works_with_comments,
                "works_without_comments": self.works_without_comments,
                "works_with_snapshot": self.works_with_snapshot,
                "comments_total": self.total_comments,
                "comments_included": self.reader_comment_count,
                "author_comments_excluded": self.author_comment_count,
                "comments_attributed": self.attributed_comments,
            },
            "known_limits": list(self.known_limits),
            "author_prompts": list(self.author_prompts),
            "works": [w.to_dict() for w in self.works],
        }

    def to_markdown(self) -> str:
        """渲染成给人 / LLM 读的 Markdown。"""
        lines: List[str] = []
        a = lines.append

        a("# 自有账号评论资料汇总")
        a("")
        a(f"- 账号标签：{self.account_label}")
        a(f"- dataset_id：`{self.dataset_id}`")
        a(f"- 账号角色：`{self.account_role}`")
        a(f"- 主页：{self.homepage_url}")
        a(f"- 生成时间：{self.generated_at}")
        if self.source_note:
            a(f"- 数据说明：{self.source_note}")
        a("")
        a("## 覆盖情况")
        a("")
        a(f"- 作品总数：{len(self.works)}")
        a(f"- 有评论的作品：{self.works_with_comments}")
        a(f"- 无评论的作品：{self.works_without_comments}")
        a(f"- 评论总数：{self.total_comments}")
        a(f"- 其中账号本人评论（已排除）：{self.author_comment_count}")
        a(f"- **读者评论（纳入分析）：{self.reader_comment_count}**")
        a(f"- 已归属评论：{self.attributed_comments}")
        a(f"- 含单篇观察的作品：{self.works_with_snapshot}")
        a(f"- 评论正文截断长度：{self.text_limit} 字")
        a("")
        if self.known_limits:
            a("### 已知限制（采集层）")
            a("")
            for lim in self.known_limits:
                a(f"- {lim}")
            a("")

        if self.author_prompts:
            a("### 账号本人的置顶引导语（不计入读者反馈）")
            a("")
            a("以下内容由账号本人发布，属于作者引导，不是读者留言。")
            a("进行受众分析时**必须忽略**，仅供理解作者如何引导互动时参考。")
            a("")
            for p in self.author_prompts:
                a(f"- `{p.get('ref', '')}` [{p.get('work_ref', '')}] {p.get('text', '')}")
            a("")

        a("## 作品清单")
        a("")
        for w in self.works:
            a(
                f"- `{w.ref_prefix}` [{len(w.comments)} 条] "
                f"{w.title}（note_id=`{w.note_id}`）"
            )
        a("")

        a("## 逐篇详情")
        a("")
        for w in self.works:
            a("---")
            a("")
            a(
                f"### {w.ref_prefix} {w.title}  "
                f"`note_id={w.note_id}` · 评论 {len(w.comments)} 条"
            )
            a("")

            if w.snapshot_status == "present" and w.snapshot:
                a("#### 单篇观察")
                a("")
                for key, label in SNAPSHOT_LABELS:
                    val = w.snapshot.get(key)
                    if not val:
                        continue
                    if isinstance(val, list):
                        for item in val:
                            a(f"- {label}：{item}")
                    else:
                        a(f"- {label}：{val}")
                a("")
            elif w.snapshot_status == "failed":
                a("#### 单篇观察")
                a("")
                a("- （本篇单篇分析失败，未获得观察结果）")
                a("")

            if not w.comments:
                a("#### 评论原文")
                a("")
                a("（本篇未采集到评论）")
                a("")
                continue

            a("#### 评论原文")
            a("")
            for c in w.comments:
                flags = []
                if c.likes is not None:
                    flags.append(f"likes={c.likes}")
                if c.is_reply:
                    flags.append("回复")
                if not c.attribution_ok:
                    flags.append("归属存疑")
                if c.truncated:
                    flags.append("已截断")
                meta = " ".join(flags)
                a(f"- `[{c.ref}]`" + (f" ({meta})" if meta else "") + f" {c.text}")
            a("")

        return "\n".join(lines)


# ---------------------------------------------------------------- 构建


def _truncate(text: str, limit: int) -> tuple:
    """截断文本；返回 (截断后文本, 是否被截断)。"""
    t = (text or "").strip()
    if limit <= 0 or len(t) <= limit:
        return t, False
    return t[:limit], True


def _iter_comments(work: Any) -> List[Any]:
    """遍历作品的评论（不同数据集版本字段名可能不同，做兼容）。"""
    for key in ("comments", "comments_raw"):
        rows = getattr(work, key, None)
        if rows:
            return list(rows)
    return []


def build_digest(
    dataset: Any,
    *,
    snapshots: Optional[Dict[str, Dict[str, Any]]] = None,
    snapshot_status: Optional[Dict[str, str]] = None,
    text_limit: int = DEFAULT_TEXT_LIMIT,
    source_note: str = "",
    generated_at: str = "",
    max_works: Optional[int] = None,
    account_name: str = "",
) -> AudienceDigest:
    """把一个 Dataset 的多篇作品评论汇总成 ``AudienceDigest``。

    参数
    ----
    dataset:
        ``AccountPerformanceDataset``（来自 ``own_account_store.load_dataset``）。
    snapshots:
        ``{note_id: snapshot_dict}`` —— M2 产出的单篇观察，可缺。
    snapshot_status:
        ``{note_id: "present"|"absent"|"failed"}`` —— 单篇观察状态。
    text_limit:
        评论正文截断长度。
    source_note:
        写进汇总文件的数据说明（如"本数据集为他人公开账号语料"）。
    max_works:
        只取前 N 篇作品（None = 全部）。被跳过的篇目会在 ``known_limits`` 注明。
    account_name:
        账号的真实显示名（如「谈亦默」）。``display_label`` 可能是
        「外部测试语料」这类角色标签，不适合当账号名呈现。
    """
    snapshots = snapshots or {}
    snapshot_status = snapshot_status or {}

    # ★ 账号身份集合：用于识别并排除"作者本人发布的评论"
    author_ids = set()
    for key in ("account_user_id", "author_id"):
        v = (getattr(dataset, key, "") or "").strip()
        if v:
            author_ids.add(v)
    for w in list(getattr(dataset, "works", []) or []):
        an = (getattr(w, "author", "") or "").strip()
        if an:
            author_ids.add(an)

    works_all = list(getattr(dataset, "works", []) or [])
    skipped = 0
    if max_works is not None and len(works_all) > int(max_works):
        skipped = len(works_all) - int(max_works)
        works_all = works_all[: int(max_works)]

    digest = AudienceDigest(
        dataset_id=getattr(dataset, "dataset_id", "") or "",
        account_role=getattr(dataset, "account_role", "") or "",
        # 账号名优先级：显式传入 > 作品作者名 > dataset.display_label
        # （display_label 现在是采集时回填的真实昵称；旧数据可能是角色标签）
        account_label=account_name
        or _derive_account_name(works_all)
        or getattr(dataset, "display_label", "")
        or "",
        homepage_url=getattr(dataset, "homepage_url", "") or "",
        known_limits=list(getattr(dataset, "known_limits", []) or []),
        generated_at=generated_at,
        text_limit=int(text_limit),
        source_note=source_note,
    )

    if skipped:
        digest.known_limits.append(
            f"受单次分析篇数上限限制，本次仅分析前 {max_works} 篇作品，"
            f"另有 {skipped} 篇未纳入。"
        )

    for idx, work in enumerate(works_all, start=1):
        dw = DigestWork(
            index=idx,
            note_id=getattr(work, "note_id", "") or "",
            title=(getattr(work, "title", "") or "").strip(),
        )

        status = snapshot_status.get(dw.note_id)
        if dw.note_id in snapshots:
            dw.snapshot = snapshots[dw.note_id]
            dw.snapshot_status = status or "present"
        else:
            dw.snapshot_status = status or "absent"

        for c in _iter_comments(work):
            text, truncated = _truncate(getattr(c, "text", "") or "", text_limit)
            if not text:
                continue

            # ★ 作者本人发布的评论（置顶引导语/链接/活动预告）不是读者反馈，
            #   必须排除在受众分析之外，否则会污染画像结论。
            if _is_author_comment(c, author_ids):
                digest.author_prompts.append(
                    {
                        "ref": f"{dw.ref_prefix}-A{len(digest.author_prompts) + 1}",
                        "work_ref": dw.ref_prefix,
                        "note_id": dw.note_id,
                        "text": text,
                        "likes": getattr(c, "likes", None),
                    }
                )
                continue

            dw.comments.append(
                DigestComment(
                    ref=f"{dw.ref_prefix}-{len(dw.comments) + 1}",
                    text=text,
                    likes=getattr(c, "likes", None),
                    attribution_ok=bool(getattr(c, "attribution_ok", True)),
                    is_reply=bool(getattr(c, "is_reply", False)),
                    truncated=truncated,
                )
            )

        digest.works.append(dw)

    return digest


def _derive_account_name(works: List[Any]) -> str:
    """从作品的作者名推导账号显示名。

    ``dataset.display_label`` 可能是「外部测试语料」这类**角色标签**，
    不适合当账号名呈现；真实账号名在 ``works[].author``。
    """
    names = set()
    for w in works or []:
        a = (getattr(w, "author", "") or "").strip()
        if a:
            names.add(a)
    if len(names) == 1:
        return next(iter(names))
    return ""


def _is_author_comment(comment: Any, author_ids: set) -> bool:
    """判断一条评论是否由账号本人发布。

    判定依据（按可靠性排序）：
    1. ``author_id`` 与账号 user_id 一致 —— 最可靠
    2. ``author`` 与作品作者名一致 —— 兜底（部分采集路径没有 author_id）
    """
    if not author_ids:
        return False
    aid = (getattr(comment, "author_id", "") or "").strip()
    if aid and aid in author_ids:
        return True
    aname = (getattr(comment, "author", "") or "").strip()
    return bool(aname and aname in author_ids)


# ---------------------------------------------------------------- 落盘


def digest_paths(dataset_id: str) -> tuple:
    """返回 (markdown 路径, json 路径)。"""
    return (
        DIGEST_DIR / f"{dataset_id}.md",
        DIGEST_DIR / f"{dataset_id}.json",
    )


def save_digest(digest: AudienceDigest) -> tuple:
    """落盘汇总文件，返回 (md 路径, json 路径)。"""
    md_path, json_path = digest_paths(digest.dataset_id)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(digest.to_markdown(), encoding="utf-8")
    json_path.write_text(
        json.dumps(digest.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return md_path, json_path


def load_digest(dataset_id: str) -> Optional[AudienceDigest]:
    """读取已落盘的汇总文件（仅 JSON 版足够还原）。"""
    _, json_path = digest_paths(dataset_id)
    if not json_path.exists():
        return None
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    digest = AudienceDigest(
        dataset_id=data.get("dataset_id", ""),
        account_role=data.get("account_role", ""),
        account_label=data.get("account_label", ""),
        homepage_url=data.get("homepage_url", ""),
        known_limits=list(data.get("known_limits") or []),
        generated_at=data.get("generated_at", ""),
        text_limit=int(data.get("text_limit") or DEFAULT_TEXT_LIMIT),
        source_note=data.get("source_note", ""),
        author_prompts=list(data.get("author_prompts") or []),
    )
    for w in data.get("works") or []:
        dw = DigestWork(
            index=int(w.get("index") or 0),
            note_id=w.get("note_id", ""),
            title=w.get("title", ""),
            snapshot=w.get("snapshot"),
            snapshot_status=w.get("snapshot_status", "absent"),
        )
        for c in w.get("comments") or []:
            dw.comments.append(
                DigestComment(
                    ref=c.get("ref", ""),
                    text=c.get("text", ""),
                    likes=c.get("likes"),
                    attribution_ok=bool(c.get("attribution_ok", True)),
                    is_reply=bool(c.get("is_reply", False)),
                    truncated=bool(c.get("truncated", False)),
                )
            )
        digest.works.append(dw)
    return digest


__all__ = [
    "AudienceDigest",
    "DigestWork",
    "DigestComment",
    "build_digest",
    "save_digest",
    "load_digest",
    "digest_paths",
    "DEFAULT_TEXT_LIMIT",
    "DIGEST_DIR",
    "TMP_DIR",
]
