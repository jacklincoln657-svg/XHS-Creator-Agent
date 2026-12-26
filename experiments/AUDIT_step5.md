# 步骤 5 只读审计：`comment_analyzer` 的 50 条硬上限

- 审计对象：`app/services/comment_analyzer.py:109`
- 性质：**只读**，未修改任何代码
- 结论先行：**不建议现在删除**。建议把上限改为可配置，并把「截断」变成可见事件。

---

## 一、上限生效的位置

```startLine:107:endLine:109:app/services/comment_analyzer.py
    if any(likes for _, likes in rows):
        rows.sort(key=lambda x: x[1], reverse=True)

    return [t for t, _ in rows[: max(1, min(int(max_comments), 50))]]
```

调用方传入的 `max_comments` 无论多大，实际送进 LLM 的评论**永不超过 50 条**。

⚠️ 附带行为：只有在**存在点赞数**时才按点赞重排。洞察语料是纯字符串，顺序不变。

## 二、全部调用方

| # | 调用方 | 传入的 `max_comments` | 是否受上限影响 |
|---|---|---|---|
| 1 | `module_b_analysis_service.py:223` | `req.max_comments_per_note_for_llm`（5-80，默认 40） | ✅ 设 51-80 时被静默截断 |
| 2 | `creator_reference_service.py:348` | 未传（默认 50） | 恰好等于上限 |
| 3 | `own_account_audience_service.py:384` | `max_comments`（默认 `DEFAULT_MAX_COMMENTS_PER_NOTE = 50`） | ✅ API 允许到 50，上限不外溢 |
| 4 | `scripts/fill_comment_snapshots.py:84` | 50 | 恰好 |
| 5 | `scripts/probe_comment_analyzer.py:66` | 50 | 恰好 |
| 6 | `experiments/run_step4_induction.py`（本次实验，间接） | 批内条数（≤40） | 不触顶 |

## 三、直接或间接依赖「≤50」

| 依赖点 | 位置 | 依赖方式 |
|---|---|---|
| `_MAX_ANALYZED_COMMENTS = 50` | `research_synthesis.py:257` | **硬编码复制了同一个数字**，用于自校验快照里的位置索引上界 |

```startLine:252:endLine:257:app/services/research/research_synthesis.py
#: `comment_analyzer._normalize_comments` 的截断是
#: `rows[: max(1, min(int(max_comments), 50))]` —— 无论调用方传多大，
#: 实际送进 LLM 的评论**永不超过 50 条**。
#:
#: 这个常量用于**自校验快照里的位置索引**：越界索引不得抬高下界。
_MAX_ANALYZED_COMMENTS = 50
```

`estimate_analyzed_comment_count` 用它当上界（`research_synthesis.py:296-298`）。**若只改分析器而不改这里，索引自校验的上界会与真实行为不一致。**

其他默认值：`note_bundle_store` 的 `max_comments: int = 50`、`own_account_audience_service.DEFAULT_MAX_COMMENTS_PER_NOTE = 50`、`routes_own_account_audience.py:76` 的 `Field(50, ge=10, le=50)`。这些是**调用方默认值**，不是分析器的硬上限，但改上限后它们的意义会变。

## 四、是否用于成本控制

- `comment_analyzer` 里**没有**成本相关注释，上限是裸常量。
- `budget.py:76` 的成本说明针对的是**采集条数**（`limit_per_note`），不是分析条数。
- `research_synthesis.py:96-98` 的 12 条注释明确是成本控制，但那是**展示**层。

⇒ **证据不支持**「50 是为了控制分析成本」这一说法；更接近历史残留（存储层的两处同源限制已被删除）。

## 五、若删除，会影响什么

| 影响 | 说明 |
|---|---|
| Module B | `max_comments_per_note_for_llm` 设到 51-80 将**真正生效**，单次请求 token 增加 |
| 自有账号受众 | API 上限仍是 50，行为不变 |
| 创作者参考 | 未传参，默认 50，行为不变 |
| `research_synthesis` | `_MAX_ANALYZED_COMMENTS` 不随之改变 ⇒ **两处口径不一致** |
| 成本 | 无预算机制约束分析条数，删除后没有上限 |

## 六、推荐做法

**不删除，改为显式可配置 + 截断可见：**

1. 把硬上限提为模块常量并在截断时记录（日志或返回值字段），让「送进 LLM 的实际条数」可观测。
2. `research_synthesis._MAX_ANALYZED_COMMENTS` 改为**引用同一常量**，消除重复的数字。
3. 需要更大单次容量的调用方显式配置，而不是靠一处无声的 `min()`。
4. 洞察路径继续走分批：**本步实验已证明 40 条/批可完整覆盖 195 条**，不依赖放宽上限。

## 七、回答步骤 5 的五个问题

| 问题 | 回答 |
|---|---|
| 影响哪些调用方？ | 主要 Module B（可配到 80）；其余默认 50，恰好不溢出 |
| 谁依赖它做成本控制？ | **没有证据**表明任何调用方依赖它控制成本 |
| 删除会改变其他路径行为？ | 会：Module B 的 51-80 配置将生效；且 synthesis 的上界常量会与真实行为脱节 |
| 应改为可配置而非删除？ | **是**，并让截断可观测 |
| 保留限制是否已够用？ | 对洞察路径**已经够用**（分批路径已验证完整覆盖） |
