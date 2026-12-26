# scripts/ — 脚本说明

> 本目录是**可复现的验证与实验脚本**，不是生产代码。
> 生产代码全在 `app/`（FastAPI 服务），这里只放"跑一次留下证据"的脚本。

⚠️ **所有脚本默认从项目根目录运行**（多数脚本用 `parents[2]` 定位根）。

---

## 目录结构

| 子目录 | 内容 | 数量 |
|---|---|---|
| `scripts/` 根 | **有明确用途、可复现**的验证脚本 | 26 |
| `scripts/stages/` | Stage 3 / Stage 5 的**阶段流水线脚本**（编号式） | 16 |
| `scripts/oneoff/` | **一次性**脚本（早期 A/B 实验提取、模拟管线等） | 11 |
| `scripts/legacy/` | 历史遗留工具（飞书推送等），**不推荐使用** | 4 |

---

## 根目录脚本（可复现的验证）

| 脚本 | 用途 |
|---|---|
| `benchmark_recall.py` | 检索召回评测（`--keyword` `--limit`） |
| `probe_comment_analyzer.py` | 评论分析器探针（验证三重校验行为） |
| `probe_intent_analyzer.py` | 意图分析器探针（`material_mode` 判定） |
| `fill_comment_snapshots.py` | 批量补跑评论分析快照 |
| `derive_simulated_dataset.py` | 派生模拟创作者 Dataset（`sim_*`） |
| `run_direct_writer_prompt_ab.py` / `_r2.py` | Writer prompt 的 **LIVE A/B 实验** |
| `run_direct_expression_strategy_ab_s3.py` | 表达策略 A/B（Stage 3） |
| `run_domain_expression_norms_ab_game_recommendation.py` | 领域表达规范调研 |
| `run_domain_objectivity_ab_ln2.py` | 客观性 A/B |
| `run_direct_critic_stage_c1_cases.py` / `_c1b_live.py` | Critic 阶段验证 |
| `run_direct_writer_stage_b_cases.py` / `_b1_cases.py` | Writer Stage B 验证 |
| `run_direct_writer_expression_compare.py` | 表达策略对照 |
| `run_cross_domain_audience.py` | 跨领域实测（⚠️ **需环境变量 `XHS_XSEC_TOKEN`**） |
| `run_stage4_shared_path_live.py` | Stage 4 共享路径 LIVE 验证 |
| `run_stage_a1_direct_write.py` / `run_stage_b_strategy_cases.py` | Stage A/B 策略验证 |
| `run_sanin_note_bundles.py` | 萨宁案例笔记 bundle 生成 |
| `prepare_direct_ab_r2_neutrals.py` | A/B r2 中性样本准备 |
| `record_editor_snapshot.py` | 记录编辑器快照 |
| `verify_body_analysis_e2e.py` / `verify_direct_writer_e2e.py` / `verify_stage_a1_assertions.py` | 端到端验证 |
| `archived_exp_prompt.py` | 历史实验 prompt（存档） |

---

## `scripts/stages/` — 阶段流水线

Stage 3 / Stage 5 的**分步**脚本（每个 step 一个文件，编号即顺序）：

- `stage3_guard_verify.py` / `stage3_live_verify.py` — Stage 3 验证
- `stage5_common.py` — 公共工具
- `stage5_step3_newcases.py` → `stage5_step12_prepare.py` — Stage 5 主流程
- `stage5_step10a~f_*` — 盲测流程（prep → notes → reveal → objective → final → manifest）
- `stage5_diag1_register.py` — 诊断注册

⚠️ 这些脚本的编号**只对当时的项目阶段有意义**，新读者不必深究。

---

## `scripts/oneoff/` — 一次性脚本

早期实验的临时提取/准备脚本。**保留是为了可追溯**（当时怎么造的数据），
但它们**不构成可复现流程**，新工作请勿依赖。

---

## `scripts/legacy/` — 历史遗留

飞书多维表推送等旧工具（`CrawlData_to_FeishiList.py` 等）。
⚠️ **不推荐使用**，保留仅为历史可追溯。

---

## ⚠️ 环境变量要求

| 脚本 | 必需环境变量 |
|---|---|
| `run_cross_domain_audience.py` | `XHS_XSEC_TOKEN`（访问目标主页的临时凭证） |

⚠️ **凭证类变量一律从环境变量读取，不得硬编码** —— 硬编码会被提交到版本库。
上线前可用 `python tools/prepublish_check.py` 校验。
