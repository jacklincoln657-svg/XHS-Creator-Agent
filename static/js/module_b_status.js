/* Module B 面向用户的状态中文映射（单一来源）。
 *
 * 用途：内部英文枚举（run.status / step_status / single_note.status /
 *      claims_coverage 等）不得直接裸露给普通用户。
 *
 * 约定：
 *   - cnStatus(v)     通用状态 → 中文
 *   - cnRunStatus(v)  运行级状态（带 blocked 的专门语义）
 *   - cnStepStatus(v) 分步状态
 *   - cnSingleStatus(v) 单篇状态
 *   - cnClaimKind(v)  结论类型
 *
 * ⚠️ 未知值必须给**中文兜底**，不得回落到原始英文：
 *      返回「未知状态（原始值）」，既不裸露英文，也保留可排查信息。
 *      例：cnStatus('foo') → '未知状态（foo）'
 *      例：cnRunStatus('blocked') → '被门禁拦截'
 */
(function (global) {
  'use strict';

  var RUN_STATUS = {
    running: '分析中',
    completed: '已完成',
    partial: '部分完成',
    failed: '失败',
    blocked: '被门禁拦截',
    succeeded: '已完成',
    queued: '排队中',
    interrupted: '已中断',
  };

  var STEP_STATUS = {
    completed: '完成',
    skipped: '已跳过',
    failed: '失败',
    not_attempted: '未执行',
    blocked: '被门禁拦截',
    partial: '部分完成',
    not_applicable: '不适用',
    passed: '已通过',
    missing: '缺失',
  };

  var SINGLE_STATUS = {
    success: '已完成',
    skipped: '已跳过',
    failed: '失败',
  };

  var CLAIM_KIND = {
    fact: '事实',
    observation: '观察',
    hypothesis: '假设',
  };

  // claims_coverage 是 step_status 的一个特殊 key，需要单独的中文步骤名。
  var STEP_NAME = {
    data_check: '数据校验',
    single_note_comments: '逐篇评论分析',
    content_structure: '内容结构归纳',
    reader_needs: '读者需求提炼',
    cross_work_direction: '跨作品方向归纳',
    cross_work: '跨作品综合',
    experience_candidates: '经验候选',
    metrics_align: '指标对照',
    collect_comments: '采集评论',
    analyze_single: '逐篇分析',
    corpus_gate: '语料门禁',
    claims_coverage: '结论覆盖核验',
  };

  function fallback(v, prefix) {
    var raw = (v === null || v === undefined) ? '' : String(v);
    if (!raw) return prefix + '未记录';
    return prefix + '未知状态（' + raw + '）';
  }

  function pick(map, v, prefix) {
    if (v === null || v === undefined || v === '') return fallback(v, prefix);
    var key = String(v);
    if (Object.prototype.hasOwnProperty.call(map, key)) return map[key];
    return fallback(key, prefix);
  }

  var api = {
    RUN_STATUS: RUN_STATUS,
    STEP_STATUS: STEP_STATUS,
    SINGLE_STATUS: SINGLE_STATUS,
    CLAIM_KIND: CLAIM_KIND,
    STEP_NAME: STEP_NAME,
    cnRunStatus: function (v) { return pick(RUN_STATUS, v, ''); },
    cnStepStatus: function (v) { return pick(STEP_STATUS, v, ''); },
    cnSingleStatus: function (v) { return pick(SINGLE_STATUS, v, ''); },
    cnClaimKind: function (v) { return pick(CLAIM_KIND, v, ''); },
    cnStepName: function (k) {
      if (k === null || k === undefined || k === '') return '未记录';
      var key = String(k);
      if (Object.prototype.hasOwnProperty.call(STEP_NAME, key)) return STEP_NAME[key];
      return key;
    },
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
  global.ModuleBStatus = api;
})(typeof window !== 'undefined' ? window : globalThis);
