# samples/ — 脱敏样例

> 这是**真实运行产物**的脱敏切片，让你在不接触运行现场（`data/`，含真实登录态）的前提下，
> 看到这套系统**实际产出了什么**。

⚠️ **完整的运行现场在 `data/`（已被 `.gitignore` 排除）** ——
包含 1,984 篇采集笔记、104 次真实采集 run、全部会话与交接记录。
本目录是**精选 + 脱敏**的子集。

---

## 内容

| 子目录 | 数量 | 内容 |
|---|---|---|
| `notes/` | **12 篇** | 真实采集的笔记 bundle（含正文、原始评论、**评论语义分析快照**） |
| `research_sessions/` | **2 份** | 完整研究会话（含 `research_topics` → Findings + 证据引用） |
| `creation_handoffs/` | **1 份** | 研究结论 → 写稿的交接记录（handoff） |

**每篇笔记的 bundle 结构**：

```json
{
  "note_id": "...",              // 小红书公开笔记 ID
  "title": "...",                // 公开标题
  "url": "https://.../search_result/...",   // ⚠️ 已剥离 xsec_token
  "author": "...",               // 公开昵称
  "keyword_used": "...",         // 采集时用的关键词
  "meta_metrics": { "likes": 10, "collects": 3, "comments": 5 },
  "raw_content": "...",          // 笔记正文（公开内容）
  "comments_raw": [ ... ],       // 原始评论（公开内容）
  "comment_snapshot": {          // ★ 本项目的分析产物
    "discussion_topic": "...",
    "consensus": "...",
    "controversy": "...",
    "audience_dislikes": "...",
    "core_viewpoints": [ ... ],
    "golden_quotes": [ ... ],    // ★ 逐字校验过的原话
    "golden_quote_sources": [ 3, 6 ],
    "golden_quote_rejects": {},  // 被丢弃的非法引文
    "consensus_claims": [ ... ], // 带评论编号的群体判断
    "consensus_violations": []
  },
  "body_analysis": { ... }       // 正文结构化 claim + 证据
}
```

---

## ⚠️ 脱敏做了什么

| 处理 | 说明 |
|---|---|
| 🔴 **剥离 `xsec_token` / `xsec_source` / `xsecappid`** | 这是**可访问他人主页的临时凭证** ⇒ 绝不能进版本库 |
| 🔴 **不包含任何 cookie / token / API key** | 登录态在 `data/raw/xhs_browser_profile/`（已排除） |
| 🟢 **保留笔记正文与评论原文** | 它们本就是**公开可见内容**，且正是分析产物的输入 ⇒ 保留才能体现"可追溯" |

⚠️ 若要自行重新生成：

```bash
python tools/make_samples.py
```

脚本是**幂等**的，选取规则为「有标题 + 有评论分析快照 + 评论数量足」。

---

## 为什么这些样例值得看

看 `notes/*.json` 里的 `comment_snapshot`：

| 字段 | 体现了什么 |
|---|---|
| `golden_quotes` + `golden_quote_sources` | **逐字回原文校验**通过的原话，附来源评论下标 |
| `golden_quote_rejects` | **被丢弃**的引文（截短 / 凭空生成 / 定位歧义） |
| `consensus_claims` | 群体判断所依据的**评论编号**（程序据此算真实比例） |
| `consensus_violations` | **违规量词**（无编号支撑却声称"多数"）被降级的记录 |
| `controversy` / `audience_dislikes` | 争议点与雷点（**不是**从作者视角，而是从读者视角） |

⇒ **这是"让群体判断变得可核对"这件事的实物证据**，不是宣传语。

`research_sessions/` 与 `creation_handoffs/` 则展示**证据如何一路带到写稿环节**。
