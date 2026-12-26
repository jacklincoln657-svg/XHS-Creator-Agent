/**
 * 把一份 research-report 视图 JSON 打成可离线打开的静态 HTML 示例页。
 *
 * 用法（仓库根目录）:
 *   node scripts/export_insight_report_static.mjs \
 *     docs/examples/insight-report/sample-report.json \
 *     docs/examples/insight-report/index.html
 *
 * ⚠️ 只读：不请求后端、不改研究结果。
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, '..');

const inPath = path.resolve(process.argv[2] || 'docs/examples/insight-report/sample-report.json');
const outPath = path.resolve(process.argv[3] || 'docs/examples/insight-report/index.html');

const viewMod = await import(
  pathToFileURL(path.join(root, 'static/js/insight_report_layer_view.js')).href
);
const pageHtml = fs.readFileSync(path.join(root, 'static/insight_report.html'), 'utf8');
const styleMatch = pageHtml.match(/<style>([\s\S]*?)<\/style>/);
if (!styleMatch) throw new Error('insight_report.html 缺少 <style> 块');

const view = JSON.parse(fs.readFileSync(inPath, 'utf8'));
const subject = (view.overview && view.overview.subject) || '研究报告示例';
const body = viewMod.buildReportLayerView(view);

const html = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>${escapeHtml(subject)} · 研究报告示例</title>
  <meta name="description" content="小红书内容助手 · 洞察研究报告静态示例（离线可打开，无需后端）" />
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Nunito:wght@500;600;700;800&display=swap" rel="stylesheet" />
  <style>${styleMatch[1]}
    .demo-banner{
      grid-column:1 / -1; margin:12px 0 0; padding:10px 14px; border-radius:10px;
      background:#FFF4E5; border:1px solid var(--cat-line);
      font-size:.84rem; line-height:1.6; font-weight:600; color:var(--cat-ink-soft);
    }
  </style>
</head>
<body>
  <div class="insight-report-page">
    <div class="demo-banner">
      这是一份<strong>静态示例报告</strong>（由真实洞察研究导出）。可直接在 GitHub / 本地浏览器打开，无需启动后端。
      同源数据见同目录 <code>sample-report.json</code>。
    </div>
    <div class="insight-report-topbar">
      <span class="insight-report-brand">研究报告示例</span>
      <div class="insight-report-topbar-actions">
        <button type="button" class="insight-btn insight-btn-export" id="exportOfflineBtn" title="下载本页为离线 HTML 文件">导出离线 HTML</button>
        <span class="insight-hint">只读 · 离线快照</span>
      </div>
    </div>
    <div id="reportRoot">${body}</div>
  </div>
  <script>
    (function () {
      const root = document.getElementById('reportRoot');
      const brand = document.querySelector('.insight-report-brand');
      if (brand && root && root.querySelector('h1') && brand.tagName !== 'SPAN') {
        const span = document.createElement('span');
        span.className = brand.className;
        span.textContent = brand.textContent;
        brand.replaceWith(span);
      }
      const exportOfflineBtn = document.getElementById('exportOfflineBtn');
      if (exportOfflineBtn) {
        exportOfflineBtn.addEventListener('click', () => {
          const subject = ((root.querySelector('.insight-report-subject') || {}).textContent || '研究报告').trim();
          const name = (subject.replace(/[\\\\/:*?"<>|]+/g, '_') || '研究报告').slice(0, 80) + '.html';
          const blob = new Blob(['<!DOCTYPE html>\\n' + document.documentElement.outerHTML], {
            type: 'text/html;charset=utf-8',
          });
          const url = URL.createObjectURL(blob);
          const a = document.createElement('a');
          a.href = url;
          a.download = name;
          document.body.appendChild(a);
          a.click();
          a.remove();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        });
      }
      const links = [...document.querySelectorAll('.insight-toc a')];
      if (!links.length) return;
      const pairs = [];
      for (const a of links) {
        const id = (a.getAttribute('href') || '').replace(/^#/, '');
        const target = id && document.getElementById(id);
        if (target) pairs.push([target, a]);
      }
      if (!pairs.length) return;
      const LINE = 120;
      function update() {
        let current = null;
        for (const [target, a] of pairs) {
          if (target.getBoundingClientRect().top <= LINE) current = a;
        }
        if (!current) current = pairs[0][1];
        for (const a of links) a.classList.toggle('is-active', a === current);
      }
      let ticking = false;
      window.addEventListener('scroll', () => {
        if (!ticking) {
          ticking = true;
          setTimeout(() => { ticking = false; update(); }, 50);
        }
      }, { passive: true });
      update();
    })();
  </script>
</body>
</html>
`;

fs.mkdirSync(path.dirname(outPath), { recursive: true });
fs.writeFileSync(outPath, html, 'utf8');
console.log('wrote', path.relative(root, outPath), 'bytes', Buffer.byteLength(html, 'utf8'));

function escapeHtml(s) {
  return String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}
