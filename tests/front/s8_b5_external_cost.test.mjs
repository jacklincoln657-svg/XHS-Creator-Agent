/**
 * S8 批次 5 · 外部源成本优化（方案 ②）的**前端接线断言**
 *
 * 运行：node --test tests/front/s8_b5_external_cost.test.mjs
 *
 * ## 背景（2026-12-02 实测）
 *
 * | 阶段 | 实测耗时 |
 * |---|---|
 * | 判定（1 次 LLM） | **~7 秒** |
 * | 联网（5 搜索 + 1 fetch） | **~165 秒** |
 *
 * ⚠️ 2026-12-01 真实走查显示：**每轮采集结束都跑一次完整外部源**
 * （第一轮 161 秒 + 第二轮 171 秒 ≈ **344 秒**），
 * 而第一轮的方向卡（`discovery_brief`）**完全不读** `external_fact_block`
 * ⇒ 第一轮那次 **100% 是浪费**。
 *
 * ## 本方案（用户 2026-12-02 裁决：方案 ②）
 *
 * | 轮次 | 判定 | 联网 |
 * |---|---|---|
 * | 第一轮（摸底） | ❌ **不触发** | ❌ |
 * | 第二轮（定向） | ✅ 7 秒 | ❌ **不联网** |
 * | 第三轮（补采） | ✅ 7 秒 | ❌ **不联网** |
 * | **写稿** | ✅ | ✅ **自动跑**（时机最准，且真的进 Writer） |
 *
 * ## 本文件锁住什么
 *
 * 1. 第一轮**不得**触发外部源（纯浪费）
 * 2. 中间轮**必须**传 `assess_only: true`（只判定不联网）
 * 3. 前端**必须**把 `assess_only` 传给后端
 * 4. 只判定模式的提示**必须**如实说"需要核验/不需要"，**不得**说成已核验
 * 5. 后端**必须**支持 `assess_only` 参数
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(__dirname, '../..');
const HTML = readFileSync(resolve(ROOT, 'static/topic_research.html'), 'utf8');
const ROUTES = readFileSync(
  resolve(ROOT, 'app/api/routes_research_session.py'),
  'utf8'
);
const SCHEMAS = readFileSync(resolve(ROOT, 'app/models/schemas.py'), 'utf8');

/** 取出某个顶层函数的函数体（按缩进 2 空格的 function 边界切）。 */
function fnBody(name) {
  const i = HTML.indexOf(`  async function ${name}`);
  assert.ok(i >= 0, `找不到 ${name}`);
  const body = HTML.slice(i);
  const end = body.search(/\n  (async )?function /);
  return end >= 0 ? body.slice(0, end) : body;
}

/* ── 1. 第一轮不得触发外部源 ─────────────────────────────────────── */

test('🔴 第一轮（exploratory）不得触发外部源', () => {
  const body = fnBody('finishRun');
  const idx = body.indexOf('runExternalResearchAfterSync');
  assert.ok(idx >= 0, 'finishRun 里必须有 runExternalResearchAfterSync 调用');

  // ⚠️ 守卫必须**紧邻**调用点（同一 if 块内）⇒ 否则第一轮也会跑
  // ⚠️ 窗口收窄到 120 字符 ⇒ 挡掉「几行之前的另一个 if」
  const before = body.slice(Math.max(0, idx - 120), idx);
  assert.match(
    before,
    /phase\s*===\s*'targeted'/,
    '外部源调用必须被 `phase === "targeted"` 守卫 ⇒ 第一轮不触发'
  );
  // ⚠️ 守卫与调用之间**不得**出现「无条件执行」的第二处调用
  const after = body.slice(idx, idx + 400);
  assert.equal(
    (after.match(/runExternalResearchAfterSync\(/g) || []).length,
    1,
    'finishRun 里外部源调用点只能有一个 ⇒ 不能第一轮也调'
  );
});

test('🔴 第一轮不得调用任何外部源 API', () => {
  // assessAndRunExternalResearch 只应出现在 runExternalResearchAfterSync 里
  const calls = HTML.split('assessAndRunExternalResearch').length - 1;
  assert.ok(calls >= 1, '必须有调用');
  const fn = fnBody('runExternalResearchAfterSync');
  assert.ok(
    fn.includes('assessAndRunExternalResearch'),
    '调用必须在 runExternalResearchAfterSync 内（统一入口）'
  );
});

/* ── 2. 中间轮必须只判定不联网 ───────────────────────────────────── */

test('🔴 中间轮必须传 assess_only: true', () => {
  const body = fnBody('finishRun');
  assert.match(
    body,
    /assessOnly:\s*true/,
    '中间轮必须用 assessOnly: true ⇒ 只判定不联网'
  );
});

test('🔴 runExternalResearchAfterSync 必须支持 assessOnly 开关', () => {
  const body = fnBody('runExternalResearchAfterSync');
  // ⚠️ **不要**写死变量名（`cfg` / `opts`）⇒ 变量一改名断言就假失败。
  // ⇒ 只断言「有 assessOnly 开关 + 默认取反（false）」。
  assert.match(
    body,
    /const\s+assessOnly\s*=\s*!!\w+\.assessOnly/,
    '必须有 assessOnly 开关（默认 false ⇒ 写稿轮等仍走完整流程）'
  );
});

test('🔴 assess_only 必须传给后端', () => {
  const body = fnBody('runExternalResearchAfterSync');
  assert.match(
    body,
    /assess_only:\s*assessOnly/,
    '必须把 assess_only 传给后端（否则前端开关无效）'
  );
});

/* ── 3. 后端必须支持 assess_only ─────────────────────────────────── */

test('🔴 后端请求模型必须有 assess_only 字段', () => {
  assert.match(
    SCHEMAS,
    /class ExternalResearchAssessRunRequest[\s\S]*?assess_only:\s*bool/,
    'ExternalResearchAssessRunRequest 必须有 assess_only 字段'
  );
});

test('🔴 后端端点必须把 assess_only 映射到 run_research', () => {
  assert.match(
    ROUTES,
    /run_research=not bool\(request\.assess_only\)/,
    '端点必须 `run_research = not assess_only`'
  );
});

/* ── 4. 只判定提示必须如实 ───────────────────────────────────────── */

test('🔴 只判定必须有独立的提示函数', () => {
  assert.ok(
    HTML.includes('function externalAssessOnlyHint'),
    '必须有 externalAssessOnlyHint（只判定模式的提示）'
  );
});

test('🔴 只判定提示不得说成"已完成核验"', () => {
  const i = HTML.indexOf('function externalAssessOnlyHint');
  assert.ok(i >= 0);
  const body = HTML.slice(i);
  const end = body.search(/\n  (async )?function /);
  const fn = end >= 0 ? body.slice(0, end) : body;

  // 只判定模式**不得**声称外部事实已经核验完成
  assert.ok(
    !fn.includes('外部事实研究已完成'),
    '只判定模式不得说"外部事实研究已完成"（那是联网后的状态）'
  );
  assert.ok(
    fn.includes('写稿时会'),
    '只判定提示必须说明写稿时会再核验（让用户知道后面还有一步）'
  );
});

test('🔴 只判定提示必须区分 SKIP 与需要核验', () => {
  const i = HTML.indexOf('function externalAssessOnlyHint');
  const body = HTML.slice(i);
  const end = body.search(/\n  (async )?function /);
  const fn = end >= 0 ? body.slice(0, end) : body;
  assert.match(fn, /SKIP/, '必须处理 SKIP 分支（不需要核验）');
  assert.match(fn, /research_targets/, '必须展示 research_targets（要核验什么）');
  assert.match(fn, /content_directions/, '必须展示 content_directions（可查方向）');
});

/* ── 5. 不得引入第二套判定入口 ───────────────────────────────────── */

test('⚠️ 不得新增第二个外部源触发入口（避免两套判定）', () => {
  // 前端只允许一处调用后端外部源端点
  const apiCalls = HTML.split('assessAndRunExternalResearch').length - 1;
  assert.ok(
    apiCalls <= 2,
    `前端调用点过多（${apiCalls} 处）⇒ 可能出现多套判定入口`
  );
  // 后端服务层只有一个入口
  const svc = readFileSync(
    resolve(ROOT, 'app/services/research/external_research_session.py'),
    'utf8'
  );
  const defs = svc.match(/^def assess_and_run_for_session/gm) || [];
  assert.equal(defs.length, 1, '服务层只能有一个 assess_and_run_for_session 入口');
});
