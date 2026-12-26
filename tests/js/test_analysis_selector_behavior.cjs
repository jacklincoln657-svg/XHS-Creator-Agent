/* 5.2 分析选择器行为验证（最小 DOM 模拟）
 *
 * 验证：
 *  1. 从已有分析接口载入下拉选项
 *  2. URL 带 analysis_id 时自动选中对应项（Stage 2→3 接力）
 *  3. 列表读取失败 ≠ 没有分析：显示「暂不可获取」并保留手动输入兜底
 *  4. 空列表时提示先去做分析
 *  5. 未知 analysis_id 回落手动输入
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const HTML = fs.readFileSync(
  path.join(__dirname, '..', '..', 'static', 'module_b_experiment.html'),
  'utf8'
);

function extract(name) {
  const re = new RegExp('(?:async\\s+)?function\\s+' + name + '\\s*\\([^)]*\\)\\s*\\{');
  const m = HTML.match(re);
  if (!m) throw new Error('找不到函数 ' + name);
  const start = m.index;
  let depth = 0;
  const i = HTML.indexOf('{', start);
  for (let j = i; j < HTML.length; j++) {
    if (HTML[j] === '{') depth++;
    else if (HTML[j] === '}') { depth--; if (depth === 0) return HTML.slice(start, j + 1); }
  }
  throw new Error('函数体未闭合 ' + name);
}

let failures = 0;
function check(name, cond, extra) {
  if (cond) console.log('OK   ' + name);
  else { failures++; console.log('FAIL ' + name + (extra ? '  -> ' + extra : '')); }
}

const RUNS = [
  { analysis_id: 'an_new', dataset_id: 'ds_a', status: 'completed', updated_at: '2026-10-30T09:44:00+00:00' },
  { analysis_id: 'an_mid', dataset_id: 'ds_b', status: 'running', updated_at: '2026-10-30T10:00:00+00:00' },
  { analysis_id: 'an_old', dataset_id: 'ds_c', status: 'partial', updated_at: '2026-10-30T08:00:00+00:00' },
];

function makeEl(id) {
  return {
    id, value: '', innerHTML: '', textContent: '', disabled: false, style: {},
    _h: {},
    addEventListener(t, f) { (this._h[t] = this._h[t] || []).push(f); },
    fire(t) { (this._h[t] || []).forEach((f) => f()); },
    focus() {},
  };
}

function build({ fetchImpl, urlAid }) {
  const els = {};
  ['aid', 'aidSel', 'aidMeta', 'mode', 'err', 'meta', 'list', 'simBanner'].forEach((i) => { els[i] = makeEl(i); });
  els.aid.value = urlAid || '';

  const ctxMounts = [];
  const ctx = {
    mount(host, opts) { ctxMounts.push(opts); return Promise.resolve(null); },
    getAccountId() { return 'dragon_anime_account'; },
    setAccountId() {},
    EVENT: 'xhs:account-context-change',
  };

  const document = { getElementById: (id) => els[id] || null, addEventListener() {} };
  const window = { AccountContext: ctx, addEventListener() {}, __els: els };

  const sandbox = {
    window, document, console, Promise, Array, Object, String, Number, JSON,
    encodeURIComponent, fetch: fetchImpl, setTimeout, clearTimeout,
    location: { search: '' }, URLSearchParams,
  };
  sandbox.globalThis = sandbox;
  sandbox.__ctx = ctxMounts;
  sandbox.__els = els;
  vm.createContext(sandbox);

  const src = [
    'const $=id=>window.__els[id];',
    'function esc(s){return String(s==null?"":s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;","\\"":"&quot;"}[c]));}',
    extract('runLabel'),
    extract('sortRuns'),
    extract('setAid'),
    extract('loadRuns'),
    'async function load(){ }',
    'function renderAccountContext(){ window.__ctx.push({taskLabel:$("aid").value}); }',
  ].join('\n');

  vm.runInContext(src, sandbox);
  return { sandbox, els, ctxMounts };
}

(async function run() {
  // ---------- 场景 1：正常载入 + URL 接力 ----------
  {
    const b = build({
      urlAid: 'an_new',
      fetchImpl: (url) => {
        if (String(url).indexOf('/api/module-b-analysis/runs') === 0) {
          return Promise.resolve({ ok: true, json: () => Promise.resolve({ analyses: RUNS }) });
        }
        return Promise.reject(new Error('unexpected ' + url));
      },
    });
    await b.sandbox.loadRuns();

    const sel = b.els.aidSel;
    check('下拉已渲染选项', sel.innerHTML.indexOf('an_new') >= 0, sel.innerHTML.slice(0, 120));
    check('URL analysis_id 自动选中', sel.value === 'an_new', sel.value);
    check('已选分析提示已更新', b.els.aidMeta.textContent.indexOf('an_new') >= 0, b.els.aidMeta.textContent);
    check('手动输入框在有选项时隐藏', b.els.aid.style.display === 'none', b.els.aid.style.display);
    check('completed 排在最前', sel.innerHTML.indexOf('an_new') < sel.innerHTML.indexOf('an_old'));
    check('running 排在 partial 前', sel.innerHTML.indexOf('an_mid') < sel.innerHTML.indexOf('an_old'));
    check('提供了手动输入兜底项', sel.innerHTML.indexOf('__manual__') >= 0);
    check('status 在标签中明示', sel.innerHTML.indexOf('completed') >= 0 && sel.innerHTML.indexOf('running') >= 0);
    check('dataset_id 在标签中明示', sel.innerHTML.indexOf('ds_a') >= 0);
  }

  // ---------- 场景 2：读取失败 ≠ 没有分析 ----------
  {
    const b = build({
      urlAid: 'an_new',
      fetchImpl: () => Promise.reject(new Error('network down')),
    });
    await b.sandbox.loadRuns();
    check('失败时显示暂不可获取', b.els.aidSel.innerHTML.indexOf('暂不可获取') >= 0, b.els.aidSel.innerHTML);
    check('失败时保留手动输入兜底', b.els.aidSel.innerHTML.indexOf('__manual__') >= 0);
    check('失败时不谎称「暂无分析」', b.els.aidSel.innerHTML.indexOf('暂无分析') < 0);
    check('失败时说明可手动输入', b.els.aidMeta.textContent.indexOf('手动输入') >= 0, b.els.aidMeta.textContent);
    check('失败时保留已有 analysis_id', b.els.aid.value === 'an_new', b.els.aid.value);
  }

  // ---------- 场景 3：空列表 ----------
  {
    const b = build({
      urlAid: '',
      fetchImpl: () => Promise.resolve({ ok: true, json: () => Promise.resolve({ analyses: [] }) }),
    });
    await b.sandbox.loadRuns();
    check('空列表提示先去做分析', b.els.aidMeta.textContent.indexOf('完成一次分析') >= 0, b.els.aidMeta.textContent);
    check('空列表仍提供手动输入', b.els.aidSel.innerHTML.indexOf('__manual__') >= 0);
  }

  // ---------- 场景 4：URL 带未知 analysis_id ----------
  {
    const b = build({
      urlAid: 'an_unknown',
      fetchImpl: () => Promise.resolve({ ok: true, json: () => Promise.resolve({ analyses: RUNS }) }),
    });
    await b.sandbox.loadRuns();
    check('未知 analysis_id 回落到手动输入', b.els.aidSel.value === '__manual__', b.els.aidSel.value);
    check('未知 analysis_id 保留原值', b.els.aid.value === 'an_unknown', b.els.aid.value);
    check('未知 analysis_id 显示手动输入框', b.els.aid.style.display === 'block', b.els.aid.style.display);
  }

  console.log();
  console.log(failures === 0 ? 'ALL PASS' : 'FAILURES: ' + failures);
  process.exit(failures === 0 ? 0 : 1);
})();
