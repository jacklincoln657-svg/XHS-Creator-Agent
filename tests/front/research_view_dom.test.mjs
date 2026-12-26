/**
 * S6：浮层 / 抽屉的 DOM 行为测试（无浏览器，用最小 DOM 替身）
 *
 * 覆盖：
 * - 浮层：打开 / 三种关闭 / 焦点回归 / 背景滚动锁
 * - 抽屉：默认收起 / 展开收起 / 计数 / **不重复绑定 toggle**（回归防护）
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import { createOverlay, createDrawer } from '../../static/js/topic_research_view.js';

/* ── 最小 DOM 替身 ────────────────────────────────────────────────── */

function makeEl(tag) {
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    _html: '',
    _text: '',
    className: '',
    hidden: false,
    attrs: {},
    style: {},
    dataset: {},
    children: [],
    focused: false,
    focus() { el.focused = true; globalThis.document.activeElement = el; },
    setAttribute(k, v) { el.attrs[k] = v; },
    getAttribute(k) { return el.attrs[k]; },
    addEventListener(type, fn) { (el._handlers[type] = el._handlers[type] || []).push(fn); },
    removeEventListener(type, fn) {
      const list = el._handlers[type] || [];
      const i = list.indexOf(fn);
      if (i >= 0) list.splice(i, 1);
    },
    fire(type, ev) {
      (el._handlers[type] || []).forEach((fn) => fn(ev || { preventDefault() {}, stopPropagation() {} }));
    },
    set innerHTML(v) { el._html = String(v); el._text = String(v).replace(/<[^>]*>/g, ''); },
    get innerHTML() { return el._html; },
    set textContent(v) { el._text = String(v); el._html = String(v); },
    get textContent() { return el._text; },
    _handlers: {},
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      contains(c) { return this._set.has(c); },
      toggle(c, on) { if (on === undefined) { if (this._set.has(c)) this._set.delete(c); else this._set.add(c); } else if (on) this._set.add(c); else this._set.delete(c); },
    },
    querySelectorAll() { return []; },
  };
  el.classList._set = new Set(el.className ? el.className.split(/\s+/).filter(Boolean) : []);
  return el;
}

function installDom() {
  const doc = {
    body: makeEl('body'),
    activeElement: null,
    _keyHandlers: [],
    addEventListener(type, fn) { if (type === 'keydown') this._keyHandlers.push(fn); },
    removeEventListener(type, fn) {
      if (type !== 'keydown') return;
      const i = this._keyHandlers.indexOf(fn);
      if (i >= 0) this._keyHandlers.splice(i, 1);
    },
    fireKey(key) {
      this._keyHandlers.forEach((fn) => fn({ key, preventDefault() {}, stopPropagation() {} }));
    },
  };
  globalThis.document = doc;
  return doc;
}

function makeOverlayParts() {
  const root = makeEl('div');
  const panel = makeEl('div');
  const body = makeEl('div');
  const title = makeEl('div');
  const meta = makeEl('div');
  const closeBtn = makeEl('button');
  const backdrop = makeEl('div');
  return { root, panel, body, title, meta, closeBtn, backdrop };
}

function makeDrawerParts() {
  const drawer = makeEl('aside');
  const toggle = makeEl('button');
  const count = makeEl('span');
  return { drawer, toggle, count };
}

/* ── 浮层 ─────────────────────────────────────────────────────────── */

test('浮层：默认关闭', () => {
  installDom();
  const o = createOverlay(makeOverlayParts());
  assert.equal(o.isOpen(), false);
});

test('浮层：show 后打开并渲染内容', () => {
  installDom();
  const parts = makeOverlayParts();
  const o = createOverlay(parts);
  o.show({ mode: 'note', state: 'ready', title: '标题', author: '作者', metrics: {}, body: '正文', hasBody: true, comments: [], commentsEmpty: true }, null);
  assert.equal(o.isOpen(), true);
  assert.equal(parts.root.hidden, false);
  assert.ok(parts.title.textContent.includes('标题'));
});

test('浮层：关闭按钮可关闭', () => {
  installDom();
  const parts = makeOverlayParts();
  const o = createOverlay(parts);
  o.show({ title: 'x' }, null);
  parts.closeBtn.fire('click');
  assert.equal(o.isOpen(), false);
  assert.equal(parts.root.hidden, true);
});

test('浮层：点遮罩可关闭', () => {
  installDom();
  const parts = makeOverlayParts();
  const o = createOverlay(parts);
  o.show({ title: 'x' }, null);
  parts.backdrop.fire('click');
  assert.equal(o.isOpen(), false);
});

test('浮层：Esc 可关闭', () => {
  const doc = installDom();
  const parts = makeOverlayParts();
  const o = createOverlay(parts);
  o.show({ title: 'x' }, null);
  doc.fireKey('Escape');
  assert.equal(o.isOpen(), false);
});

test('浮层：非 Esc 键不关闭', () => {
  const doc = installDom();
  const parts = makeOverlayParts();
  const o = createOverlay(parts);
  o.show({ title: 'x' }, null);
  doc.fireKey('a');
  assert.equal(o.isOpen(), true);
});

test('浮层：打开时锁定背景滚动，关闭后恢复', () => {
  installDom();
  const parts = makeOverlayParts();
  const o = createOverlay(parts);
  document.body.style.overflow = 'auto';
  o.show({ title: 'x' }, null);
  assert.equal(document.body.style.overflow, 'hidden');
  o.hide();
  assert.equal(document.body.style.overflow, 'auto');
});

test('浮层：关闭后焦点回到触发元素', () => {
  installDom();
  const parts = makeOverlayParts();
  const o = createOverlay(parts);
  const trigger = makeEl('button');
  o.show({ title: 'x' }, trigger);
  o.hide();
  assert.equal(trigger.focused, true);
});

test('浮层：关闭后不残留 overflow 锁定', () => {
  installDom();
  const parts = makeOverlayParts();
  const o = createOverlay(parts);
  o.show({ title: 'x' }, null);
  o.hide();
  assert.equal(document.body.style.overflow, '');
});

/* ── 抽屉 ─────────────────────────────────────────────────────────── */

test('抽屉：默认收起', () => {
  installDom();
  const parts = makeDrawerParts();
  const d = createDrawer(parts);
  assert.equal(d.isOpen(), false);
  assert.equal(parts.drawer.classList.contains('is-open'), false);
});

test('抽屉：open / close 切换 is-open class', () => {
  installDom();
  const parts = makeDrawerParts();
  const d = createDrawer(parts);
  d.open();
  assert.equal(parts.drawer.classList.contains('is-open'), true);
  assert.equal(d.isOpen(), true);
  d.close();
  assert.equal(parts.drawer.classList.contains('is-open'), false);
});

test('抽屉：计数写入并更新 aria-expanded', () => {
  installDom();
  const parts = makeDrawerParts();
  const d = createDrawer(parts);
  d.setCount(5);
  assert.equal(parts.count.textContent, '5');
  d.open();
  assert.equal(parts.toggle.getAttribute('aria-expanded'), 'true');
  d.close();
  assert.equal(parts.toggle.getAttribute('aria-expanded'), 'false');
});

test('抽屉：setCount 不得把 aria-expanded 弄反（开着时应为 true）', () => {
  installDom();
  const parts = makeDrawerParts();
  const d = createDrawer(parts);
  d.open();
  d.setCount(3); // 计数刷新发生在抽屉打开时
  assert.equal(parts.toggle.getAttribute('aria-expanded'), 'true',
    'setCount 不得把 aria-expanded 写成 false');
  d.close();
  d.setCount(4);
  assert.equal(parts.toggle.getAttribute('aria-expanded'), 'false');
});

test('抽屉：初始化后 aria-expanded 为 false（默认收起）', () => {
  installDom();
  const parts = makeDrawerParts();
  createDrawer(parts);
  assert.equal(parts.drawer.classList.contains('is-open'), false);
  assert.equal(parts.toggle.getAttribute('aria-expanded'), 'false',
    '初始化必须走统一的 syncAria 路径');
});

test('抽屉：**不**自动绑定 toggle 点击（避免与页面双绑定）', () => {
  installDom();
  const parts = makeDrawerParts();
  const before = (parts.toggle._handlers.click || []).length;
  createDrawer(parts);
  const after = (parts.toggle._handlers.click || []).length;
  assert.equal(before, after, '抽屉模块不得自行绑定 toggle');
});

test('抽屉：toggle() 仍可手动切换', () => {
  installDom();
  const parts = makeDrawerParts();
  const d = createDrawer(parts);
  d.toggle();
  assert.equal(d.isOpen(), true);
  d.toggle();
  assert.equal(d.isOpen(), false);
});

test('抽屉：重复 close 幂等', () => {
  installDom();
  const parts = makeDrawerParts();
  const d = createDrawer(parts);
  d.close();
  d.close();
  assert.equal(d.isOpen(), false);
});


/* ══ A+B：页面文案静态核查（读真实 HTML）══════════════════════════════ */

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const __dir = dirname(fileURLToPath(import.meta.url));
const HTML_PATH = resolve(__dir, '../../static/topic_research.html');
const html = readFileSync(HTML_PATH, 'utf8');

test('A+B：说明位 ① 存在且说清「确认发现 ≠ 决定写稿」', () => {
  assert.ok(html.includes('这里展示的是本轮研究从公开材料中归纳出的发现'));
  assert.ok(html.includes('确认研究发现不等于决定以它为题写稿'));
  assert.ok(html.includes('存在不同观点或反例时，也会展示相应内容'));
});

test('A+B：说明位 ② 存在且如实说明评论只是采集子集', () => {
  assert.ok(html.includes('评论仅代表本次采集到的部分'));
  assert.ok(html.includes('有些笔记可能没有可用评论'));
  assert.ok(html.includes('但如果它已经被确认的研究发现引用，相关证据摘录仍可能随研究发现一起传递'));
});

test('A+B：说明位 ② **不得**承诺「勾选的全文逐字进模型」', () => {
  assert.ok(!html.includes('未勾选的笔记不会进稿子'), '不得用不准确的说法');
  assert.ok(!html.includes('含正文和评论'), '不得暗示每篇都有完整评论');
});

test('A+B：Finding 文案统一为「确认这条研究发现」', () => {
  assert.ok(html.includes('确认这条研究发现'));
  assert.ok(html.includes('暂不采用这条研究发现'));
  assert.ok(html.includes('已确认这条研究发现'));
});

test('A+B：Finding 侧**不得**残留「确认这个方向」（创作方向侧保留）', () => {
  assert.ok(!html.includes('确认这个方向'), 'Finding 按钮不得再说「方向」');
  assert.ok(!html.includes('已确认这个方向'), 'Finding 徽章不得再说「方向」');
  // 创作方向侧的「方向」必须保留
  assert.ok(html.includes('confirmed_angle') || html.includes('selected_opportunity'));
});

test('A+B：交付卡按钮文案为「确定本次创作主题，交给写稿助手」', () => {
  assert.ok(html.includes('确定本次创作主题，交给写稿助手'));
});

test('A+B：交付卡说明含两路输入表述', () => {
  assert.ok(html.includes('① 你确认的研究发现及其证据'));
  assert.ok(html.includes('② 你勾选的原始材料'));
});

test('A+B：材料卡复选框存在且带 data-s6-keep', () => {
  assert.ok(html.includes('data-s6-keep='));
  assert.ok(html.includes('s6-keep-box'));
});

test('A+B：复选框点击**不得**触发材料全文浮层', () => {
  assert.ok(html.includes("closest('.s6-keep')"), '点击处理必须跳过复选框');
});

test('A+B：材料选择必须走专用接口（不得用通用 patch 覆盖 material_refs）', () => {
  // 专用接口在 `core.js` 的 `topicApi.updateMaterialSelection`
  const core = readFileSync(
    resolve(__dir, '../../static/js/topic_research_core.js'),
    'utf8'
  );
  assert.ok(core.includes('updateMaterialSelection'));
  assert.ok(core.includes('/material-selection'));
  assert.ok(
    core.includes("method: 'PATCH'"),
    '专用接口必须是 PATCH'
  );
  // 页面侧必须有独立保存函数，且调用专用接口
  assert.ok(
    html.includes('saveMaterialSelection'),
    '页面必须有独立的保存函数'
  );
  assert.ok(
    html.includes('topicApi.updateMaterialSelection'),
    '材料选择必须调用 topicApi.updateMaterialSelection'
  );
  // ⚠️ 不得用只含 notes 的裸对象覆盖 material_refs（那会清空 note_ids/run_ids）
  //    （注：`skipToWriteWithSamples` 里的 `patchSession({material_refs: ...})` 是**既有安全用法** ——
  //     它传的是 `Object.assign({}, refs, {notes})`，保留了 note_ids/run_ids。）
  assert.ok(
    !/patchSession\(\s*\{\s*material_refs:\s*\{\s*notes/.test(html),
    '不得用只含 notes 的裸对象覆盖 material_refs'
  );
});

test('A+B：复选框保存必须**串行**（避免乱序覆盖）', () => {
  assert.ok(html.includes('s6SelectionChain'), '必须用 Promise 链串行提交');
});

test('A+B：材料卡显示「被哪条发现引用」标注', () => {
  assert.ok(html.includes('s6-note-ref'));
  assert.ok(html.includes('buildNoteReferenceMap'));
});

test('A+B：全部取消勾选时提示「至少保留一篇」', () => {
  assert.ok(html.includes('至少保留一篇'));
});

test('A+B：材料为 0 时前端必须阻止创建 Handoff', () => {
  // 后端 `create_handoff_from_session` 会抛 `no_material_selected`，
  // 前端应先拦 ⇒ 用户立刻得到可操作提示，而不是一个失败态 Handoff。
  assert.ok(
    html.includes('countMaterialSelection(session).selectedCount === 0'),
    'confirmHandoff 必须检查已选材料数'
  );
  assert.ok(
    html.includes('请至少保留 1 篇材料作为写稿素材'),
    '必须给出可操作的提示文案'
  );
});

test('A+B：材料卡复选框文案为「保留」并带写稿素材说明', () => {
  assert.ok(html.includes('s6-keep-label'), '必须有复选框文案节点');
  assert.ok(html.includes('>保留</span>'), '复选框文案为「保留」');
  assert.ok(
    html.includes('勾选的笔记会作为写稿原始素材') ||
      html.includes('勾选的笔记会作为本次写稿的原始材料来源'),
    '复选框必须有写稿素材说明'
  );
});


/* ══ A+B：选材状态一致性（回归防护）══════════════════════════════════ */

test('A+B：复选框初始态必须来自后端 selected_for_writing', () => {
  // ⚠️ 回归防护（实测 bug）：`materials` 来自 run result，**没有** note_id /
  //    selected_for_writing ⇒ 复选框初始全部未勾选（后端却是 20 篇全选）。
  //    ⇒ 必须从 `material_refs.notes[]` 合入标记，且 key 要用 note_id。
  //
  // ⚠️ A+B 收尾：选材映射已抽到**共用纯函数** `buildMaterialSelectionMap`（core.js），
  //    页面**不得**再自己内联 `!!n.selected_for_writing`（那样旧 Session 会显示 0 篇）。
  const core = readFileSync(
    resolve(__dir, '../../static/js/topic_research_core.js'),
    'utf8'
  );
  assert.ok(
    core.includes('export function buildMaterialSelectionMap'),
    'core.js 必须导出 buildMaterialSelectionMap'
  );
  assert.ok(
    html.includes('buildMaterialSelectionMap(session)'),
    '页面必须用共用口径解析选材标记'
  );
  assert.ok(
    !html.includes('selMap[String(n.note_id)] = !!n.selected_for_writing'),
    '页面不得内联 `!!n.selected_for_writing`（旧数据会显示 0 篇）'
  );
  assert.ok(
    html.includes('selected_for_writing: selMap[nid]'),
    '必须把选材标记写回 material 项'
  );
});

test('A+B 收尾：旧 Session 默认全选必须走共用口径', () => {
  // 走查第 7 项：旧 Session（notes 缺 selected_for_writing）页面默认状态须与后端一致。
  // 后端口径：未设置 ⇒ 回退全量 note_ids ⇒ 页面必须默认全选。
  //
  // ⚠️ A 方案（2026-11-26）：「未设置」有**两种形态** ——
  //    ① 键缺失（磁盘旧数据）② 值为 `null`（经 API 序列化后）
  //    ⇒ 判定必须基于**值**，不是 `hasOwnProperty`。
  const core = readFileSync(
    resolve(__dir, '../../static/js/topic_research_core.js'),
    'utf8'
  );
  assert.ok(
    core.includes('legacyDefaultAll'),
    'core.js 必须区分「旧数据」与「显式标记」'
  );
  assert.ok(
    core.includes("raw !== null && raw !== undefined"),
    '必须按**值**判定未设置（null 与 undefined 都算），不能用 hasOwnProperty'
  );
  assert.ok(
    !core.includes("hasOwnProperty.call(n, 'selected_for_writing')"),
    '不得用 hasOwnProperty 判定（null 会被误判成「主动取消」）'
  );
  // 页面两处选材标记合入点都必须用共用函数
  const uses = html.match(/buildMaterialSelectionMap\(session\)/g) || [];
  assert.ok(uses.length >= 2, '两处选材标记合入点都要用共用口径');
});

test('A+B：note_id 必须能从 url 派生（run result item 没有 note_id 字段）', () => {
  // 后端 `note_bundle_store.extract_note_id`：url 末段 16+ 位字母数字 ⇒ note_id
  assert.ok(
    html.includes('/^[A-Za-z0-9]{16,}$/'),
    '前端必须按后端同规则从 url 派生 note_id'
  );
  assert.ok(
    html.includes('nidFromUrl'),
    '必须有统一的 note_id 派生函数'
  );
});

test('A+B：选材保存必须冻结快照（不能读实时 DOM）', () => {
  // ⚠️ 回归防护（实测 bug）：串行链里读实时 DOM ⇒ 连续取消时后者覆盖前者，
  //    最终变成「全部取消」（明明只取消了 15 个）。
  assert.ok(html.includes('currentSelectedIds'), '必须有快照取值函数');
  assert.ok(
    html.includes('const snapshot = currentSelectedIds();'),
    'change 处理器必须先冻结快照再入链'
  );
  assert.ok(
    html.includes('saveMaterialSelection(snapshot)'),
    '必须把快照传给保存函数'
  );
});

test('A+B：保存成功后必须刷新抽屉副标题', () => {
  assert.ok(html.includes('refreshMaterialDrawerSub'));
});
