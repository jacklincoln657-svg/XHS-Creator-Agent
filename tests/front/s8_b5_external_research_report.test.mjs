/**
 * S8 批次 5 · E1：外部研究「消息写失败 ⇒ 误报研究失败」的修正（前端接线断言）
 *
 * 运行：node --test tests/front/s8_b5_external_research_report.test.mjs
 *
 * ## 背景（2026-12-01 走查 → 2026-12-02 诊断）
 *
 * 走查时前端显示：
 *
 * ```
 * 外部事实研究暂时失败：Internal Server Error。小红书材料仍可用，可继续讨论。
 * ```
 *
 * ⚠️ **但外部研究其实成功了** —— 实测走查 session `0dde35b63a7c40e7`：
 * `external_research_status = budget_exhausted` / `external_fact_block` 存在 /
 * **6 条 `content_findings` 完整落盘**。
 *
 * ⚠️ **真因**：前端 `runExternalResearchAfterSync` 把
 * 「调用外部研究」和「写聊天消息」放在**同一个 try** ⇒
 * ⚠️ 消息写失败（Windows `os.replace` 瞬时占用）⇒ 整个被当成
 * 「外部研究失败」⇒ **误报**。
 *
 * ## 本文件锁住什么
 *
 * 1. 研究调用与消息写入**必须分离**（消息失败不得把成功标成失败）
 * 2. 消息写入失败**必须被吞掉**（只记日志，不得再抛）
 * 3. 研究调用失败 ⇒ 仍要显示"失败"（不得把失败也吞掉）
 * 4. ⚠️ **不得**引入第二套消息通道（复用既有 `appendMsg`）
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(__dirname, '../..');
const HTML = readFileSync(resolve(ROOT, 'static/topic_research.html'), 'utf8');

/** 取出 `runExternalResearchAfterSync` 的函数体。 */
function fnBody() {
  const i = HTML.indexOf('async function runExternalResearchAfterSync');
  assert.ok(i >= 0, '找不到 runExternalResearchAfterSync');
  const body = HTML.slice(i);
  // 函数体到下一个顶层 `  async function ` / `  function ` 为止
  const end = body.search(/\n  (async )?function /);
  return end >= 0 ? body.slice(0, end) : body;
}

/* ── 1. 研究调用与消息写入必须分离 ──────────────────────────────── */

test('🔴 研究调用与消息写入必须在**不同的 try** 里', () => {
  const body = fnBody();
  // ⚠️ 旧写法：整个函数只有一个 try ⇒ 消息失败会把研究成功标成失败
  const tryCount = (body.match(/\btry\s*\{/g) || []).length;
  assert.ok(
    tryCount >= 2,
    `研究调用与消息写入必须分开（当前只有 ${tryCount} 个 try ⇒ 消息失败会误报研究失败）`
  );
});

test('🔴 「研究调用失败」与「消息写入失败」必须走不同路径', () => {
  const body = fnBody();
  // 研究调用失败 ⇒ 显示"失败"文案
  assert.ok(
    /external_research_fail/.test(body),
    '研究失败必须仍有 external_research_fail 消息（不得把失败也吞掉）'
  );
  // 消息写入失败 ⇒ 只记日志
  assert.ok(
    /console\.warn/.test(body),
    '消息写入失败必须只记日志（console.warn）'
  );
});

test('🔴 消息写入必须走安全封装（safeAppend）', () => {
  const body = fnBody();
  assert.ok(/safeAppend/.test(body), '必须有 safeAppend 封装');
  // ⚠️ 封装内部必须自己 try/catch
  const safeIdx = body.indexOf('const safeAppend');
  assert.ok(safeIdx >= 0);
  const safeBody = body.slice(safeIdx, safeIdx + 600);
  assert.ok(/try\s*\{/.test(safeBody), 'safeAppend 内部必须自己 try/catch');
  assert.ok(
    /appendMsg\(text,\s*opts\)/.test(safeBody),
    'safeAppend 必须复用既有 appendMsg（不得引入第二套消息通道）'
  );
});

/* ── 2. 研究成功后不得再进 catch ────────────────────────────────── */

test('🔴 研究调用失败的 catch 必须 return', () => {
  const body = fnBody();
  // ⚠️ **不要**用固定字符窗口（新增代码会把 return 挤出窗口 ⇒ 误报失败）。
  // ⚠️ 也不要抓**第一个** catch（那是 safeAppend 内部的，本就没有 return）
  //    ⇒ 必须定位「研究调用失败」那个 catch（含失败提示文案）。
  const failIdx = body.indexOf('外部事实研究暂时失败');
  assert.ok(failIdx >= 0, '找不到研究调用失败提示');
  const catchIdx = body.lastIndexOf('catch (e) {', failIdx);
  assert.ok(catchIdx >= 0, '找不到研究调用失败的 catch');

  const after = body.slice(catchIdx);
  const braceStart = after.indexOf('{');
  let depth = 0;
  let end = after.length;
  for (let i = braceStart; i < after.length; i++) {
    if (after[i] === '{') depth++;
    else if (after[i] === '}') {
      depth--;
      if (depth === 0) { end = i; break; }
    }
  }
  const catchBody = after.slice(0, end);
  assert.ok(
    /\breturn\b/.test(catchBody),
    '研究调用失败的 catch 必须 return（不得继续往下走再报一次状态）'
  );
});

test('⚠️ 研究成功后仍要显示结果状态（external_research_done）', () => {
  const body = fnBody();
  assert.ok(/external_research_done/.test(body), '成功后必须仍写 external_research_done');
  assert.ok(/externalResearchStatusHint/.test(body), '必须用既有 externalResearchStatusHint');
});

/* ── 3. 不得引入第二套机制 ──────────────────────────────────────── */

test('⚠️ 不得引入第二套消息通道（仍只调 appendMsg）', () => {
  const body = fnBody();
  // ⚠️ 现在只有 **1 处** `appendMsg(` —— 全部消息都走 `safeAppend` 封装
  const appendCalls = (body.match(/appendMsg\(/g) || []).length;
  assert.equal(
    appendCalls,
    1,
    `消息写入必须统一走 safeAppend 封装（当前 appendMsg 直调 ${appendCalls} 处）`
  );
  // ⚠️ safeAppend 的调用点应覆盖三处：开始提示 / 失败提示 / 成功状态
  //    （定义处是 `const safeAppend = async (...)` ⇒ 不匹配 `safeAppend(`）
  const safeCalls = (body.match(/safeAppend\(/g) || []).length;
  assert.ok(safeCalls >= 3, `safeAppend 调用点应 ≥3，实际 ${safeCalls}`);
  assert.ok(
    !/appendMsgToServer|postMessageDirect|sendMessageRaw/.test(body),
    '不得引入第二套消息发送机制'
  );
});
