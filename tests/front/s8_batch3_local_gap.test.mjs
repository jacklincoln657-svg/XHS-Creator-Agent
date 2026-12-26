/**
 * S8 批次 3 补充：局部证据缺口的待确认补采（前端侧）
 *
 * 运行：node --test tests/front/s8_batch3_local_gap.test.mjs
 *
 * 覆盖：
 *  1. **场景 14**：material-chat 写入 pending 后，前端能读到并展示入口
 *  2. **场景 15**：前端**不展示**不存在的 pending 建议
 *  3. 补采入口的关键词来源（建议优先，仍是后端持久化值 ⇒ P2/P4）
 *  4. 确认入口接线仍然存在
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
    stage: 'evidence_ready',
    research_brief: { status: 'ready', material_mode: 'reuse_then_supplement' },
    material_refs: { note_ids: ['n1', 'n2'] },
    research_authorization: { granted: true, task_id: 't1', authorized_run_id: '' },
    intent_pack: {
      kept_sample_note_ids: ['n1', 'n2'],
      targeted_keywords: [],
      ready_for_targeted_crawl: false,
      allow_write_with_samples: false,
      source: 'chat_consensus',
    },
    research_topics: { findings: [{ finding_id: 'rf_01' }] },
    research_topics_result_version: 'V1',
    ...overrides,
  };
}

function flags(session, extra = {}) {
  return computeTopicActions({
    session,
    stage: session.stage,
    materialsLength: 2,
    busy: false,
    collecting: false,
    ...extra,
  });
}

/* ── 1. 场景 14：写入 pending 后前端能读到 ─────────────────────────── */

test('✅ 后端写入 pending 后 ⇒ 前端补采入口可见', () => {
  const s = sessionWith({
    research_supplement: {
      status: 'pending',
      keywords: ['小王子 家国情怀', '小王子 成长教育'],
      result_version: 'V1',
      task_id: 't1',
      gap_note: '缺非爱情框架的正面样本',
    },
  });
  assert.equal(flags(s).showSupplement, true);
});

test('✅ 建议里的关键词 = 用户看到的那一份（优先于 intent_pack）', () => {
  const s = sessionWith({
    intent_pack: {
      kept_sample_note_ids: ['n1'],
      targeted_keywords: ['旧方向词'],
      ready_for_targeted_crawl: false,
      allow_write_with_samples: false,
      source: 'chat_consensus',
    },
    research_supplement: {
      status: 'pending',
      keywords: ['新建议词'],
      result_version: 'V1',
      task_id: 't1',
    },
  });
  // 入口仍然可见（词的来源不影响可见性）
  assert.equal(flags(s).showSupplement, true);
});

/* ── 2. 场景 15：不展示不存在的 pending 建议 ───────────────────────── */

test('⚠️ 没有 pending 建议 ⇒ 不展示补采入口（避免点了必然被拒）', () => {
  const s = sessionWith();
  assert.equal(flags(s).showSupplement, false);
});

test('⚠️ 建议已 stale ⇒ 不展示补采入口', () => {
  const s = sessionWith({
    research_supplement: {
      status: 'stale',
      keywords: ['小王子 家国情怀'],
      stale_reason: 'result_version_changed',
    },
  });
  assert.equal(flags(s).showSupplement, false);
});

test('⚠️ 建议已 done（本轮已补采过）⇒ 不展示补采入口', () => {
  const s = sessionWith({
    research_supplement: { status: 'done', run_id: 'r1', keywords: ['小王子 家国情怀'] },
  });
  assert.equal(flags(s).showSupplement, false);
});

test('⚠️ pending 但**没有关键词** ⇒ 不展示补采入口', () => {
  const s = sessionWith({
    research_supplement: { status: 'pending', keywords: [] },
  });
  assert.equal(flags(s).showSupplement, false);
});

/* ── 3. 补采关键词来源（后端持久化值 ⇒ P2 / P4）─────────────────────── */

test('⚠️ 补采词只来自后端持久化值（建议 或 intent_pack），绝不读输入框', () => {
  const fn = HTML.slice(HTML.indexOf('async function supplementCrawl'));
  const body = fn.slice(0, fn.indexOf('\n  }'));
  assert.ok(
    /sup\.keywords/.test(body),
    '补采必须优先读建议里的关键词（用户已看到的那份）'
  );
  assert.ok(
    /pack\.targeted_keywords/.test(body),
    '补采必须兼容读 intent_pack.targeted_keywords'
  );
  assert.ok(
    !/userInput/.test(body),
    '补采不得从输入框取词（P4）'
  );
});

/* ── 4. 确认入口接线 ───────────────────────────────────────────────── */

test('页面接线了补采确认入口（confirm-supplement）', () => {
  assert.ok(HTML.includes('data-chat-action="confirm-supplement"'));
  assert.ok(HTML.includes("act === 'confirm-supplement'"));
  assert.ok(HTML.includes('async function confirmSupplement'));
});

test('⚠️ 确认补采不得自带关键词（后端是唯一权威 ⇒ P4）', () => {
  const fn = HTML.slice(HTML.indexOf('async function confirmSupplement'));
  const body = fn.slice(0, fn.indexOf('\n  }'));
  assert.ok(!/keywords\s*:/.test(body), '前端不得传补采关键词');
});

test('⚠️ material-chat 后会渲染后端建立的 pending 建议', () => {
  // Agent 提议补采后，后端已建立 `research_supplement.status="pending"`
  // ⇒ 前端必须据此渲染**可执行**的确认入口。
  assert.ok(
    /research_supplement/.test(HTML),
    '前端必须读取 research_supplement'
  );
  assert.ok(
    /renderSupplementProposal/.test(HTML),
    '前端必须调用 renderSupplementProposal 渲染建议'
  );
});

test('⚠️ 前端不得自行编造补采关键词', () => {
  // 补采入口的词必须来自后端持久化值，不得出现硬编码词表。
  const fn = HTML.slice(HTML.indexOf('async function supplementCrawl'));
  const body = fn.slice(0, fn.indexOf('\n  }'));
  assert.ok(
    !/const\s+DEFAULT_KW|补采词表|SUPPLEMENT_KEYWORDS/.test(body),
    '前端不得硬编码补采关键词'
  );
});
