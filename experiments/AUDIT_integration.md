# 正式链路接入审计（只读）

- 目标：确定 A/B/C 洞察能力接入正式分析路径的替换边界
- 性质：**只读**，未修改任何代码
- 结论：**不建议直接替换现有洞察综合；建议在旁路新增能力，复用现有证据与存储**

---

## 一、现有调用方（谁在用评论分析）

| 模块 | 用途 |
|---|---|
| `module_b_analysis_service.py` | 单篇评论分析 → `SingleNoteCommentAnalysis` |
| `creator_reference_service.py` | 同 |
| `own_account_audience_service.py` | 同 |
| `writing_ammo.py` | 从快照提取写作素材 |
| `local_site_crawler_service.py` | 采集后自动分析 |
| `research/sample_cards.py` | 材料卡补快照 |
| `scripts/fill_comment_snapshots.py` | 批量回填 |

⇒ 评论分析是**被广泛复用的公共能力**，不是某个功能私有。

## 二、现有数据流

```
采集 → NoteBundle.comment_snapshot (CommentAnalysisSnapshot)
         │
         ├─ snapshot_to_single() → SingleNoteCommentAnalysis
         │
         └─ insight_research_service.build_exploration_report()
              → insight_synthesis.synthesize_exploration()
              → ExplorationReport { findings: [ExplorationFinding] }
```

`ExplorationFinding` 字段：`title / finding / why / evidence / supporting_evidence /
counter_evidence / kind / confidence_phrase / limitations / exploration_next_actions /
evidence_strength / scope_hint`

## 三、关键冲突：现有架构与我们实验的假设不同

| 维度 | 现有链路 | 步骤 1-6 实验 |
|---|---|---|
| 输入粒度 | **单篇笔记** | **跨篇全语料** |
| 评论上限 | **50 条**（硬上限） | 1000 条 |
| 快照持久化 | `NoteBundle.comment_snapshot` | 内存/JSON |
| 归纳 | 单次综合 | **分层归纳**（6 层） |
| 输出 | `ExplorationReport` | `InducedRecord` 列表 |

### 50 条上限的确切位置

```startLine:none:none:app/services/research/research_synthesis.py
rows[: max(1, min(int(max_comments), 50))]
```

`_MAX_ANALYZED_COMMENTS = 50` 是**自校验常量**，注释明确写明「无论调用方传多大，
实际送进 LLM 的评论永不超过 50 条」。

⇒ **这是接入的最大障碍**：现有链路的评论分析天然只覆盖 50 条。

## 四、哪些能复用

| 能力 | 可否复用 | 说明 |
|---|---|---|
| `InsightCorpus` 加载 | ✅ | 直接读已存评论 |
| 证据校验 `validate_claims` | ✅ | 已在 `insight_discovery` 复用 |
| `NoteBundle` 存储 | ✅ | 可作为原始评论来源 |
| `ResearchEvidenceRef` | ✅ | 证据引用结构已存在 |
| `ExplorationReport` 展示层 | ⚠️ | 结构接近 B 层，缺 A/C |
| `synthesize_exploration` | ❌ | 单篇 + 50 条，与跨篇分层不同 |

## 五、哪些必须新增

| 能力 | 层 | 说明 |
|---|---|---|
| A 层综合 | A | 整体情况，现有无对应 |
| C 层机会发现 | C | 现有 `next_actions` 不是同一个东西 |
| 分层归纳 | B | 实验已有，需从 `experiments/` 迁入 |
| 主题簇 | C | 全新 |
| 并发执行 | 全 | 实验已有 |

## 六、接入策略建议

### 不建议：直接替换

理由：
1. 会破坏 7 个调用方；
2. 50 条上限是全局约束，替换影响所有路径；
3. 实验代码是 `experiments/` 下的一次性脚本，数据存 JSON 文件，不是服务形态。

### 建议：旁路新增 + 复用底层

```
现有路径（不动）
  comment_snapshot → SingleNoteCommentAnalysis → ExplorationReport

新增路径（洞察 Agent）
  InsightCorpus → 分层归纳 (并发) → A/B/C
                        ↑
                 复用证据校验、NoteBundle、ResearchEvidenceRef
```

- A/B 直接消费原始评论（**不经过 50 条上限**）。
- 输出 A/B/C 后，再由展示层决定如何呈现。
- 现有路径不变，风险可控。

## 七、接入前必须确认的问题

| # | 问题 | 状态 |
|---|---|---|
| 1 | 50 条上限是否允许新路径绕过 | ❓ 需决策 |
| 2 | A/B/C 输出存哪里（新表 / JSON / 复用 ExplorationReport） | ❓ 需决策 |
| 3 | 前端是否已有消费方 | ❓ 需确认 |
| 4 | 分层归纳的模型成本预算 | ❓ 需确认 |

## 八、未验证

- 未运行任何测试。
- 未检查前端代码。
- 未检查数据库迁移结构。

---

## 九、评论条数上限：已记录遗留（M1c）

| 环节 | 数值 | 位置 |
|---|---|---|
| 写稿路径采集（每篇） | **100** | `hybrid_comment_fetcher.limit_per_note = 100` |
| 写稿路径请求参数 | 默认 40，允许 5-80 | `ModuleBAnalyzeRequest.max_comments_per_note_for_llm` |
| **实际送进 LLM** | **50（硬封顶）** | `comment_analyzer._normalize_comments`: `min(max_comments, 50)` |

- 已有记录：`docs/COMMUNITY_INSIGHT_STRATEGY.md` 的 **M1c**（待重测），2026-12-12 已复核补充。
- `docs/HANDOFF_2026-12-11.md` 已写明「50 条硬封顶」与「请求上限 5-80 冲突，属历史遗留」。
- 存储层的同类硬编码已在 v4.2 删除（`note_bundle_store`），**分析器这一处未删**。

### 归属：代码位置是共享的，受影响方是写稿路径

`min(max_comments, 50)` 位于 `comment_analyzer._normalize_comments`，是**多个路径共用的分析器**，
不是写稿路径独有：

| 调用方 | 是否会触顶 |
|---|---|
| `module_b_analysis_service`（写稿路径） | **会**：采集 100，请求可传至 80，实际只分析 50 |
| `sample_cards` / `writing_ammo`（写稿素材） | **会**：读同一批 `comments_raw` |
| `own_account_audience_service` | 请求侧 `max_comments_per_note` 上限即 50，天然一致 |
| `creator_reference_service` | 未传 `max_comments`，用默认 50 |

⇒ 准确说法是「**共享分析器的历史遗留，主要受害方是写稿路径**」，
而不是「写稿路径私有的规则」。

### 为什么建议修分析侧而不是把采集降到 50

存储层的 50 曾被删除，理由是「上游明确要求的 100 被静默砍成 50，实测单次采集丢 752 条」。
把采集降回 50 等于**推翻那次修复**，并且影响所有读 `comments_raw` 的下游。

### 修复风险（未实施）

| 风险 | 说明 |
|---|---|
| 成本 | 50→100，prompt token 翻倍；`sample_cards` 并发 4 × 20 篇 |
| 一致性 | `research_synthesis._MAX_ANALYZED_COMMENTS = 50` 需同步 |
| 测试覆盖 | 现有用例只测 `max_comments=2`，等于未覆盖该上限 |

### 已实施（本次）

- `module_b_analysis_service` 的截断提示从错误的「80」改为引用真实采集上限 `_COMMENT_COLLECT_PER_NOTE = 100`。
- 回归：`tests/test_module_b_*` 共 75 项通过。

### 未实施

- 分析侧 50 封顶本身（需用户决策）。
