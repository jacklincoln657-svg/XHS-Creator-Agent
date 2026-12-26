/* 5.4 内容方向（direction）贯通行为验证（最小 DOM 模拟）
 *
 * 验收要点（评审确认）：
 *  1. 方向 id **必须来自真实分析结果**，不得用方向名顶替
 *  2. **不得**由后端按主题推断 direction_id
 *  3. **方向可以为空** —— 没有分析上下文时不阻断独立创作
 *  4. URL 带来的方向 id 必须是**真实存在**于本次分析里的（不得凭空注入）
 *  5. 接力参数：analysis_id + current_direction_ids
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SRC = fs.readFileSync(
  path.join(__dirname, '..', '..', 'static', 'js', 'direction_picker.js'),
  'utf8'
);

let failures = 0;
function check(name, cond, extra) {
  if (cond) console.log('OK   ' + name);
  else { failures++; console.log('FAIL ' + name + (extra ? '  -> ' + extra : '')); }
}

function makeEnv({ analysis, fetchFail, search }) {
  const calls = [];
  // 模拟一个支持 querySelector('#dirSel') 的最小 host
  const host = {
    innerHTML: '',
    _sel: null,
    querySelector(selector) {
      if (selector === '#dirSel') return this._sel;
      return null;
    },
  };
  const document = {
    getElementById: (id) => (id === 'dirBox' ? host : null),
    querySelector: () => null,
    createElement: () => ({ className: '', style: {}, textContent: '', appendChild() {} }),
    head: { appendChild() {} },
  };
  const localStorage = {
    _v: {},
    getItem(k) { return this._v[k] === undefined ? null : this._v[k]; },
    setItem(k, v) { this._v[k] = String(v); },
  };
  const window = {
    document, localStorage,
    URLSearchParams: URLSearchParams,
    location: { search: search || '' },
    fetch: function (url) {
      calls.push(String(url));
      if (fetchFail) return Promise.reject(new Error(fetchFail));
      return Promise.resolve({ ok: true, json: () => Promise.resolve(analysis) });
    },
  };
  const sandbox = {
    window, document, localStorage, console, Promise, Array, Object, String, JSON, Number,
    URLSearchParams, encodeURIComponent, Boolean, Error, Date,
  };
  // 模块内用的是**裸 fetch / localStorage / document**，
  // 因此它们必须挂到 sandbox 全局上（而不是只挂在 window 上）。
  sandbox.fetch = window.fetch;
  sandbox.localStorage = localStorage;
  sandbox.document = document;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(SRC, sandbox);
  return { sandbox, host, calls, win: window, DP: window.DirectionPicker, ls: localStorage };
}

const ANALYSIS = {
  analysis_id: 'an_1',
  account_synthesis: {
    content_directions: [
      { direction_id: 'dir_a', name: '方向甲', topic: 't' },
      { direction_id: 'dir_b', name: '方向乙', topic: 't' },
      { direction_id: 'dir_c', name: '方向丙', topic: 't' },
    ],
  },
};

(async function run() {
  // ---------- 场景 1：只取有真实 id 的方向 ----------
  {
    const b = makeEnv({
      analysis: {
        account_synthesis: {
          content_directions: [
            { direction_id: 'dir_a', name: '甲' },
            { name: '没有 id 的方向' },          // ← 必须被排除
            { direction_id: '', name: '空 id' }, // ← 必须被排除
          ],
        },
      },
    });
    const dirs = b.DP.extractDirections({
      account_synthesis: {
        content_directions: [{ direction_id: 'dir_a', name: '甲' }, { name: '无id' }],
      },
    });
    check('只保留有真实 direction_id 的方向', dirs.length === 1 && dirs[0].direction_id === 'dir_a', JSON.stringify(dirs));
    check('方向名只作显示，不作 id', dirs[0].name === '甲' && dirs[0].direction_id !== '甲');
  }

  // ---------- 场景 2：没有 id 的方向绝不进入传递 ----------
  {
    const b = makeEnv({
      analysis: { account_synthesis: { content_directions: [{ name: '只有名字' }] } },
    });
    const dirs = b.DP.extractDirections({ account_synthesis: { content_directions: [{ name: '只有名字' }] } });
    check('无 direction_id 的方向被排除', dirs.length === 0, JSON.stringify(dirs));
    check('不得用方向名顶替 id', !dirs.some((d) => d.direction_id === '只有名字'));
  }

  // ---------- 场景 3：拉取方向（已有只读接口） ----------
  {
    const b = makeEnv({ analysis: ANALYSIS });
    const res = await b.DP.fetchDirections('an_1');
    check('使用已有只读接口', b.calls[0] === '/api/module-b-analysis/runs/an_1', b.calls[0]);
    check('拉到 3 个方向', res.ok && res.directions.length === 3, JSON.stringify(res));
    check('方向 id 正确', res.directions[0].direction_id === 'dir_a');
  }

  // ---------- 场景 4：未指定分析 → 不请求，返回空 ----------
  {
    const b = makeEnv({ analysis: ANALYSIS });
    const res = await b.DP.fetchDirections('');
    check('未指定分析 → 不发请求', b.calls.length === 0, String(b.calls.length));
    check('未指定分析 → 返回空方向', !res.ok && res.directions.length === 0);
  }

  // ---------- 场景 5：读取失败 → 显式失败，不谎称空 ----------
  {
    const b = makeEnv({ analysis: ANALYSIS, fetchFail: 'network down' });
    const res = await b.DP.fetchDirections('an_1');
    check('读取失败 → ok=false', res.ok === false);
    check('读取失败 → 带错误信息', !!res.error, JSON.stringify(res));
  }

  // ---------- 场景 6：URL 参数解析 ----------
  {
    const b = makeEnv({ analysis: ANALYSIS, search: '?analysis_id=an_1&current_direction_ids=dir_a,dir_b' });
    check('解析 analysis_id', b.DP.parseAnalysisIdFromQuery(b.win.location.search) === 'an_1');
    const ids = b.DP.parseDirectionIdsFromQuery(b.win.location.search);
    check('解析方向 id 列表', ids.length === 2 && ids[0] === 'dir_a' && ids[1] === 'dir_b', JSON.stringify(ids));
  }

  // ---------- 场景 7：URL 无方向 → 空（不阻断独立创作） ----------
  {
    const b = makeEnv({ analysis: ANALYSIS, search: '?analysis_id=an_1' });
    const ids = b.DP.parseDirectionIdsFromQuery(b.win.location.search);
    check('无方向参数 → 空列表', Array.isArray(ids) && ids.length === 0, JSON.stringify(ids));
  }

  // ---------- 场景 8：偏好读写保持 enabled / selectedIds ----------
  {
    const b = makeEnv({ analysis: ANALYSIS });
    b.ls.setItem('xhs_creator_memory_prefs', JSON.stringify({
      enabled: true, selectedIds: ['mem_1'], directionIds: ['old_dir'],
    }));
    const saved = b.DP.saveDirectionIds(['dir_a', 'dir_b']);
    check('保存方向时保留 enabled', saved.enabled === true, JSON.stringify(saved));
    check('保存方向时保留 selectedIds', saved.selectedIds.length === 1 && saved.selectedIds[0] === 'mem_1');
    check('保存方向正确', saved.directionIds.length === 2 && saved.directionIds[0] === 'dir_a');
    const read = b.DP.readDirectionIds();
    check('读回方向正确', read.length === 2 && read[1] === 'dir_b', JSON.stringify(read));
  }

  // ---------- 场景 9：空方向被清理 ----------
  {
    const b = makeEnv({ analysis: ANALYSIS });
    const saved = b.DP.saveDirectionIds(['dir_a', '', '  ', 'dir_b']);
    check('空方向项被清理', saved.directionIds.length === 2, JSON.stringify(saved.directionIds));
  }

  // ---------- 场景 10：无方向时渲染提示，不渲染选择器 ----------
  {
    const b = makeEnv({ analysis: ANALYSIS });
    b.DP.renderDirectionPicker(b.host, { directions: [], emptyHint: '没有分析上下文时方向留空 —— 不影响独立创作。' });
    check('无方向 → 显示提示', b.host.innerHTML.indexOf('不影响独立创作') >= 0, b.host.innerHTML);
    check('无方向 → 不渲染 select', b.host.innerHTML.indexOf('<select') < 0, b.host.innerHTML);
  }

  // ---------- 场景 11：有方向时渲染多选，值为真实 id ----------
  {
    const b = makeEnv({ analysis: ANALYSIS });
    let picked = null;
    b.DP.renderDirectionPicker(b.host, {
      directions: [{ direction_id: 'dir_a', name: '甲' }, { direction_id: 'dir_b', name: '乙' }],
      selected: ['dir_a'],
      onChange: (ids) => { picked = ids; },
    });
    check('渲染选择器', b.host.innerHTML.indexOf('<select') >= 0);
    check('option 值是真实 id', b.host.innerHTML.indexOf('value="dir_a"') >= 0, b.host.innerHTML);
    check('option 显示名', b.host.innerHTML.indexOf('甲') >= 0);
    check('已选项被标记', b.host.innerHTML.indexOf('value="dir_a" selected') >= 0, b.host.innerHTML);
    check('说明不做推断', b.host.innerHTML.indexOf('不做推断') >= 0, b.host.innerHTML);
  }

  console.log();
  console.log(failures === 0 ? 'ALL PASS' : 'FAILURES: ' + failures);
  process.exit(failures === 0 ? 0 : 1);
})();
