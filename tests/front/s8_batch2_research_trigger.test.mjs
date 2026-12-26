/**
 * S8 批次 2：前端研究触发逻辑（纯函数 / 无 DOM / 无网络）
 *
 * 运行：node --test tests/front/s8_batch2_research_trigger.test.mjs
 *
 * 覆盖：
 *  1. `showResearch` 的出现条件（已授权 + 有材料 + 有 brief + 尚无 Findings）
 *  2. 前端**不判定** material_mode（不得出现 material_mode 判断）
 *  3. 页面确实接线了 `POST .../research-topics`（M7）
 *  4. 授权端点被正确调用
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { computeTopicActions } from '../../static/js/topic_research_core.js';

const __dirname = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(__dirname, '../..');
const HTML = readFileSync(resolve(ROOT, 'static/topic_research.html'), 'utf8');
const CORE = readFileSync(resolve(ROOT, 'static/js/topic_research_core.js'), 'utf8');

/** 造一个「有材料 + 有 brief + 有授权」的会话。 */
function sessionWith(overrides = {}) {
  return {
    research_session_id: 's1',
    stage: 'sample_ready',
    research_brief: { status: 'ready', material_mode: 'reuse' },
    material_refs: { note_ids: ['n1'] },
    research_authorization: { granted: true, task_id: 't1', authorized_run_id: '' },
    intent_pack: {},
    ...overrides,
  };
}

function flags(session, extra = {}) {
  return computeTopicActions({
    session,
    stage: session.stage,
    materialsLength: 1,
    busy: false,
    collecting: false,
    ...extra,
  });
}

/* ── 1. showResearch 出现条件 ─────────────────────────────────────── */

test('已授权 + 有材料 + 尚无 Findings + **已确认方向** ⇒ 出现「开始研究」', () => {
  const f = flags(sessionWith({ intent_pack: { confirmed_title: '角色动机分析' } }));
  assert.equal(f.showResearch, true);
});

test('⚠️ 无方向 ⇒ 不出现「开始研究」（M2-g：开始研究 = 第二轮）', () => {
  // ⚠️ **S8 批次 4.5 · M2-g**：第一轮不再产生正式 Findings
  //    ⇒ `!hasFindings` 在第一轮恒为真
  //    ⇒ 若无方向也显示按钮，用户点了会被后端守卫（`first_round_no_synthesis`）拒绝。
  // ⇒ 「开始研究」必须有已确认方向。
  const f = flags(sessionWith());
  assert.equal(f.showResearch, false);
});

test('⚠️ 只有 confirmed_angle 也算「已确认方向」', () => {
  const f = flags(sessionWith({ intent_pack: { confirmed_angle: '体验向' } }));
  assert.equal(f.showResearch, true);
});

test('未授权 ⇒ 不出现「开始研究」', () => {
  const f = flags(sessionWith({ research_authorization: { granted: false } }));
  assert.equal(f.showResearch, false);
});

test('没有授权字段（老会话）⇒ 不出现「开始研究」', () => {
  const s = sessionWith();
  delete s.research_authorization;
  assert.equal(flags(s).showResearch, false);
});

test('已有 Findings ⇒ 不重复催「开始研究」', () => {
  const f = flags(sessionWith(), { findings: [{ finding_id: 'rf_01' }] });
  assert.equal(f.showResearch, false);
});

test('采集中 ⇒ 不出现「开始研究」', () => {
  const f = flags(sessionWith(), { collecting: true });
  assert.equal(f.showResearch, false);
});

test('没有材料 ⇒ 不出现「开始研究」', () => {
  const s = sessionWith({ material_refs: { note_ids: [] } });
  const f = flags(s, { materialsLength: 0 });
  assert.equal(f.showResearch, false);
});

test('没有 brief ⇒ 不出现「开始研究」', () => {
  const s = sessionWith({ research_brief: null });
  assert.equal(flags(s).showResearch, false);
});

/* ── 2. 前端不得判定 material_mode ────────────────────────────────── */

test('⚠️ 前端不得出现 material_mode 分流判断', () => {
  // 前端**不**按材料模式分流 —— 后端是唯一判定者。
  assert.ok(
    !/material_mode\s*===/.test(HTML),
    'topic_research.html 不得出现 material_mode === 判断'
  );
  assert.ok(
    !/material_mode\s*===/.test(CORE),
    'topic_research_core.js 不得出现 material_mode === 判断'
  );
});

test('⚠️ 前端不得自行决定要不要采集', () => {
  // 采集的判断依据是「后端返回的 status」，不是前端自算。
  assert.ok(HTML.includes("out.status"), '应按后端 status 分支');
  assert.ok(!/if\s*\(\s*materials\.length\s*>\s*0\s*\)\s*\{[^}]*createRun/.test(HTML));
});

/* ── 3. M7：页面确实接线了 POST /research-topics ──────────────────── */

test('⚠️ M7：页面必须真的调用 runResearchTopics（此前零调用者）', () => {
  assert.ok(
    HTML.includes('runResearchTopics'),
    'topic_research.html 必须调用 runResearchTopics —— 否则真实路径永远产生不了 Findings'
  );
  assert.ok(HTML.includes('triggerResearch'));
});

test('API 封装指向 POST .../research-topics', () => {
  assert.ok(CORE.includes('runResearchTopics'));
  const idx = CORE.indexOf('runResearchTopics(sessionId, body)');
  const chunk = CORE.slice(idx, idx + 320);
  assert.ok(chunk.includes("method: 'POST'"), '必须是 POST');
  assert.ok(chunk.includes('/research-topics'));
});

test('授权端点已接线', () => {
  assert.ok(CORE.includes('grantResearchAuthorization'));
  assert.ok(CORE.includes('/research-authorization'));
  assert.ok(HTML.includes('grantResearchAuthorization'));
});

/* ── 4. 授权产生于用户动作，而非 brief ready ──────────────────────── */

test('⚠️ 授权发生在用户点「开始找参考笔记」时', () => {
  // startRun 里必须先授权再采集。
  const idx = HTML.indexOf('async function startRun()');
  const chunk = HTML.slice(idx, idx + 3000);
  assert.ok(chunk.includes('grantResearchAuthorization'), 'startRun 必须授予授权');
  assert.ok(
    chunk.indexOf('grantResearchAuthorization') < chunk.indexOf('beginPoll('),
    '授权必须发生在采集开始之前'
  );
});

test('⚠️ 不得用 brief.status === ready 判授权', () => {
  assert.ok(
    !/research_brief\.status\s*===\s*['"]ready['"]/.test(HTML),
    '不得用 brief ready 当授权依据'
  );
});

/* ── 5. 触发点：材料同步之后 ─────────────────────────────────────── */

test('⚠️ 研究触发在材料同步之后（不得用不完整材料）', () => {
  const idx = HTML.indexOf('async function finishRun(');
  const chunk = HTML.slice(idx, idx + 6000);
  const syncIdx = chunk.indexOf('syncRunMaterials');
  const researchIdx = chunk.indexOf('runResearchAfterSync');
  assert.ok(syncIdx >= 0, 'finishRun 必须先同步材料');
  assert.ok(researchIdx >= 0, 'finishRun 必须触发研究');
  assert.ok(
    researchIdx > syncIdx,
    '研究触发必须在材料同步之后'
  );
});

test('研究触发时携带本次授权对应的 run', () => {
  const idx = HTML.indexOf('async function runResearchAfterSync(');
  const chunk = HTML.slice(idx, idx + 1200);
  assert.ok(chunk.includes('authorizedRunId'), '必须回传授权对应的 run');
});

/* ── 6. 任务身份 ──────────────────────────────────────────────────── */

test('⚠️ 任务身份与输入指纹不是一回事', () => {
  // 前端持有的是 task_id，**不**参与指纹算法。
  assert.ok(HTML.includes('researchTaskId'));
  assert.ok(!/input_fingerprint|inputFingerprint/.test(HTML), '前端不参与指纹算法');
});

/* ── 7. 重新授权不得继承旧 run（S8 批次 2 修正）───────────────────── */

test('⚠️ 重新授权不得回传旧 authorized_run_id', () => {
  // startResearchNow 里，新任务不得带上旧任务的 run。
  const idx = HTML.indexOf('async function startResearchNow(');
  assert.ok(idx >= 0, '必须有 startResearchNow');
  const chunk = HTML.slice(idx, idx + 2500);

  // 该函数内出现的 authorized_run_id 必须被置空
  assert.ok(
    /authorized_run_id:\s*['"]['"]/.test(chunk),
    '重新授权时 authorized_run_id 必须显式置空'
  );
  assert.ok(
    !/authorized_run_id:\s*auth\.authorized_run_id/.test(chunk),
    '不得回传旧授权的 authorized_run_id'
  );
});

test('⚠️ 重新授权触发的研究请求也不带旧 run', () => {
  const idx = HTML.indexOf('async function startResearchNow(');
  const chunk = HTML.slice(idx, idx + 2500);
  assert.ok(
    /authorizedRunId:\s*['"]['"]/.test(chunk),
    'triggerResearch 的 authorizedRunId 必须为空'
  );
});

test('重新授权 ⇒ 生成新的任务身份', () => {
  const idx = HTML.indexOf('function newResearchTaskId(');
  const chunk = HTML.slice(idx, idx + 600);
  assert.ok(chunk.includes('Date.now'), '任务身份须随时间变化');
});
