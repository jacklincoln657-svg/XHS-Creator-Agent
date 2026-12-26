"""创作路径 · 材料问答材料块（#2）。

## 定位

从 `research.material_chat_service.build_materials_block` 原样迁出，
**逻辑与迁移前完全一致**（不修改函数体、签名、输出结构、业务规则与异常处理）。

## 与 #1 创作综合块的区别

| 项 | #1 综合块 | 本模块（问答块） |
|---|---|---|
| 输入 | `OwnWorkRecord` 序列 | `session.material_refs` |
| 输出 | `str` | `(str, note_ids)` |
| 数据来源 | 已加载的作品 | `handoff_store` + `note_bundle_store` |

⇒ 二者只是名字相近，**不是同一实现**，不得合并。

## 依赖

- `sample_cards.format_sample_card` / `resolve_bundle_id`：单卡渲染与 bundle 解析
- `note_bundle_store.load_bundle`：读取笔记正文
- `research.handoff_store`：run items 索引
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from app.services.note_bundle_store import load_bundle
from app.services.research import handoff_store
from app.services.research.sample_cards import (
    format_sample_card,
    resolve_bundle_id,
)


def build_materials_block(
    session: Dict[str, Any],
    *,
    max_notes: int = 12,
) -> Tuple[str, List[str]]:
    """从 session.material_refs 解析笔记摘要。返回 (block, note_ids)。"""
    refs = session.get("material_refs") or {}
    note_ids = [str(x).strip() for x in (refs.get("note_ids") or []) if str(x).strip()]
    run_ids = [str(x).strip() for x in (refs.get("run_ids") or []) if str(x).strip()]
    rid = str(refs.get("run_id") or "").strip()
    if rid and rid not in run_ids:
        run_ids.append(rid)

    # note_id -> row
    by_id: Dict[str, Dict[str, Any]] = {}
    for run_id in run_ids:
        items, err = handoff_store._load_run_items_indexed(run_id)
        if err:
            continue
        for row in items:
            nid = str(row.get("_note_id") or "").strip()
            if nid:
                by_id[nid] = row

    # 若只有 note_ids 顺序，按该序；否则按 run 出现序
    ordered_ids = note_ids[:] if note_ids else list(by_id.keys())
    lines: List[str] = []
    used: List[str] = []
    for i, nid in enumerate(ordered_ids[:max_notes], start=1):
        row = by_id.get(nid) or {}
        bundle_id = resolve_bundle_id(row, nid)
        bundle = load_bundle(bundle_id) if bundle_id else None
        used.append(bundle.note_id if bundle else nid)
        lines.append(
            format_sample_card(index=i, note_id=nid, item=row, bundle=bundle)
        )
    if not lines:
        return "（当前会话尚无可解析的笔记正文）", []
    return "\n".join(lines), used
