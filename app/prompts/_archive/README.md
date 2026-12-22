# app/prompts/_archive

**这里存放已被阶段四合并掉的实验期正文 Prompt，仅供历史实验复现使用。**

- `content_generation_prompt_direct_exp.txt`
  - 阶段二～三的 Direct 实验 Prompt（全文基线 + Direct 表达规范 + 策略优先条款）。
  - 阶段三 LIVE A/B `PASSED` 后，其**全部泛化规则已并入**唯一基线
    `app/prompts/content_generation_prompt.txt`（尾部「——泛化写作规范——」）。
  - 逐字冻结副本与 sha256 记录见
    `data/debug/creation_core_merge_stage4/frozen/content_generation_prompt_direct_exp.txt`
    与 `data/debug/creation_core_merge_stage4/baseline_snapshot/manifest.json`。
  - 由 `scripts/archived_exp_prompt.py::ensure_exp_prompt()` 按需还原/校验。

**生产链路不读本目录。** `app/prompts/` 根目录常态只有一份完整正文 Prompt。
新代码禁止从这里取正文 Prompt。
