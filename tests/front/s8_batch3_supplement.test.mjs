/**
 * S8 批次 3：前端补采闭环（纯函数 / 无 DOM / 无网络）
 *
 * 运行：node --test tests/front/s8_batch3_supplement.test.mjs
 *
 * 覆盖：
 *  1. `showSupplement` 的渲染条件（放宽 + 有效性判定）
 *  2. 前端**不判定** material_mode
 *  3. 补采关键词**只**来自持久化的 `intent_pack.targeted_keywords`（P2 / P4）
 *  4. 页面确实接线了补采确认入口（`confirm-supplement`）
 *  5. **不得**再把 Agent 建议填进输入框（P4：用户改输入框会改掉执行内容）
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

/** 造一个「有材料 + 有 brief + 有授权 + 有定向关键词」的会话。 */
function sessionWith(overrides = {}) {
  return {
    research_session_id: 's1',
    stage: 'sample_ready',
    research_brief: { status: 'ready', material_mode: 'reuse_then_supplement' },
    material_refs: { note_ids: ['n1'] },
    research_authorization: { granted: true, task_id: 't1', authorized_run_id: '' },
    intent_pack: { targeted_keywords: ['狐狸 妹妹', '狐狸 女教师'] },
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

/* ── 1. showSupplement 渲染条件（放宽后）───────────────────────────── */

test('有材料 + 有 brief + 有定向关键词 ⇒ 出现「再补充一些笔记」', () => {
  const f = flags(sessionWith());
  assert.equal(f.showSupplement, true);
});

test('⚠️ 没有定向关键词 ⇒ 不出现补采入口（不猜词）', () => {
  const f = flags(sessionWith({ intent_pack: { targeted_keywords: [] } }));
  assert.equal(f.showSupplement, false);
});

test('⚠️ 建议已 stale（结果更新过）⇒ 不再展示补采入口', () => {
  const s = sessionWith();
  s.research_supplement = { status: 'stale', keywords: ['狐狸 妹妹'] };
  assert.equal(flags(s).showSupplement, false);
});

test('⚠️ 建议已 done（本轮已补采过）⇒ 不再展示补采入口', () => {
  const s = sessionWith();
  s.research_supplement = { status: 'done', run_id: 'r1', keywords: ['狐狸 妹妹'] };
  assert.equal(flags(s).showSupplement, false);
});

test('建议 pending（待确认）⇒ 补采入口仍可见', () => {
  const s = sessionWith();
  s.research_supplement = { status: 'pending', keywords: ['狐狸 妹妹'] };
  assert.equal(flags(s).showSupplement, true);
});

test('没有材料 ⇒ 不出现补采入口', () => {
  const s = sessionWith({ material_refs: { note_ids: [] } });
  assert.equal(flags(s, { materialsLength: 0 }).showSupplement, false);
});

test('采集中 ⇒ 不出现补采入口', () => {
  const f = flags(sessionWith(), { collecting: true });
  assert.equal(f.showSupplement, false);
});

/* ── 2. 前端不判定 material_mode ──────────────────────────────────── */

test('⚠️ 前端不得出现 material_mode 判断（后端是唯一判定者）', () => {
  // `material_mode` 只允许出现在数据读取，不得出现在条件判断里。
  const branchPatterns = [
    /if\s*\([^)]*material_mode\s*===/,
    /if\s*\([^)]*material_mode\s*==/,
    /material_mode\s*===\s*['"]/,
    /material_mode\s*==\s*['"]/,
  ];
  for (const re of branchPatterns) {
    assert.equal(re.test(HTML), false, `前端不得按 material_mode 分流: ${re}`);
    assert.equal(re.test(CORE), false, `前端不得按 material_mode 分流: ${re}`);
  }
});

/* ── 3. 补采关键词只来自持久化值（P2 / P4）───────────────────────── */

test('⚠️ 补采关键词只读持久化的 intent_pack.targeted_keywords', () => {
  // `supplementCrawl` 必须读 `pack.targeted_keywords`，不得读输入框。
  const fn = HTML.slice(HTML.indexOf('async function supplementCrawl'));
  const body = fn.slice(0, fn.indexOf('\n  }'));
  assert.ok(
    /pack\.targeted_keywords/.test(body),
    '补采必须从持久化的 targeted_keywords 取词'
  );
  assert.ok(
    !/userInput/.test(body),
    '补采不得从输入框取词（P4：用户改输入框会改掉执行内容）'
  );
});

test('⚠️ 不得再把 Agent 建议填进输入框（P4）', () => {
  const handler = HTML.slice(HTML.indexOf("act === 'supplement-suggested'"));
  const seg = handler.slice(0, 300);
  assert.ok(
    !/userInput'\)\.value\s*=/.test(seg),
    'supplement-suggested 不得把建议写进输入框'
  );
});

/* ── 4. 补采确认入口接线 ──────────────────────────────────────────── */

test('页面接线了补采确认入口（confirm-supplement）', () => {
  assert.ok(
    HTML.includes('data-chat-action="confirm-supplement"'),
    '必须挂 confirm-supplement 按钮（补采发生的唯一入口）'
  );
  assert.ok(
    HTML.includes("act === 'confirm-supplement'"),
    '必须处理 confirm-supplement 点击'
  );
  assert.ok(
    HTML.includes('async function confirmSupplement'),
    '必须有 confirmSupplement 实现'
  );
});

test('⚠️ 确认补采必须带 supplement_confirmed 与结果版本（P1）', () => {
  const fn = HTML.slice(HTML.indexOf('async function confirmSupplement'));
  const body = fn.slice(0, fn.indexOf('\n  }'));
  assert.ok(/supplement_confirmed:\s*true/.test(body), '必须带 supplement_confirmed=true');
  assert.ok(
    /supplement_result_version/.test(body),
    '必须带 supplement_result_version（P1 版本匹配校验）'
  );
});

test('⚠️ 补采请求不得自带关键词（P2 / P4：后端是唯一权威）', () => {
  const fn = HTML.slice(HTML.indexOf('async function confirmSupplement'));
  const body = fn.slice(0, fn.indexOf('\n  }'));
  assert.ok(
    !/keywords\s*:/.test(body),
    '前端不得传补采关键词（后端只执行持久化的那份）'
  );
});

/* ── 5. 待确认建议只展示不执行 ────────────────────────────────────── */

test('⚠️ 补采建议渲染只展示，不自动执行', () => {
  const fn = HTML.slice(HTML.indexOf('async function renderSupplementProposal'));
  const body = fn.slice(0, fn.indexOf('\n  }'));
  assert.ok(
    !/runResearchTopics/.test(body),
    '渲染建议时不得调用研究端点（补采必须用户确认后才发生）'
  );
  assert.ok(
    /data-chat-action="confirm-supplement"/.test(body),
    '必须挂确认按钮'
  );
});
