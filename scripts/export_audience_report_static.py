"""Export one audience-report markdown to a readable offline HTML (showcase)."""
from __future__ import annotations

import html
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_MD = ROOT / "data/raw/own_account/audience_report/ds_8fcfaec22e254120.md"
OUT_DIR = ROOT / "docs/examples/audience-report"
OUT_HTML = OUT_DIR / "index.html"
OUT_MD = OUT_DIR / "sample-report.md"


def md_inline(s: str) -> str:
    s = html.escape(s)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(
        r"(https?://[^\s<]+)",
        r'<a href="\1" target="_blank" rel="noopener">\1</a>',
        s,
    )
    return s


H2_IDS = {
    "一、受众整体画像": "s1",
    "二、账号现有内容的反馈特征": "s2",
    "三、对后续内容创作的启示": "s3",
    "分析范围": "s-scope",
    "四、受众特征": "s4",
    "五、兴趣倾向": "s5",
    "六、共鸣点": "s6",
    "七、厌恶与反感点": "s7",
    "八、潜在内容需求": "s8",
    "九、分析局限性": "s-limit",
    "逐篇观察": "s-notes",
}


def md_to_html(md: str) -> str:
    lines = md.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    in_ul = False
    in_ol = False
    para: list[str] = []

    def flush_para() -> None:
        nonlocal para
        if para:
            out.append("<p>" + md_inline(" ".join(para)) + "</p>")
            para = []

    def close_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            # Keep open lists across blank lines so "1. …\\n\\n2. …" stays one <ol>.
            flush_para()
            continue
        if line.startswith("# "):
            flush_para()
            close_lists()
            out.append(f"<h1>{md_inline(line[2:].strip())}</h1>")
            continue
        if line.startswith("## "):
            flush_para()
            close_lists()
            title = line[3:].strip()
            hid = H2_IDS.get(title)
            attrs = f' id="{hid}"' if hid else ""
            out.append(f"<h2{attrs}>{md_inline(title)}</h2>")
            continue
        if line.startswith("### "):
            flush_para()
            close_lists()
            out.append(f"<h3>{md_inline(line[4:].strip())}</h3>")
            continue
        if line.startswith("> "):
            flush_para()
            close_lists()
            out.append(f"<blockquote>{md_inline(line[2:].strip())}</blockquote>")
            continue
        m = re.match(r"^(\d+)\.\s+(.*)$", line)
        if m:
            flush_para()
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append("<ol>")
                in_ol = True
            out.append(f"<li>{md_inline(m.group(2))}</li>")
            continue
        if line.lstrip().startswith("- ") and line.startswith(" "):
            # nested bullet under current list item
            flush_para()
            text = line.lstrip()[2:].strip()
            if out and out[-1].startswith("<li>"):
                out[-1] = out[-1][:-5] + "<br>· " + md_inline(text) + "</li>"
            continue
        if line.startswith("- "):
            flush_para()
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(f"<li>{md_inline(line[2:].strip())}</li>")
            continue
        if (in_ul or in_ol) and line.startswith("  "):
            if out and out[-1].startswith("<li>"):
                out[-1] = out[-1][:-5] + "<br>" + md_inline(line.strip()) + "</li>"
            continue
        close_lists()
        para.append(line.strip())

    flush_para()
    close_lists()
    return "\n".join(out)


TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>谈亦默 · 账号受众反馈分析报告（示例）</title>
  <meta name="description" content="小红书内容助手 · 受众报告静态示例（离线可打开，无需后端）" />
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Nunito:wght@500;600;700;800&display=swap" rel="stylesheet" />
  <style>
    /* 与 docs/examples/insight-report 同一套视觉语言（配色 / 字体 / 目录栏 / 头版） */
    :root {{
      --cat-cream:#FFF9F0; --cat-butter:#FFF1D6; --cat-milk:#FFFDF8;
      --cat-panel:#FBF1DF;
      --cat-peach:#FFE2C4; --cat-ginger:#E8893A; --cat-ginger-deep:#D4722A;
      --cat-ink:#3B2A1C; --cat-ink-soft:#6B5344;
      --cat-line:#F0DCC0; --cat-shadow:rgba(212,114,42,.12);
      --cat-accent:#8A4A16; --cat-ginger-text:#8A4A16;
      --font:"Nunito","PingFang SC","Microsoft YaHei","Segoe UI",sans-serif;
      --fs-page:1.05rem; --fs-label:.78rem; --fs-part:1.18rem;
      --fs-section:1.44rem; --fs-theme:1.06rem; --fs-body:.97rem; --fs-meta:.78rem;
      --measure:54rem;
      --toc-w:clamp(160px, 16vw, 224px);
      --toc-gap:40px;
    }}
    *,*::before,*::after {{ box-sizing: border-box; }}
    body {{
      margin: 0; font-family: var(--font); color: var(--cat-ink);
      background:
        radial-gradient(1200px 600px at 10% -10%, #FFE8C8 0%, transparent 55%),
        radial-gradient(900px 500px at 100% 0%, #FFF6E8 0%, transparent 50%),
        var(--cat-cream);
    }}
    a {{ color: var(--cat-accent); }}
    .insight-report-page {{
      display: grid;
      grid-template-columns: var(--toc-w) minmax(0, 1fr);
      column-gap: var(--toc-gap);
      align-items: start;
      padding: 0 26px 60px 20px;
    }}
    .insight-report-topbar {{
      grid-column: 2; grid-row: 1;
      display: flex; align-items: center; justify-content: space-between; gap: 12px;
      padding: 14px 0; border-bottom: 1px solid var(--cat-line);
    }}
    .insight-report-brand {{
      margin: 0; font-size: var(--fs-page); font-weight: 800;
      color: var(--cat-ink-soft); letter-spacing: .04em;
    }}
    .insight-hint {{ font-size: .8rem; font-weight: 600; color: var(--cat-ink-soft); }}
    .insight-toc {{
      grid-column: 1; grid-row: 1 / span 2;
      position: sticky; top: 0; align-self: start;
      max-height: 100vh; overflow-y: auto;
      padding: 20px 4px 26px 4px;
      scrollbar-width: thin;
    }}
    .insight-toc-subject {{
      font-size: .9rem; font-weight: 800; line-height: 1.4; color: var(--cat-ink);
      margin-bottom: 10px; padding-bottom: 10px; border-bottom: 1px solid var(--cat-line);
    }}
    .insight-toc-title {{
      font-size: var(--fs-label); font-weight: 800; letter-spacing: .08em;
      color: var(--cat-ink-soft); margin-bottom: 12px;
    }}
    .insight-toc ol {{ margin: 0; padding-left: 0; list-style: none; }}
    .insight-toc li {{ font-size: .84rem; line-height: 1.4; font-weight: 700; margin-bottom: 2px; }}
    .insight-toc a {{
      text-decoration: none; color: var(--cat-ink-soft); display: block;
      padding: 5px 8px; border-radius: 7px;
      transition: background .12s ease, color .12s ease;
    }}
    .insight-toc a:hover {{ color: var(--cat-ink); background: var(--cat-butter); }}
    .insight-report-main {{
      grid-column: 2; grid-row: 2;
      max-width: 1120px; min-width: 0; padding: 26px 0 0;
    }}
    .insight-report-header {{
      padding: 6px 0 10px; margin-bottom: 26px;
      border-bottom: 1.5px solid var(--cat-line);
      max-width: min(100%, var(--measure));
    }}
    .insight-report-subject {{
      font-size: 1.6rem; font-weight: 800; line-height: 1.35; color: var(--cat-ink);
      margin: 0 0 10px; letter-spacing: -.01em;
    }}
    .insight-report-opening {{
      font-size: var(--fs-body); line-height: 1.75; font-weight: 500;
      color: var(--cat-ink-soft); margin: 0 0 14px;
    }}
    .insight-report-summary {{
      font-size: 1.02rem; line-height: 1.8; font-weight: 600; color: var(--cat-ink);
      background: transparent; padding: 12px 0 16px 14px; margin: 0 0 14px;
      border-left: 3px solid var(--cat-accent);
    }}
    .insight-summary-label {{
      display: block; font-size: var(--fs-label); font-weight: 800; letter-spacing: .08em;
      color: var(--cat-ginger-text); margin-bottom: 6px;
    }}
    .insight-corpus-line {{
      display: flex; gap: 6px; flex-wrap: wrap; align-items: center; margin-top: 14px;
    }}
    .insight-chip {{
      font-size: var(--fs-meta); font-weight: 700; padding: 3px 9px; border-radius: 999px;
      background: var(--cat-butter); color: var(--cat-ink); border: 1px solid var(--cat-line);
    }}
    .audience-body {{ max-width: min(100%, var(--measure)); }}
    .audience-body h2 {{
      display: flex; align-items: baseline; gap: 12px;
      font-size: var(--fs-section); font-weight: 800; color: var(--cat-ink);
      line-height: 1.3; margin: 34px 0 12px; scroll-margin-top: 24px;
      padding: 0 0 0 18px; border-left: 2px solid var(--cat-line);
    }}
    .audience-body h2:first-child {{ margin-top: 0; }}
    .audience-body h3 {{
      margin: 18px 0 8px; font-size: var(--fs-theme); font-weight: 800; color: var(--cat-ink);
    }}
    .audience-body p {{
      margin: 0 0 14px; font-size: var(--fs-body); line-height: 1.75;
      font-weight: 500; color: var(--cat-ink);
    }}
    .audience-body li {{
      margin: 0 0 10px; font-size: var(--fs-body); line-height: 1.75;
      font-weight: 500; color: var(--cat-ink);
    }}
    .audience-body ul, .audience-body ol {{ padding-left: 1.3em; margin: 0 0 16px; }}
    .audience-body blockquote {{
      margin: 12px 0 16px; padding: 10px 0 10px 14px;
      background: transparent; border-left: 3px solid var(--cat-accent);
      color: var(--cat-ink-soft); font-size: var(--fs-body); line-height: 1.75;
    }}
    .audience-body code {{
      background: var(--cat-butter); padding: 1px 6px; border-radius: 6px; font-size: 0.88em;
    }}
    .audience-part {{
      display: flex; align-items: center; justify-content: space-between; gap: 10px;
      padding-bottom: 10px; margin: 28px 0 14px; border-bottom: 1px solid var(--cat-line);
      max-width: min(100%, var(--measure));
    }}
    .audience-part-title {{
      margin: 0; font-size: var(--fs-part); font-weight: 800; color: var(--cat-ink);
    }}
    @media (max-width: 860px) {{
      .insight-report-page {{
        grid-template-columns: minmax(0, 1fr); column-gap: 0; padding: 0 16px 48px;
      }}
      .insight-toc {{ display: none; }}
      .insight-report-topbar, .insight-report-main {{ grid-column: 1; }}
      .insight-report-main {{ padding-top: 18px; }}
    }}
  </style>
</head>
<body>
  <div class="insight-report-page">
    <aside class="insight-toc" aria-label="阅读目录">
      <div class="insight-toc-subject">谈亦默 · 账号受众反馈</div>
      <div class="insight-toc-title">阅读目录</div>
      <ol>
        <li><a href="#report-overview">头版</a></li>
        <li><a href="#s1">一、受众整体画像</a></li>
        <li><a href="#s2">二、反馈特征</a></li>
        <li><a href="#s3">三、创作启示</a></li>
        <li><a href="#s-scope">分析范围</a></li>
        <li><a href="#s4">四、受众特征</a></li>
        <li><a href="#s5">五、兴趣倾向</a></li>
        <li><a href="#s6">六、共鸣点</a></li>
        <li><a href="#s7">七、厌恶与反感点</a></li>
        <li><a href="#s8">八、潜在内容需求</a></li>
        <li><a href="#s-limit">九、分析局限性</a></li>
        <li><a href="#s-notes">逐篇观察</a></li>
      </ol>
    </aside>
    <div class="insight-report-topbar">
      <p class="insight-report-brand">受众报告示例</p>
      <span class="insight-hint">只读 · 离线快照</span>
    </div>
    <div class="insight-report-main">
      <header class="insight-report-header" id="report-overview">
        <h1 class="insight-report-subject">{title}</h1>
        <p class="insight-report-opening">{opening}</p>
        <div class="insight-report-summary">
          <span class="insight-summary-label">样本说明</span>
          {disclaimer}
        </div>
        <div class="insight-corpus-line">
          <span class="insight-chip">账号：谈亦默</span>
          <span class="insight-chip">外部公开账号</span>
          <span class="insight-chip">10 篇作品</span>
          <span class="insight-chip">420 条读者评论</span>
        </div>
      </header>
      <div class="audience-part">
        <p class="audience-part-title">报告正文</p>
      </div>
      <article class="audience-body">
{body}
      </article>
    </div>
  </div>
</body>
</html>
"""


def split_header(body: str) -> tuple[str, str, str, str]:
    """Pull h1 + first blockquote into insight-style header; leave the rest as body."""
    title = "账号受众反馈分析报告"
    disclaimer = ""
    opening = "基于公开账号评论区样本，整理读者反馈倾向、内容互动特征与后续创作启示。"
    rest = body

    m_h1 = re.match(r"^<h1>(.*?)</h1>\s*", rest, flags=re.S)
    if m_h1:
        title = re.sub(r"<[^>]+>", "", m_h1.group(1)).strip() or title
        rest = rest[m_h1.end() :]

    m_bq = re.match(r"^<blockquote>(.*?)</blockquote>\s*", rest, flags=re.S)
    if m_bq:
        disclaimer = m_bq.group(1).strip()
        rest = rest[m_bq.end() :]

    return title, opening, disclaimer, rest.strip()


def main() -> None:
    md = SRC_MD.read_text(encoding="utf-8")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_MD.write_text(md, encoding="utf-8")
    raw_body = md_to_html(md)
    title, opening, disclaimer, body = split_header(raw_body)
    OUT_HTML.write_text(
        TEMPLATE.format(
            title=html.escape(title),
            opening=html.escape(opening),
            disclaimer=disclaimer,
            body=body,
        ),
        encoding="utf-8",
    )
    print("wrote", OUT_HTML)
    print("wrote", OUT_MD)


if __name__ == "__main__":
    main()
