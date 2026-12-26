/**
 * A′：研究发现多选合并 —— 单元 + API 级往返 + Handoff 完整性。
 *
 * ## 缺陷背景
 *
 * 后端 `research_read_service.save_selection()` 是**整单替换**语义，
 * 而前端原本只提交**当前点击的那一条** ⇒ 用户确认第 2 条发现时，
 * 第 1 条的选择被**静默抹掉**（用户数据丢失）。
 *
 * 页面文案明确承诺「**可以多选**」⇒ 必须兑现。
 *
 * ## A′ 方案（前端合并，后端零改动）
 *
 * 提交时先读回**服务端真实**的选择集合，只替换当前这一条，
 * 其余原样保留 ⇒ 提交完整集合给后端。
 *
 * ⚠️ **串行提交** —— 连续快速操作时，后一次请求必须基于**前一次的结果**，
 *    否则两个请求各自拿着同一份旧快照会互相覆盖。
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  mergeSelection,
  buildSelectionPayload,
  buildSelectionMap,
} from '../../static/js/topic_research_core.js';

/* ══ 1. 纯函数：合并语义 ═════════════════════════════════════════════ */

test('A′ 合并：确认 rf_02 时保留已 accepted 的 rf_01', () => {
  const existing = { rf_01: { status: 'accepted', note: '' } };
  const merged = mergeSelection(existing, 'rf_02', 'accepted');
  const map = {};
  for (const s of merged) map[s.finding_id] = s.status;
  assert.equal(map.rf_01, 'accepted', 'rf_01 必须保留');
  assert.equal(map.rf_02, 'accepted', 'rf_02 必须生效');
  assert.equal(merged.length, 2);
});

test('A′ 合并：将 rf_02 改为暂不采用，rf_01 仍保持 accepted', () => {
  const existing = {
    rf_01: { status: 'accepted', note: '' },
    rf_02: { status: 'accepted', note: '' },
  };
  const merged = mergeSelection(existing, 'rf_02', 'excluded');
  const map = {};
  for (const s of merged) map[s.finding_id] = s.status;
  assert.equal(map.rf_01, 'accepted', 'rf_01 必须保持 accepted');
  assert.equal(map.rf_02, 'excluded', 'rf_02 必须被改成 excluded');
});

test('A′ 合并：只替换当前这一条，其余原样保留（含 note）', () => {
  const existing = {
    rf_01: { status: 'accepted', note: '这条很重要' },
    rf_03: { status: 'excluded', note: '不采用' },
  };
  const merged = mergeSelection(existing, 'rf_01', 'excluded');
  assert.equal(merged.length, 2, '不得新增或丢失条目');
  const byId = {};
  for (const s of merged) byId[s.finding_id] = s;
  assert.equal(byId.rf_01.status, 'excluded');
  assert.equal(byId.rf_03.status, 'excluded');
  assert.equal(byId.rf_03.note, '不采用', '其它条目的 note 必须原样保留');
});

test('A′ 合并：已有为空时正常新增', () => {
  const merged = mergeSelection({}, 'rf_01', 'accepted');
  assert.equal(merged.length, 1);
  assert.equal(merged[0].finding_id, 'rf_01');
  assert.equal(merged[0].status, 'accepted');
});

test('A′ 合并：existing 为 null / undefined 不崩', () => {
  assert.equal(mergeSelection(null, 'rf_01', 'accepted').length, 1);
  assert.equal(mergeSelection(undefined, 'rf_01', 'accepted').length, 1);
});

test('A′ 合并：finding_id 为空时返回原集合（不产生空条目）', () => {
  const merged = mergeSelection({ rf_01: { status: 'accepted', note: '' } }, '', 'accepted');
  assert.equal(merged.length, 1);
  assert.equal(merged[0].finding_id, 'rf_01');
});

test('A′ 合并：输出顺序稳定（先 existing 顺序，新增追加末尾）', () => {
  const existing = {
    rf_01: { status: 'accepted', note: '' },
    rf_02: { status: 'accepted', note: '' },
  };
  const merged = mergeSelection(existing, 'rf_03', 'accepted');
  assert.deepEqual(merged.map((s) => s.finding_id), ['rf_01', 'rf_02', 'rf_03']);
});

/* ══ 2. 与既有选择读取口径对齐 ═══════════════════════════════════════ */

test('A′ 合并：输入来自 buildSelectionMap 的读取结果时同样成立', () => {
  // 前端实际路径：GET /research-topics → selection.selections → buildSelectionMap
  const selection = {
    selections: [
      { finding_id: 'rf_01', status: 'accepted', note: '' },
      { finding_id: 'rf_02', status: 'accepted', note: '' },
    ],
  };
  const map = buildSelectionMap(selection);
  const merged = mergeSelection(map, 'rf_02', 'excluded');
  const out = {};
  for (const s of merged) out[s.finding_id] = s.status;
  assert.equal(out.rf_01, 'accepted');
  assert.equal(out.rf_02, 'excluded');
});

test('A′ 合并：提交载荷仍只含 finding_id/status/note（不泄漏内部字段）', () => {
  const merged = mergeSelection(
    { rf_01: { status: 'accepted', note: 'x' } },
    'rf_02',
    'accepted'
  );
  const p = buildSelectionPayload(merged, 'ver_A');
  assert.equal(p.result_version, 'ver_A');
  assert.equal(p.selections.length, 2);
  for (const s of p.selections) {
    assert.deepEqual(Object.keys(s).sort(), ['finding_id', 'note', 'status']);
  }
});

/* ══ 3. 前端接线：必须用 mergeSelection，且必须串行 ═══════════════════ */

test('A′ 接线：submitSelection 必须走 mergeSelection（不得只提交当前一条）', async () => {
  const { readFileSync } = await import('node:fs');
  const { resolve, dirname } = await import('node:path');
  const { fileURLToPath } = await import('node:url');
  const __dirname = dirname(fileURLToPath(import.meta.url));
  const html = readFileSync(
    resolve(__dirname, '../../static/topic_research.html'),
    'utf8'
  );

  assert.ok(
    html.includes('mergeSelection'),
    'topic_research.html 必须使用 core.js 的 mergeSelection'
  );
  assert.ok(
    html.includes('currentSelectionMap'),
    '必须先读取服务端真实的选择集合再合并'
  );
  // ⚠️ 不得出现「只提交当前一条」的旧写法
  assert.ok(
    !/buildSelectionPayload\(\s*\[\s*\{\s*finding_id:\s*findingId/.test(html),
    '不得只提交当前这一条（会覆盖用户已确认的其它发现）'
  );
});

test('A′ 接线：提交必须串行（连续快速点击不互相覆盖）', async () => {
  const { readFileSync } = await import('node:fs');
  const { resolve, dirname } = await import('node:path');
  const { fileURLToPath } = await import('node:url');
  const __dirname = dirname(fileURLToPath(import.meta.url));
  const html = readFileSync(
    resolve(__dirname, '../../static/topic_research.html'),
    'utf8'
  );

  assert.ok(
    html.includes('s6SelectionSubmitChain'),
    '必须有串行提交链'
  );
  assert.ok(
    /s6SelectionSubmitChain\s*=\s*s6SelectionSubmitChain\s*\n?\s*\.then\(/.test(html),
    '串行链必须以上一次链的 resolve 为起点'
  );
  // ⚠️ 合并必须在**链的执行时刻**读最新状态 ⇒ 顺序固定
  assert.ok(
    html.includes('const merged = mergeSelection(currentSelectionMap(), findingId, status);'),
    '合并必须在 doSubmitSelection 内部（链的执行时刻）读取最新选择状态'
  );
});

test('A′ 接线：409 / 422 冲突机制未改变', async () => {
  const { readFileSync } = await import('node:fs');
  const { resolve, dirname } = await import('node:path');
  const { fileURLToPath } = await import('node:url');
  const __dirname = dirname(fileURLToPath(import.meta.url));
  const html = readFileSync(
    resolve(__dirname, '../../static/topic_research.html'),
    'utf8'
  );

  assert.ok(html.includes('err.status === 409 || err.status === 422'), '409/422 分支必须保留');
  assert.ok(html.includes('result_version_conflict') || html.includes('409'), '409 版本冲突机制必须保留');
});
