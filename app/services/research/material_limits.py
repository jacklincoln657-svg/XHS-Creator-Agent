"""材料数量上限的**唯一权威来源**（中立模块，不属于任何一条业务链）。

## 为什么单独一个文件

三个地方需要同一个数字，但分属不同业务链：

| 使用方 | 链 | 语义 |
|---|---|---|
| `hybrid_material_selector` | 采集链 | **单轮采集**的入选数上限（`max_n = min(20, target_count)`） |
| `material_selection_service` | 选材链 | **用户在素材栏勾选**的数量上限 |
| `handoff_store` | 写稿交接链 | **交给 Writer 的材料**数量上限 |

⚠️ 放在 `hybrid_material_selector` 里会让选材链 / 交接链 **import 采集链** ⇒
把两条互不相干的链绑在一起（且有循环依赖风险）⇒ 不这么做。
放在 `material_selection_service` 里则会让 `handoff_store` 反向 import 选材链 ⇒ 同样不合适。

⇒ 本模块**只放常量**，无依赖、无状态、无逻辑。

## 两个常量的区别（**不要混用**）

| 常量 | 值 | 管什么 | 为什么是这个值 |
|---|---|---|---|
| `MAX_SELECTION_CAP` | 20 | **单轮采集入选数** | 「产品规则 9」硬上限；与评论采集预算绑定（`budget.py` 的 `max_comment_reads=20`）—— 保证每篇入选素材都能采到评论 |
| `MAX_WRITING_MATERIALS` | 20 | **写稿交接的素材数** | 用户在素材栏勾选的上限；与 Writer 侧 `direct_insights_service.items_to_note_items(max_notes=20)` 一致 —— 超过这个数会被**静默截断**，所以必须提前拦 |

⚠️ **两者数值相同是巧合性一致，不是同一件事**：
`MAX_SELECTION_CAP` 是**采集产出**的上限，`MAX_WRITING_MATERIALS` 是**写稿输入**的上限。
采集产出的篇数**可以**少于写稿输入上限（多轮累积），反之不行。

## 材料送进 Prompt 时的截断上限

| 常量 | 值 | 管什么 |
|---|---|---|
| `MATERIAL_BODY_MAX_CHARS` | 400 | 材料块里**单篇正文**的字符上限 |
| `MATERIAL_COMMENTS_SHOWN_MAX` | 12 | 材料块里**单篇评论原文**的条数上限 |

⚠️ 这两个是**送进 LLM 的输入形态**限制，不是采集限制：
原始正文 / 评论仍在 sidecar 里完整保留，只是材料块只取前面一部分。
创作路径、洞察路径、Module B 的材料块**同口径** ⇒ 集中在这里，避免各写一份字面量后静默漂移。
"""

from __future__ import annotations

#: 单轮采集的入选数硬上限（产品规则 9）。
#: ⚠️ 语义：**采集产出**。见 `hybrid_material_selector._resolve_max_n`。
MAX_SELECTION_CAP = 20

#: 写稿交接的素材数上限（用户在素材栏勾选 / 交给 Writer 的材料数）。
#: ⚠️ 语义：**写稿输入**。见 `material_selection_service` 与 `handoff_store`。
MAX_WRITING_MATERIALS = 20

#: 材料块里**单篇正文**的字符上限（送进 LLM 的输入形态，不是采集限制）。
#: ⚠️ 语义：**Prompt 输入**。见 `research_synthesis.build_materials_block`、
#:    `insight_materials_block.build_insight_materials_block`、
#:    `module_b_analysis_service._materials_block`（三处同口径）。
MATERIAL_BODY_MAX_CHARS = 400

#: 材料块里**单篇评论原文**的条数上限（送进 LLM 的输入形态，不是采集限制）。
#: ⚠️ 语义：**Prompt 输入**。见 `material_comment_text._extract_shown_comment_texts`
#:    （唯一实现，`research_synthesis` 只是导入）与 `module_b_analysis_service._materials_block`。
MATERIAL_COMMENTS_SHOWN_MAX = 12

#: 采集档位 → 单轮入选条数上限（`SearchCrawlRequest.target_count`）。
#:
#: ⚠️ 语义：**这一轮最多能产出几篇**（后端 `max_n = min(MAX_SELECTION_CAP, target_count)`）。
#: ⚠️ 与 `MAX_WRITING_MATERIALS`（写稿输入上限）**不是一回事** ——
#:    前者管「一轮采多少」，后者管「一共交多少」。
#:
#: | 档位 | 候选池 | 正文墙钟 | 入选条数 |
#: |---|---|---|---|
#: | `quick` | 48 | 300s | 12 |
#: | `standard` | 90 | 400s | 20 |
DEPTH_TARGET_COUNTS = {
    "quick": 12,
    "standard": MAX_SELECTION_CAP,
}


def depth_target_count(depth: str) -> int:
    """采集档位 → 单轮入选条数上限；非法档位按 `standard` 处理。"""
    key = str(depth or "").strip().lower()
    return DEPTH_TARGET_COUNTS.get(key, DEPTH_TARGET_COUNTS["standard"])
