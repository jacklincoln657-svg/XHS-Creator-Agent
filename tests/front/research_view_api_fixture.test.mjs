/**
 * A 方案：前端选材判定 —— 用**真实 API 响应**驱动**真实的** `buildMaterialSelectionMap()`。
 *
 * ## 为什么这个文件存在
 *
 * 上一轮「旧 Session 默认全选修复」有 105 个前端单测全绿，真人走查却是 0/20。
 * 根因：前端单测**直接喂裸 JSON**，绕过了 **Pydantic + FastAPI 序列化** ——
 * API 会把「字段缺失」补成 `False`，前端拿到的根本不是「旧数据」。
 *
 * ⇒ 本文件消费 `tests/front/fixtures/api_selection_*.json`
 *    —— 那是 `tests/test_legacy_session_api_roundtrip.py` 用**真实 TestClient**
 *       跑出来的**真实 API 响应**。
 * ⇒ 前端逻辑用**实际的 JS 函数** `buildMaterialSelectionMap`，不在 JS 里复制一遍。
 *
 * ⚠️ fixture 由后端测试生成（`test_api_fixtures_generated_for_frontend`）。
 *    若 fixture 缺失，本文件会**显式失败**而不是静默跳过 —— 避免又出现「单测全绿但测不到真实形态」。
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, existsSync } from 'node:fs';
import { resolve, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  buildMaterialSelectionMap,
  countMaterialSelection,
} from '../../static/js/topic_research_core.js';

const __dirname = dirname(fileURLToPath(import.meta.url));
const FIXTURE_DIR = resolve(__dirname, 'fixtures');

function loadFixture(name) {
  const path = resolve(FIXTURE_DIR, `api_selection_${name}.json`);
  assert.ok(
    existsSync(path),
    `缺少 fixture ${path} —— 请先运行 pytest tests/test_legacy_session_api_roundtrip.py 生成`
  );
  return JSON.parse(readFileSync(path, 'utf8'));
}

/** 把 fixture 还原成前端拿到的 session 形态。 */
function toSession(fixture) {
  return {
    material_refs: {
      note_ids: fixture.note_ids,
      notes: fixture.api_material_refs_notes,
    },
  };
}

function selectedOf(fixture) {
  const r = buildMaterialSelectionMap(toSession(fixture));
  return Object.keys(r.selectedMap).filter((k) => r.selectedMap[k]).sort();
}

/* ══ 场景 1：旧数据（API 返回 null）⇒ 默认全选 ═════════════════════════ */

test('真实 API：旧数据（selected_for_writing=null）⇒ 默认全选', () => {
  const fx = loadFixture('legacy_missing');
  // 前置：API 真的返回了 null（未设置）
  assert.ok(
    fx.api_material_refs_notes.every((n) => n.selected_for_writing === null),
    'fixture 必须是 API 返回的 null 形态'
  );

  const r = buildMaterialSelectionMap(toSession(fx));
  assert.equal(r.legacyDefaultAll, true, '必须识别为旧数据');
  assert.equal(r.hasExplicitFlags, false, '旧数据不得有显式标记');
  assert.equal(selectedOf(fx).length, fx.note_ids.length, '旧数据必须默认全选');
  assert.deepEqual(selectedOf(fx), [...fx.expected_selected].sort());
});

test('真实 API：旧数据计数 = 全部', () => {
  const fx = loadFixture('legacy_missing');
  const c = countMaterialSelection(toSession(fx));
  assert.equal(c.selectedCount, fx.note_ids.length);
  assert.equal(c.totalCount, fx.note_ids.length);
});

/* ══ 场景 2：显式全 false ⇒ 全部不选 ═══════════════════════════════════ */

test('真实 API：显式全 false ⇒ 全部不选（不得触发旧数据回退）', () => {
  const fx = loadFixture('explicit_all_false');
  assert.ok(
    fx.api_material_refs_notes.every((n) => n.selected_for_writing === false),
    'fixture 必须是 API 返回的显式 false 形态'
  );

  const r = buildMaterialSelectionMap(toSession(fx));
  assert.equal(r.legacyDefaultAll, false, '显式 false 不得被当成旧数据');
  assert.equal(r.hasExplicitFlags, true);
  assert.equal(selectedOf(fx).length, 0, '显式全 false 必须全部不选');
  assert.equal(countMaterialSelection(toSession(fx)).selectedCount, 0);
});

/* ══ 场景 3：混合 true/false ⇒ 只认明确选中的 ═══════════════════════════ */

test('真实 API：混合 true/false ⇒ 只认明确选中的材料', () => {
  const fx = loadFixture('mixed');
  const r = buildMaterialSelectionMap(toSession(fx));
  assert.equal(r.legacyDefaultAll, false);
  assert.equal(r.hasExplicitFlags, true);

  const selected = selectedOf(fx);
  assert.equal(selected.length, 5, '应恰好选中 5 篇');
  assert.deepEqual(selected, [...fx.expected_selected].sort());
  assert.equal(countMaterialSelection(toSession(fx)).selectedCount, 5);
});

/* ══ 核心不变量：旧数据 vs 显式全 false 必须可区分 ═════════════════════ */

test('真实 API：旧数据与显式全 false 在前端表现必须不同', () => {
  const legacy = loadFixture('legacy_missing');
  const explicit = loadFixture('explicit_all_false');
  assert.notDeepEqual(
    selectedOf(legacy),
    selectedOf(explicit),
    '旧数据与显式全 false 不得表现相同'
  );
  assert.equal(selectedOf(legacy).length, 20);
  assert.equal(selectedOf(explicit).length, 0);
});

/* ══ null 与「键缺失」必须同等对待 ════════════════════════════════════ */

test('真实 API：null 与键缺失都算「未设置」', () => {
  const withNull = {
    material_refs: {
      note_ids: ['a', 'b'],
      notes: [
        { note_id: 'a', selected_for_writing: null },
        { note_id: 'b', selected_for_writing: null },
      ],
    },
  };
  const withMissing = {
    material_refs: {
      note_ids: ['a', 'b'],
      notes: [{ note_id: 'a' }, { note_id: 'b' }],
    },
  };
  const rNull = buildMaterialSelectionMap(withNull);
  const rMissing = buildMaterialSelectionMap(withMissing);
  assert.equal(rNull.legacyDefaultAll, true);
  assert.equal(rMissing.legacyDefaultAll, true);
  assert.deepEqual(rNull.selectedMap, rMissing.selectedMap);
});

test('真实 API：显式 false 绝不被当成「未设置」重勾', () => {
  const s = {
    material_refs: {
      note_ids: ['a', 'b'],
      notes: [
        { note_id: 'a', selected_for_writing: true },
        { note_id: 'b', selected_for_writing: false },
      ],
    },
  };
  const r = buildMaterialSelectionMap(s);
  assert.equal(r.legacyDefaultAll, false);
  assert.equal(r.selectedMap.a, true);
  assert.equal(r.selectedMap.b, false);
});
