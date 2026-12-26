/* 5.3 实验卡片「生成经验候选」行为验证（最小 DOM 模拟）
 *
 * 验收要点（评审已确认）：
 *  1. 初始加载识别已有候选 → 按钮显示「已生成」
 *  2. 点击后**立即**置灰，防连续提交
 *  3. 失败/超时 → **重新检查**是否已生成，避免服务端已写入而前端重复提交
 *  4. 无法全局识别时，**只能声称会话内防重**，不得宣称刷新后仍防重
 *  5. 候选归属由后端追溯；前端不传 owner_account_key
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SRC = fs.readFileSync(
  path.join(__dirname, '..', '..', 'static', 'module_b_experiment.html'),
  'utf8'
);

// 取出内联脚本里 5.3 相关的函数（按标记切分）
function extract(marker, endMarker) {
  const i = SRC.indexOf(marker);
  if (i < 0) throw new Error('marker not found: ' + marker);
  const j = SRC.indexOf(endMarker, i);
  if (j < 0) throw new Error('endMarker not found: ' + endMarker);
  return SRC.slice(i, j);
}

const CAND_BLOCK = extract(
  '// --- Stage 5.3：实验卡片「生成经验候选」（原地动作）---',
  "$('genBtn').onclick=async()=>{"
);

let failures = 0;
function check(name, cond, extra) {
  if (cond) console.log('OK   ' + name);
  else { failures++; console.log('FAIL ' + name + (extra ? '  -> ' + extra : '')); }
}

/** 极简 DOM：只实现 5.3 用到的部分 */
function makeEnv({ entriesRes, postRes, postThrows, bound }) {
  const els = {};
  const doc = {
    getElementById: (id) => els[id] || null,
    querySelectorAll: () => [],
  };
  const calls = { entries: [], post: [] };
  const fetchImpl = (url, opts) => {
    if (String(url).indexOf('/api/creator-memory/entries') === 0) {
      calls.entries.push(url);
      if (entriesRes.fail) return Promise.reject(new Error(entriesRes.fail));
      return Promise.resolve({ ok: true, json: () => Promise.resolve(entriesRes.data) });
    }
    if (String(url).indexOf('/api/creator-memory/candidates/from-experiment') === 0) {
      calls.post.push(JSON.parse((opts && opts.body) || '{}'));
      if (postThrows) return Promise.reject(new Error(postThrows));
      if (!postRes.ok) {
        return Promise.resolve({ ok: false, status: 400, json: () => Promise.resolve(postRes.data || { detail: 'rejected' }) });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve(postRes.data) });
    }
    return Promise.reject(new Error('unexpected ' + url));
  };
  const window = {
    document: doc,
    fetch: fetchImpl,
    AccountContext: { getAccountId: () => 'a1', EVENT: 'xhs:account-context-change' },
  };
  const sandbox = {
    window, document: doc, fetch: fetchImpl, console, Promise, Array, Object, String, JSON, Number,
    encodeURIComponent, Math, Boolean, Error, setTimeout,
    $: (id) => els[id] || null,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  // 提供 5.3 块依赖的 esc()
  vm.runInContext('function esc(s){return String(s==null?"":s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");}', sandbox);
  vm.runInContext(CAND_BLOCK, sandbox);
  return { sandbox, els, calls, win: sandbox.window };
}

function mkBtn(els, id, alreadyDone) {
  els['mkc-' + id] = { disabled: false, textContent: '', _alreadyDone: !!alreadyDone };
  els['mkcs-' + id] = { innerHTML: '', textContent: '' };
}

(async function run() {
  const EXP = 'exp_001';

  // ---------- 场景 1：已绑定 + 已有候选 → 首屏显示「已生成」 ----------
  {
    const b = makeEnv({
      bound: true,
      entriesRes: {
        data: {
          bound: true, count: 1,
          entries: [{
            memory_id: 'mem_abc', status: 'candidate',
            sources: [{ source_kind: 'experiment', source_id: EXP }],
          }],
        },
      },
    });
    mkBtn(b.els, EXP);
    await b.sandbox.refreshCandidateState();
    b.sandbox.markExistingCandidates([{ experiment_id: EXP }]);
    const btn = b.els['mkc-' + EXP];
    check('已有候选 → 按钮置灰', btn.disabled === true);
    check('已有候选 → 按钮显示已生成', btn.textContent === '已生成', btn.textContent);
    check('已有候选 → 提示含 memory_id', b.els['mkcs-' + EXP].innerHTML.indexOf('mem_abc') >= 0, b.els['mkcs-' + EXP].innerHTML);
    check('已有候选 → 标记 _alreadyDone', btn._alreadyDone === true);
  }

  // ---------- 场景 2：已绑定 + 无候选 → 按钮可点 ----------
  {
    const b = makeEnv({
      bound: true,
      entriesRes: { data: { bound: true, count: 0, entries: [] } },
    });
    mkBtn(b.els, EXP);
    await b.sandbox.refreshCandidateState();
    b.sandbox.markExistingCandidates([{ experiment_id: EXP }]);
    const btn = b.els['mkc-' + EXP];
    check('无候选 → 按钮可点', btn.disabled === false);
    check('无候选 → 按钮文案为生成经验候选', btn.textContent === '生成经验候选', btn.textContent);
    check('无候选 → 未声明已生成', btn._alreadyDone === false);
    check('全局可识别时不显示会话内防重警告', b.els['mkcs-' + EXP].innerHTML.indexOf('未绑定') < 0);
  }

  // ---------- 场景 3：未绑定 → 明确说明只能会话内防重 ----------
  {
    const b = makeEnv({
      bound: false,
      entriesRes: { data: { bound: false, count: 0, entries: [] } },
    });
    mkBtn(b.els, EXP);
    await b.sandbox.refreshCandidateState();
    b.sandbox.markExistingCandidates([{ experiment_id: EXP }]);
    const tip = b.els['mkcs-' + EXP].innerHTML;
    check('未绑定 → 按钮可点', b.els['mkc-' + EXP].disabled === false);
    check('未绑定 → 明确说明只能会话内防重', tip.indexOf('未绑定') >= 0 && tip.indexOf('刷新') >= 0, tip);
    check('未绑定 → 不谎称全局防重', tip.indexOf('刷新页面后仍') < 0, tip);
  }

  // ---------- 场景 4：点击后立即置灰 + 成功 ----------
  {
    const b = makeEnv({
      bound: true,
      entriesRes: { data: { bound: true, count: 0, entries: [] } },
      postRes: { ok: true, data: { ok: true, memory_id: 'mem_new' } },
    });
    mkBtn(b.els, EXP);
    await b.sandbox.refreshCandidateState();
    const btn = b.els['mkc-' + EXP];
    const p = b.sandbox.makeCandidate(EXP, btn);
    check('点击后立即置灰（同步生效）', btn.disabled === true);
    check('点击后立即改文案为生成中', btn.textContent === '生成中…', btn.textContent);
    await p;
    check('成功后写回 memory_id', b.calls.post.length === 1 && b.calls.post[0].experiment_id === EXP);
    check('成功后不发 owner_account_key', JSON.stringify(b.calls.post[0]).indexOf('owner_account_key') < 0, JSON.stringify(b.calls.post[0]));
    check('成功后按钮显示已生成', btn.textContent === '已生成', btn.textContent);
  }

  // ---------- 场景 5：连续点击只发一次请求 ----------
  {
    const b = makeEnv({
      bound: true,
      entriesRes: { data: { bound: true, count: 0, entries: [] } },
      postRes: { ok: true, data: { ok: true, memory_id: 'mem_new' } },
    });
    mkBtn(b.els, EXP);
    await b.sandbox.refreshCandidateState();
    const btn = b.els['mkc-' + EXP];
    await Promise.all([
      b.sandbox.makeCandidate(EXP, btn),
      b.sandbox.makeCandidate(EXP, btn),
      b.sandbox.makeCandidate(EXP, btn),
    ]);
    check('连续点击只提交一次', b.calls.post.length === 1, String(b.calls.post.length));
  }

  // ---------- 场景 6：失败 → 重新检查，发现已生成（服务端已写入）----------
  {
    let entryCalls = 0;
    const b = makeEnv({
      bound: true,
      entriesRes: {
        data: {
          bound: true, count: 1,
          entries: [{ memory_id: 'mem_late', status: 'candidate', sources: [{ source_kind: 'experiment', source_id: EXP }] }],
        },
      },
      postRes: { ok: false, data: { detail: '客户端超时' } },
    });
    const origFetch = b.sandbox.fetch;
    b.sandbox.fetch = (u, o) => {
      if (String(u).indexOf('/api/creator-memory/entries') === 0) entryCalls++;
      return origFetch(u, o);
    };
    b.win.fetch = b.sandbox.fetch;
    mkBtn(b.els, EXP);
    await b.sandbox.refreshCandidateState();
    const btn = b.els['mkc-' + EXP];
    await b.sandbox.makeCandidate(EXP, btn);
    check('失败后重新检查了候选列表', entryCalls >= 2, String(entryCalls));
    check('失败但服务端已写入 → 识别为已生成', btn.textContent === '已生成', btn.textContent);
    check('失败但服务端已写入 → 不再提示错误', b.els['mkcs-' + EXP].innerHTML.indexOf('超时') < 0, b.els['mkcs-' + EXP].innerHTML);
  }

  // ---------- 场景 7：失败且确实未生成 → 可重试 ----------
  {
    const b = makeEnv({
      bound: true,
      entriesRes: { data: { bound: true, count: 0, entries: [] } },
      postRes: { ok: false, data: { detail: '数据质量不足' } },
    });
    mkBtn(b.els, EXP);
    await b.sandbox.refreshCandidateState();
    const btn = b.els['mkc-' + EXP];
    await b.sandbox.makeCandidate(EXP, btn);
    check('确实失败 → 按钮恢复可点', btn.disabled === false);
    check('确实失败 → 文案恢复', btn.textContent === '生成经验候选', btn.textContent);
    check('确实失败 → 展示失败原因', b.els['mkcs-' + EXP].innerHTML.indexOf('数据质量不足') >= 0, b.els['mkcs-' + EXP].innerHTML);
  }

  // ---------- 场景 8：网络异常（超时）→ 重新检查 ----------
  {
    const b = makeEnv({
      bound: true,
      entriesRes: { data: { bound: true, count: 0, entries: [] } },
      postThrows: 'timeout',
    });
    mkBtn(b.els, EXP);
    await b.sandbox.refreshCandidateState();
    const btn = b.els['mkc-' + EXP];
    await b.sandbox.makeCandidate(EXP, btn);
    check('网络异常后重新检查候选列表', b.calls.entries.length >= 2, String(b.calls.entries.length));
    check('网络异常且未生成 → 按钮恢复可点', btn.disabled === false);
    check('网络异常 → 提示可重试', b.els['mkcs-' + EXP].innerHTML.indexOf('请求失败') >= 0, b.els['mkcs-' + EXP].innerHTML);
  }

  // ---------- 场景 9：未绑定时不传 account_id（避免误拒）----------
  {
    const b = makeEnv({
      bound: false,
      entriesRes: { data: { bound: false, count: 0, entries: [] } },
      postRes: { ok: true, data: { ok: true, memory_id: 'mem_x' } },
    });
    mkBtn(b.els, EXP);
    await b.sandbox.refreshCandidateState();
    await b.sandbox.makeCandidate(EXP, b.els['mkc-' + EXP]);
    check('未绑定 → 不传 account_id', b.calls.post.length === 1 && b.calls.post[0].account_id === undefined, JSON.stringify(b.calls.post[0]));
  }

  // ---------- 场景 10：已绑定时传 account_id ----------
  {
    const b = makeEnv({
      bound: true,
      entriesRes: { data: { bound: true, count: 0, entries: [] } },
      postRes: { ok: true, data: { ok: true, memory_id: 'mem_y' } },
    });
    mkBtn(b.els, EXP);
    await b.sandbox.refreshCandidateState();
    await b.sandbox.makeCandidate(EXP, b.els['mkc-' + EXP]);
    check('已绑定 → 传 account_id', b.calls.post.length === 1 && b.calls.post[0].account_id === 'a1', JSON.stringify(b.calls.post[0]));
  }

  console.log();
  console.log(failures === 0 ? 'ALL PASS' : 'FAILURES: ' + failures);
  process.exit(failures === 0 ? 0 : 1);
})();
