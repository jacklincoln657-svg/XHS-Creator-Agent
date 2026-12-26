/* Module B 状态中文映射行为验证（真实执行 JS，不是字符串包含）
 *
 * 背景：内部英文枚举（run.status / step_status / single_note.status /
 *      claims_coverage 等）曾直接裸露给用户 —— 例如 status="blocked"
 *      显示为英文 "blocked"，step_status="partial" 显示为英文 "partial"。
 *
 * 验收要点：
 *  1. 已知状态 → 明确易懂的中文
 *  2. 未知状态 → **中文兜底**，不得回落到原始英文
 *  3. 单篇状态 / 结论类型 / 步骤名同样中文化
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SRC = fs.readFileSync(
  path.join(__dirname, '..', '..', 'static', 'js', 'module_b_status.js'),
  'utf8'
);

let failures = 0;
function check(name, cond, extra) {
  if (cond) console.log('OK   ' + name);
  else { failures++; console.log('FAIL ' + name + (extra ? '  -> ' + extra : '')); }
}

// 最小全局环境：只需要 globalThis 承载导出
const sandbox = { globalThis: {} };
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(SRC, sandbox);
const ST = sandbox.ModuleBStatus;

check('导出 ModuleBStatus', !!ST);

if (ST) {
  // --- 运行级状态 ---
  check('run: running → 分析中', ST.cnRunStatus('running') === '分析中', ST.cnRunStatus('running'));
  check('run: completed → 已完成', ST.cnRunStatus('completed') === '已完成', ST.cnRunStatus('completed'));
  check('run: partial → 部分完成', ST.cnRunStatus('partial') === '部分完成', ST.cnRunStatus('partial'));
  check('run: failed → 失败', ST.cnRunStatus('failed') === '失败', ST.cnRunStatus('failed'));
  check(
    'run: blocked → 被门禁拦截（不得裸露英文 blocked）',
    ST.cnRunStatus('blocked') === '被门禁拦截',
    ST.cnRunStatus('blocked')
  );

  // --- 分步状态 ---
  check('step: completed → 完成', ST.cnStepStatus('completed') === '完成', ST.cnStepStatus('completed'));
  check('step: skipped → 已跳过', ST.cnStepStatus('skipped') === '已跳过', ST.cnStepStatus('skipped'));
  check('step: failed → 失败', ST.cnStepStatus('failed') === '失败', ST.cnStepStatus('failed'));
  check(
    'step: not_attempted → 未执行',
    ST.cnStepStatus('not_attempted') === '未执行',
    ST.cnStepStatus('not_attempted')
  );
  check(
    'step: blocked → 被门禁拦截',
    ST.cnStepStatus('blocked') === '被门禁拦截',
    ST.cnStepStatus('blocked')
  );
  check(
    'step: partial → 部分完成（曾裸露英文）',
    ST.cnStepStatus('partial') === '部分完成',
    ST.cnStepStatus('partial')
  );
  check(
    'step: not_applicable → 不适用（曾裸露英文）',
    ST.cnStepStatus('not_applicable') === '不适用',
    ST.cnStepStatus('not_applicable')
  );
  check(
    'step: passed → 已通过（claims_coverage 用）',
    ST.cnStepStatus('passed') === '已通过',
    ST.cnStepStatus('passed')
  );
  check(
    'step: missing → 缺失（claims_coverage 用）',
    ST.cnStepStatus('missing') === '缺失',
    ST.cnStepStatus('missing')
  );

  // --- 单篇状态 ---
  check('single: success → 已完成', ST.cnSingleStatus('success') === '已完成', ST.cnSingleStatus('success'));
  check('single: skipped → 已跳过', ST.cnSingleStatus('skipped') === '已跳过', ST.cnSingleStatus('skipped'));
  check('single: failed → 失败', ST.cnSingleStatus('failed') === '失败', ST.cnSingleStatus('failed'));

  // --- 结论类型 ---
  check('claim: fact → 事实', ST.cnClaimKind('fact') === '事实', ST.cnClaimKind('fact'));
  check('claim: observation → 观察', ST.cnClaimKind('observation') === '观察', ST.cnClaimKind('observation'));
  check('claim: hypothesis → 假设', ST.cnClaimKind('hypothesis') === '假设', ST.cnClaimKind('hypothesis'));

  // --- 步骤名 ---
  check('stepName: claims_coverage → 结论覆盖核验',
    ST.cnStepName('claims_coverage') === '结论覆盖核验', ST.cnStepName('claims_coverage'));
  check('stepName: single_note_comments → 逐篇评论分析',
    ST.cnStepName('single_note_comments') === '逐篇评论分析', ST.cnStepName('single_note_comments'));

  // --- 未知状态：必须有中文兜底，且**不得等于原始英文** ---
  const unknown = ST.cnRunStatus('some_new_status');
  check('未知 run 状态 → 中文兜底', /未知状态/.test(unknown), unknown);
  check('未知 run 状态不裸露英文', unknown !== 'some_new_status', unknown);

  const unknownStep = ST.cnStepStatus('brand_new');
  check('未知 step 状态 → 中文兜底', /未知状态/.test(unknownStep), unknownStep);

  const unknownSingle = ST.cnSingleStatus('weird');
  check('未知单篇状态 → 中文兜底', /未知状态/.test(unknownSingle), unknownSingle);

  const unknownKind = ST.cnClaimKind('mystery');
  check('未知结论类型 → 中文兜底', /未知状态/.test(unknownKind), unknownKind);

  // --- 空值 ---
  check('空 run 状态 → 有中文兜底', /未记录/.test(ST.cnRunStatus('')), ST.cnRunStatus(''));
  check('undefined run 状态 → 有中文兜底', /未记录/.test(ST.cnRunStatus(undefined)), ST.cnRunStatus(undefined));
}

console.log('');
if (failures) {
  console.log('FAILED: ' + failures + ' 项');
  process.exit(1);
}
console.log('全部通过');