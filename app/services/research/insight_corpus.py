"""洞察语料入口：把本轮采集的评论整理成分析输入。

只读。数据来自 `data/raw/research_runs/{run_id}/insight_comments.json`
（洞察路径的 run 侧车）。

## 三条不可动的约定

1. **不去重、不合并、不重排**。入口层只做「读取 + 编号」：
   - 去重会改变该篇真实条数，覆盖账本的分母随之失真；
   - 位置索引必须与 sidecar 里的原始数组位置一一对应，
     否则下游的 `support_count` 无法核对；
   - 完全相同的评论本身可能是「共鸣点」信号，入口层无权判定其无价值。
   重复只在 :attr:`InsightCorpus.duplicate_groups` 里作为**统计指标**报告。
2. **只跳过空内容**（空白字符串）。
3. **索引是该篇内的 0 起位置**，不是平台 comment_id。
   采集层没有保留 comment_id，一旦重新采集，位置索引即失效。

## 另有一道准入门槛

清洗后有效评论数少于 `MIN_NOTE_COMMENTS`（30）的篇整篇不进入下游，
记入 :attr:`InsightCorpus.dropped`。⚠️ 这是**素材门槛**，不是采集完整性判断；
只过滤下游输入，sidecar 原样保留。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: 下游素材准入门槛：清洗后有效评论数少于此值的篇不进入 A/B/C 分析。
#: 依据：评论过少的篇不足以形成讨论样本，混进整体分析只会干扰判断。
#: ⚠️ 这是**素材门槛**，不是采集完整性判断（不看 stop_reason）。
#: 只过滤下游输入，原始 sidecar 保留。
MIN_NOTE_COMMENTS = 30


@dataclass
class CorpusNote:
    """一篇笔记的评论语料。"""

    note_id: str
    url: str
    title: str
    source_keyword: str
    #: 已剔除空内容的评论文本，顺序与 sidecar 一致；
    #: 下标即**该篇内的位置索引**。
    comments: List[str] = field(default_factory=list)
    #: 采集层已移入 excluded 的评论（仅用于核对，不进入分析）。
    excluded_count: int = 0
    stop_reason: str = ""
    #: 笔记正文（评论的语境）。空串表示未取得；不影响该篇进入分析。
    body: str = ""

    @property
    def count(self) -> int:
        return len(self.comments)

    def indexed(self) -> List[Tuple[int, str]]:
        """(位置索引, 文本) 序列。"""
        return list(enumerate(self.comments))

    def to_summary(self) -> Dict[str, Any]:
        return {
            "note_id": self.note_id,
            "title": self.title,
            "comments": self.count,
            "excluded": self.excluded_count,
            "stop_reason": self.stop_reason,
            "body_chars": len(self.body),
        }


@dataclass
class InsightCorpus:
    """一次任务的完整语料。"""

    run_id: str = ""
    notes: List[CorpusNote] = field(default_factory=list)
    #: 因评论数不足准入门槛而被排除的笔记（**只影响下游输入，不改 sidecar**）。
    #: 每项 `{"note_id", "comments", "stop_reason"}` ⇒ 剔除可解释、可审计。
    dropped: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def dropped_comments(self) -> int:
        return sum(int(d.get("comments") or 0) for d in self.dropped)

    @property
    def total_comments(self) -> int:
        return sum(n.count for n in self.notes)

    def duplicate_groups(self) -> List[Dict[str, Any]]:
        """完全重复的评论（按篇内分组）。仅作统计，不删除。

        返回 `[{"note_id", "text", "indices"}]`，只含出现 2 次及以上的文本。
        """
        out: List[Dict[str, Any]] = []
        for note in self.notes:
            seen: Dict[str, List[int]] = {}
            for idx, text in note.indexed():
                seen.setdefault(text, []).append(idx)
            for text, indices in seen.items():
                if len(indices) > 1:
                    out.append(
                        {
                            "note_id": note.note_id,
                            "text": text,
                            "indices": indices,
                        }
                    )
        return out

    def summary(self) -> Dict[str, Any]:
        """核对摘要：每篇条数、全量合计、重复统计、被剔除的篇。"""
        dups = self.duplicate_groups()
        return {
            "run_id": self.run_id,
            "notes": len(self.notes),
            "total_comments": self.total_comments,
            "dropped_notes": len(self.dropped),
            "dropped_comments": self.dropped_comments,
            "duplicate_groups": len(dups),
            "duplicate_comments": sum(len(d["indices"]) for d in dups),
            "per_note": [n.to_summary() for n in self.notes],
        }


def _texts(raw: Any) -> List[str]:
    """取出非空评论文本，**保持原序、不去重**。"""
    out: List[str] = []
    for item in raw or []:
        if isinstance(item, str):
            text = item.strip()
        elif isinstance(item, dict):
            text = str(item.get("text") or item.get("content") or "").strip()
        else:
            text = str(item).strip()
        if text:
            out.append(text)
    return out


def parse_insight_corpus(
    payload: Dict[str, Any], *, min_comments: Optional[int] = None
) -> InsightCorpus:
    """从 sidecar JSON 解析语料。

    只保留 `entry == "keep"`、确有评论、且**未被判定为 noise** 的行。

    ⚠️ `stop_reason == "noise"` 表示该篇首批评论已判定「无分析价值」。
    新 run 中这类行的 `comments` 已为空（评论移入 `excluded`），本过滤对它们是冗余的；
    保留它是为了**兼容历史 run**：旧侧车里 noise 行的 comments 仍非空，
    若不按标签排除，它们会重新混进 A/B 分析素材。
    noise 行仍保留在侧车文件中供审计，只是不进入语料。

    ## 准入门槛（`min_comments`）

    清洗后有效评论数**少于** `min_comments` 的篇整篇排除，记入
    :attr:`InsightCorpus.dropped`（不静默丢弃、不改 sidecar）。
    依据：8 条评论的篇不足以形成讨论样本，进入 A/B 只会干扰整体判断。

    ⚠️ 这是**下游素材准入门槛**，不是采集完整性判断：
    不看 `stop_reason`，也不推断该篇为何评论少。
    `min_comments=0` ⇒ 不过滤（测试其他行为时使用）。
    """
    corpus = InsightCorpus(run_id=str(payload.get("run_id") or ""))
    threshold = MIN_NOTE_COMMENTS if min_comments is None else int(min_comments)
    for row in payload.get("notes") or []:
        if not isinstance(row, dict) or row.get("entry") != "keep":
            continue
        if str(row.get("stop_reason") or "") == "noise":
            continue
        comments = _texts(row.get("comments"))
        if not comments:
            continue
        if len(comments) < threshold:
            corpus.dropped.append(
                {
                    "note_id": str(row.get("note_id") or ""),
                    "comments": len(comments),
                    "stop_reason": str(row.get("stop_reason") or ""),
                }
            )
            continue
        corpus.notes.append(
            CorpusNote(
                note_id=str(row.get("note_id") or ""),
                url=str(row.get("url") or ""),
                title=str(row.get("title") or ""),
                source_keyword=str(row.get("source_keyword") or ""),
                comments=comments,
                excluded_count=len(row.get("excluded") or []),
                stop_reason=str(row.get("stop_reason") or ""),
                body=str(row.get("body") or "").strip(),
            )
        )
    return corpus


def load_insight_corpus(
    run_id: str, *, runs_dir: Optional[Path] = None, min_comments: Optional[int] = None
) -> InsightCorpus:
    """从 run 侧车读取语料。文件不存在时抛 :class:`FileNotFoundError`。

    `min_comments` 透传给 :func:`parse_insight_corpus`（准入过滤门槛）。
    """
    from app.services.research.run_store import RUNS_DIR

    base = Path(runs_dir) if runs_dir is not None else RUNS_DIR
    path = base / run_id / "insight_comments.json"
    if not path.is_file():
        raise FileNotFoundError(f"insight sidecar not found: {path}")
    return parse_insight_corpus(
        json.loads(path.read_text(encoding="utf-8")), min_comments=min_comments
    )


def batch_indices(
    note: CorpusNote, batch_size: int
) -> List[Sequence[Tuple[int, str]]]:
    """把一篇的评论切成批次，**每项保留全局位置索引**。

    批大小非正时抛 :class:`ValueError`。
    """
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    rows = note.indexed()
    return [rows[i : i + batch_size] for i in range(0, len(rows), batch_size)]
