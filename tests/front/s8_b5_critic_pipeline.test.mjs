/**
 * S8 批次 5：结果页审稿链路的前端**接线断言**（纯字符串，不跑 DOM、不发网络）
 *
 * 运行：node --test tests/front/s8_b5_critic_pipeline.test.mjs
 *
 * ## 为什么需要这个文件
 *
 * 2026-12-01 走查发现：结果页「审稿过一遍」**恒显示「无变化」**。
 * 三处根因里有两处在前端：
 *
 *   ① `audience_insights` 取值路径错 —— 读 `payload.audience_insights`（外层），
 *      但真实值在 `payload.agent_result.audience_insights` ⇒ **恒为空串**
 *      ⇒ 审稿器看不到素材 ⇒ 判定「无证据可补」⇒ 不改。
 *   ② `strategy_reference` / `strategy_present` **根本没传给后端**
 *      ⇒ 后端 `use_strategy=False` ⇒ 走旧版单段 Prompt ⇒ 判据变弱。
 *   ③ 结果页**重跑覆盖**了写稿阶段已有的审稿结果
 *      （`agent_result.critic_result` 里本来就有改好的 draft_b）。
 *
 * ⚠️ `generate_results.html` 的逻辑写在 inline `<script>` 里（不是独立模块），
 *    **无法**在不做重构的前提下做真 DOM 行为测试。
 *    ⇒ 本文件按项目既有范式（`s8_batch3_local_gap.test.mjs` 等）做**接线断言**：
 *    锁住「这些接线没有被删掉 / 没有退回旧写法」。
 *
 * ⚠️ **本文件不能证明行为正确** —— 行为正确性由
 *    `data/debug/m12_p1_acceptance_20261114/stage3_5_dragonball_run/
 *     S8_B5_CRITIC_PIPELINE_FIX_REPORT_20261202.md` 的 HTTP 重放 + 浏览器实测背书。
 *
 * 覆盖：
 *  1. `audience_insights` **不得**只读外层（必须回退到 `agent_result`）
 *  2. `strategy_reference` / `strategy_present` 必须传给后端
 *  3. 结果页**加载即展示**已有的审稿结果（不再要求用户点一次）
 *  4. 只在「真的改过」时自动展示（未改的结果不展示 = 避免噪音）
 *  5. ⚠️ 不得把**写稿阶段的** draft_b 当成「已采用」（采用权仍在用户）
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(__dirname, '../..');
const HTML = readFileSync(resolve(ROOT, 'static/generate_results.html'), 'utf8');

/** 取出某个函数/片段的源码文本（用于定向断言）。 */
function sliceOf(startMarker, endMarker = '\n  }') {
  const i = HTML.indexOf(startMarker);
  assert.ok(i >= 0, `找不到片段：${startMarker}`);
  const body = HTML.slice(i);
  const j = body.indexOf(endMarker);
  return j >= 0 ? body.slice(0, j) : body;
}

/* ── 1. `audience_insights` 取值路径 ──────────────────────────────── */

test('🔴 `audience_insights` 必须回退到 `agent_result`（外层取不到 ⇒ 恒为空）', () => {
  // ⚠️ 真实值在 `payload.agent_result.audience_insights`；
  //    外层 `payload.audience_insights` 是 undefined。
  assert.ok(
    /agentResult\.audience_insights/.test(HTML),
    '必须读 agent_result.audience_insights（写稿阶段产出的素材线索）'
  );
  assert.ok(
    /payload\.audience_insights\s*\|\|\s*agentResult\.audience_insights/.test(HTML),
    '取值必须写成「外层 || agent_result」形式（外层有值时优先用外层）'
  );
});

test('🔴 `strategy_reference` 必须取自 `strategy_trace.constraint_block`', () => {
  assert.ok(
    /strategyTrace\.constraint_block/.test(HTML),
    '策略参考 = agent_result.strategy_trace.constraint_block'
  );
  assert.ok(
    /strategy_reference:\s*strategyReference/.test(HTML),
    '必须把策略参考传给后端'
  );
  assert.ok(
    /strategy_present:\s*!!strategyReference/.test(HTML),
    'strategy_present 必须由「策略参考非空」推导，不得写死 true'
  );
});

test('🔴 策略字段必须真的进 request body', () => {
  const body = sliceOf("var resp = await fetch('/content/critic-revise'");
  assert.ok(/strategy_reference/.test(body), '请求体必须含 strategy_reference');
  assert.ok(/strategy_present/.test(body), '请求体必须含 strategy_present');
});

/* ── 2. 结果页加载即展示已有审稿结果 ──────────────────────────────── */

test('🔴 结果页必须自动展示写稿阶段已有的审稿结果（不再要求用户点一次）', () => {
  assert.ok(
    /function restoreAgentCriticResult/.test(HTML),
    '必须有 restoreAgentCriticResult（读 agent_result.critic_result）'
  );
  assert.ok(
    /agentResult\.critic_result/.test(HTML),
    '必须读 agent_result.critic_result'
  );
  // ⚠️ 必须断言「**调用**」而不是「函数存在」——
  //    只写定义不调用 ⇒ 用户依然看不到已有结果。
  // ⇒ 用「出现次数」判定：定义处 `function restoreAgentCriticResult() {` 算 1 次，
  //    调用处 `restoreAgentCriticResult();` 再算 1 次 ⇒ 必须 ≥ 2。
  const occurrences = HTML.split('restoreAgentCriticResult()').length - 1;
  assert.ok(
    occurrences >= 2,
    `必须在页面渲染后**调用** restoreAgentCriticResult（当前只出现 ${occurrences} 次 ⇒ 只有定义没有调用）`
  );
});

test('🔴 只有「真的改过」才自动展示（未改的结果只是噪音）', () => {
  const fn = sliceOf('function restoreAgentCriticResult');
  assert.ok(
    /if\s*\(!snap\.changed\)\s*return false/.test(fn),
    'changed !== true 时不得自动展示'
  );
});

test('🔴 自动展示的必须是 `draft_a` / `draft_b` 两栏对照', () => {
  const fn = sliceOf('function restoreAgentCriticResult');
  assert.ok(/renderCriticBox\(idx,\s*snap\)/.test(fn), '必须走 renderCriticBox（复用既有渲染）');
  assert.ok(/criticState\[idx\]\s*=\s*snap/.test(fn), '必须写入 criticState（供「采用改良版」使用）');
});

/* ── 3. 采用权仍在用户（不得自动采用） ────────────────────────────── */

test('⚠️ 不得自动采用修订稿（采用权在用户）', () => {
  // 自动展示 ≠ 自动采用：不得在恢复时改写正文。
  const fn = sliceOf('function restoreAgentCriticResult');
  assert.ok(
    !/applyAdoptedToItem/.test(fn),
    '恢复时不得调用 applyAdoptedToItem（不得自动替换正文）'
  );
  assert.ok(
    !/persistPayload/.test(fn),
    '恢复时不得写回 payload（不得静默持久化采用结果）'
  );
});

test('⚠️ 「采用改良版」仍必须走用户点击 + 后端复核', () => {
  assert.ok(/data-act="adopt"/.test(HTML), '必须有「采用改良版」按钮');
  assert.ok(/act === 'adopt'/.test(HTML), '采用必须由用户点击触发');
  // ⚠️ 采用前仍要检查 `adopted_ready` / 阻断态
  assert.ok(/st\.adopted_ready/.test(HTML), '采用前必须复核 adopted_ready');
});

/* ── 4. 未引入重复审稿机制 ────────────────────────────────────────── */

test('⚠️ 不得引入第二套审稿结果存放处（复用既有 criticState）', () => {
  const fn = sliceOf('function restoreAgentCriticResult');
  assert.ok(
    !/localStorage\.setItem\(\s*['"]xhs_critic/.test(fn),
    '不得新增独立的审稿结果 localStorage 键'
  );
  assert.ok(
    !/criticState2|otherCriticState|agentCriticState/.test(HTML),
    '不得引入平行的审稿状态容器'
  );
});
