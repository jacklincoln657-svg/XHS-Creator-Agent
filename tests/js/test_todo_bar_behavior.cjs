/* 5.3 首页待办提示行为验证（最小 DOM 模拟）
 *
 * 验收要点（评审已确认）：
 *  1. 四类待办**独立**，不混成「待处理」
 *  2. **读取失败 ≠ 数量为 0** → 显示「暂不可获取」
 *  3. **Module B 待办不得归属到 YAML 账号名下**
 *  4. **无事项时首页不出现空的待办模块**
 *  5. 轻量：每类一行 + 一个入口，不是仪表盘
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SRC = fs.readFileSync(
  path.join(__dirname, '..', '..', 'static', 'js', 'todo_bar.js'),
  'utf8'
);

let failures = 0;
function check(name, cond, extra) {
  if (cond) console.log('OK   ' + name);
  else { failures++; console.log('FAIL ' + name + (extra ? '  -> ' + extra : '')); }
}

function makeEnv({ routes, accountId }) {
  const host = { innerHTML: '' };
  const document = {
    getElementById: (id) => (id === 'todoBar' ? host : null),
  };
  const calls = [];
  const fetchImpl = (url) => {
    calls.push(url);
    const key = Object.keys(routes).find((k) => String(url).indexOf(k) === 0);
    if (!key) return Promise.reject(new Error('unexpected ' + url));
    const r = routes[key];
    if (r.fail) return Promise.reject(new Error(r.fail));
    return Promise.resolve({ ok: true, json: () => Promise.resolve(r.data) });
  };
  const window = {
    document,
    fetch: fetchImpl,
    localStorage: {
      getItem: () => accountId || '',
      setItem: () => {},
    },
    AccountContext: { getAccountId: () => accountId || '' },
  };
  const sandbox = {
    window, document, fetch: fetchImpl, console, Promise, Array, Object, String, JSON, Number, encodeURIComponent,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(SRC, sandbox);
  return { sandbox, host, calls, TodoBar: window.TodoBar };
}

const OK_ROUTES = {
  '/api/creator-memory/entries': { data: { bound: true, count: 0, entries: [] } },
  '/api/module-b-experiments': { data: { experiments: [] } },
  '/api/own-account/datasets': { data: { datasets: [] } },
};

(async function run() {
  // ---------- 场景 1：全部为 0 → 首页不显示待办模块 ----------
  {
    const b = makeEnv({ routes: OK_ROUTES, accountId: 'a1' });
    await b.TodoBar.load('todoBar');
    check('无事项时待办模块为空', b.host.innerHTML === '', b.host.innerHTML.slice(0, 80));
    check('确实发起了聚合请求', b.calls.length >= 3, String(b.calls.length));
  }

  // ---------- 场景 2：四类独立计数 ----------
  {
    const b = makeEnv({
      accountId: 'a1',
      routes: {
        '/api/creator-memory/entries': { data: { bound: true, count: 3, entries: [] } },
        '/api/module-b-experiments': {
          data: {
            experiments: [
              { status: 'in_progress' }, { status: 'in_progress' },
              { status: 'evaluated' }, { status: 'proposed' },
            ],
          },
        },
        '/api/own-account/datasets': {
          data: { datasets: [{ orphan_count: 2 }, { orphan_count: 0 }, { orphan_count: 1 }] },
        },
      },
    });
    await b.TodoBar.load('todoBar');
    const h = b.host.innerHTML;
    check('有事项时显示待办模块', h.length > 0);
    check('待审核经验 = 3', h.indexOf('待审核经验') >= 0 && h.indexOf('>3<') >= 0, h.slice(0, 200));
    check('需复核经验独立成行', h.indexOf('需复核经验') >= 0);
    check('待评估实验 = 2（只数 in_progress）', h.indexOf('待评估实验') >= 0 && h.indexOf('>2<') >= 0, h.slice(0, 300));
    check('待处理导入 = 3（orphan 求和）', h.indexOf('待处理导入') >= 0 && h.indexOf('>3<') >= 0, h.slice(0, 400));
    check('四类名称互不混同', h.indexOf('待处理经验') < 0 && h.indexOf('待办') < 0);
    check('有事项时给出入口链接', h.indexOf('去处理') >= 0);
    check('经验类请求带 account_id', b.calls.some((u) => u.indexOf('account_id=a1') >= 0), b.calls.join(' | '));
  }

  // ---------- 场景 3：读取失败 ≠ 0 ----------
  {
    const b = makeEnv({
      accountId: 'a1',
      routes: {
        '/api/creator-memory/entries': { fail: 'network down' },
        '/api/module-b-experiments': { data: { experiments: [{ status: 'in_progress' }] } },
        '/api/own-account/datasets': { data: { datasets: [] } },
      },
    });
    await b.TodoBar.load('todoBar');
    const h = b.host.innerHTML;
    check('读取失败显示暂不可获取', h.indexOf('暂不可获取') >= 0, h.slice(0, 200));
    // 失败的那两行不能出现数字；其他行出现 0 是合法的
    const candRow = (h.match(/<div class="todo-row">[\s\S]*?待审核经验[\s\S]*?<\/div>/) || [''])[0];
    check('失败项不显示数字 0', !/todo-n[^>]*>0</.test(candRow), candRow);
    check('其他项仍正常显示', h.indexOf('待评估实验') >= 0 && h.indexOf('>1<') >= 0, h.slice(0, 300));
  }

  // ---------- 场景 4：全部失败 → 仍显示「暂不可获取」，不静默隐藏 ----------
  {
    const b = makeEnv({
      accountId: 'a1',
      routes: {
        '/api/creator-memory/entries': { fail: 'x' },
        '/api/module-b-experiments': { fail: 'x' },
        '/api/own-account/datasets': { fail: 'x' },
      },
    });
    await b.TodoBar.load('todoBar');
    const h = b.host.innerHTML;
    check('全失败时显示暂不可获取而非空白', h.indexOf('暂不可获取') >= 0, h.slice(0, 200));
    check('全失败时不谎报 0', !/todo-n[^>]*>0</.test(h));
  }

  // ---------- 场景 5：Module B 待办不带账号归属 ----------
  {
    const b = makeEnv({
      accountId: 'a1',
      routes: {
        '/api/creator-memory/entries': { data: { bound: true, count: 0, entries: [] } },
        '/api/module-b-experiments': { data: { experiments: [{ status: 'in_progress' }] } },
        '/api/own-account/datasets': { data: { datasets: [{ orphan_count: 1 }] } },
      },
    });
    await b.TodoBar.load('todoBar');
    const expCall = b.calls.find((u) => u.indexOf('/api/module-b-experiments') === 0);
    const dsCall = b.calls.find((u) => u.indexOf('/api/own-account/datasets') === 0);
    check('实验待办请求不带 account_id', !expCall || expCall.indexOf('account_id') < 0, expCall);
    check('导入待办请求不带 account_id', !dsCall || dsCall.indexOf('account_id') < 0, dsCall);
    check('导入待办只请求列表一次', b.calls.filter((u) => u.indexOf('/api/own-account/datasets?') === 0).length === 1,
      b.calls.filter((u) => u.indexOf('/api/own-account/datasets?') === 0).length);
  }

  // ---------- 场景 6：账号未绑定 → 经验待办为 0 且注明，不算失败 ----------
  {
    const b = makeEnv({
      accountId: 'a1',
      routes: {
        '/api/creator-memory/entries': { data: { bound: false, count: 0, entries: [] } },
        '/api/module-b-experiments': { data: { experiments: [{ status: 'in_progress' }] } },
        '/api/own-account/datasets': { data: { datasets: [] } },
      },
    });
    await b.TodoBar.load('todoBar');
    const h = b.host.innerHTML;
    check('未绑定不算读取失败', h.indexOf('暂不可获取') < 0, h.slice(0, 200));
    check('未绑定时注明账号未绑定', h.indexOf('账号未绑定') >= 0, h.slice(0, 300));
  }

  console.log();
  console.log(failures === 0 ? 'ALL PASS' : 'FAILURES: ' + failures);
  process.exit(failures === 0 ? 0 : 1);
})();
