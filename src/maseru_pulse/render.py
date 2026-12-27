"""Markdown-to-HTML rendering and print-ready A4 documents (brand: Nkhekhe teal #0A9B7A)."""
from __future__ import annotations

import base64
import html
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

CSS = """
:root{--teal:#0A9B7A;--teal-dark:#07765D;--teal-deep:#054E43;--teal-soft:#E7F5F1;--ink:#0E1B21;--ink-2:#31444D;--muted:#64767F;--line:#DCE5E7;--line-2:#C9D6D9;--soft:#F3F8F7;--soft2:#F8FAFA;--amber:#9A6410;--amber-soft:#FBF2E1;--red:#AE3F2C;--red-soft:#FBEBE7}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{font-family:'Segoe UI Variable Text','Segoe UI',Calibri,Arial,sans-serif;color:var(--ink);font-size:10pt;line-height:1.55;background:#E8EDED;-webkit-font-smoothing:antialiased}
.cover,.page{background:#fff;width:210mm;margin:10mm auto;box-shadow:0 14px 44px -22px rgba(14,27,33,.38)}
.page{padding:16mm 15mm 14mm}
.cover{position:relative;min-height:277mm;display:flex;flex-direction:column;padding:0 0 15mm;overflow:hidden}
.cover .top{position:relative;background:linear-gradient(148deg,#082622 0%,#083A33 48%,#0A5345 100%);color:#EAF6F3;padding:20mm 15mm 16mm}
.cover .top::after{content:"";position:absolute;inset:0;background:radial-gradient(520px 220px at 100% 0%,rgba(10,155,122,.42),transparent 68%);pointer-events:none}
.cover .band{height:5px;background:linear-gradient(90deg,var(--teal),#5BD0B5)}
.cover .logo{width:56mm;display:block;background:#fff;border-radius:3mm;padding:1.6mm 2.4mm}
.cover .tag{margin-top:24mm;font-size:8pt;letter-spacing:.24em;text-transform:uppercase;color:#8FCBBD;font-weight:600}
.cover h1{font-size:33pt;line-height:1.06;font-weight:650;letter-spacing:-.015em;margin:4mm 0 3mm;color:#fff}
.cover h2{font-size:12.6pt;font-weight:400;color:#A9DCCF;margin:0;line-height:1.4;max-width:150mm}
.cover .body{padding:11mm 15mm 0;flex:1}
.meta{width:100%;border-collapse:collapse;font-size:9.2pt}
.meta td{padding:2.4mm 0;border-bottom:1px solid var(--line);vertical-align:top;color:var(--ink-2)}
.meta tr:first-child td{border-top:1px solid var(--line-2)}
.meta td:first-child{width:46mm;color:var(--muted);text-transform:uppercase;font-size:7.4pt;letter-spacing:.1em;padding-top:3.1mm;font-weight:600}
.cover .foot{padding:0 15mm;font-size:7.8pt;color:var(--muted);line-height:1.5}
h2.sec{font-size:14.5pt;font-weight:650;letter-spacing:-.01em;margin:9mm 0 3mm;padding-bottom:2.2mm;border-bottom:2px solid var(--teal);color:var(--ink);break-after:avoid}
h3{font-size:10.8pt;font-weight:650;margin:6mm 0 2mm;color:var(--teal-dark);break-after:avoid}
h4{font-size:9.8pt;font-weight:650;margin:4mm 0 1.5mm;break-after:avoid}
p{margin:0 0 2.8mm}
ul,ol{margin:0 0 3mm;padding-left:5.5mm}
li{margin-bottom:1.3mm}
code{font-family:'Cascadia Mono',Consolas,monospace;font-size:8.4pt;background:var(--soft);padding:.35mm 1.1mm;border-radius:2px;color:var(--teal-deep)}
hr{border:0;border-top:1px solid var(--line);margin:5mm 0}
table.t{width:100%;border-collapse:collapse;font-size:8.3pt;margin:2.4mm 0 4.4mm;line-height:1.4}
table.t th{background:var(--teal-deep);color:#E6F3EF;text-align:left;font-weight:600;padding:1.8mm 2.1mm;font-size:7.3pt;letter-spacing:.06em;text-transform:uppercase;vertical-align:bottom}
table.t th:first-child{border-top-left-radius:1.6mm}
table.t th:last-child{border-top-right-radius:1.6mm}
table.t td{padding:1.55mm 2.1mm;border-bottom:1px solid var(--line);vertical-align:top;color:var(--ink-2)}
table.t tr:nth-child(even) td{background:var(--soft2)}
table.t tr{break-inside:avoid}
table.t .n{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
table.t strong{color:var(--ink)}
.st{display:inline-block;font-size:7.2pt;font-weight:650;letter-spacing:.06em;padding:.35mm 1.6mm;border-radius:1.2mm;white-space:nowrap}
.st.PASS,.st.OK{background:var(--teal-soft);color:var(--teal-dark)}
.st.WARN{background:var(--amber-soft);color:var(--amber)}
.st.FAIL{background:var(--red-soft);color:var(--red)}
pre.flow{font-family:'Cascadia Mono',Consolas,monospace;font-size:7.9pt;line-height:1.45;background:var(--soft);border-left:3px solid var(--teal);border-radius:0 2mm 2mm 0;padding:3mm 3.6mm;margin:2mm 0 4mm;white-space:pre-wrap;break-inside:avoid}
.call{border-left:3px solid var(--teal);background:var(--teal-soft);border-radius:0 2mm 2mm 0;padding:3.2mm 3.8mm;margin:3mm 0 4mm;font-size:9.3pt;color:var(--teal-deep);break-inside:avoid}
.pb{break-before:page;page-break-before:always}
@page{size:A4;margin:16mm 14mm 15mm 14mm}
@media print{
  body{font-size:9.4pt;background:#fff}
  .cover,.page{width:auto;margin:0;box-shadow:none;background:#fff}
  .cover{min-height:auto;display:block;padding:0 0 6mm;break-after:page;page-break-after:always}
  .cover .top{padding:14mm 12mm 12mm;border-radius:0 0 3mm 3mm}
  .cover .tag{margin-top:16mm}
  .cover h1{font-size:30pt}
  .cover .body{padding:10mm 0 0}
  .cover .foot{padding:0}
  .page{padding:0}
  .pb{break-before:page}
}
"""

LOGO_CANDIDATES = ("logo_nkhekhe_teal_transparent.png", "logo_nkhekhe_teal.svg", "logo_nkhekhe_teal.png")


def _logo_data_uri(settings) -> str | None:
    for name in LOGO_CANDIDATES:
        p = settings.assets_dir / name
        if p.exists():
            mime = "image/svg+xml" if p.suffix.lower() == ".svg" else "image/png"
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            return f"data:{mime};base64,{b64}"
    return None


def inline(t: str) -> str:
    t = html.escape(t, quote=False)
    t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
    t = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", t)
    t = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', t)
    return t


ST_VALUES = ("PASS", "WARN", "FAIL", "OK")


def cell_html(text: str) -> str:
    """Inline-render a table cell, turning a bare control status into a badge."""
    key = text.strip().strip("*` ")
    if key in ST_VALUES:
        return f'<span class="st {key}">{key}</span>'
    return inline(text)


def _split_row(r: str) -> list[str]:
    r = r.strip()
    if r.startswith("|"):
        r = r[1:]
    if r.endswith("|"):
        r = r[:-1]
    parts, cur, tick = [], "", False
    for ch in r:
        if ch == "`":
            tick = not tick
            cur += ch
        elif ch == "|" and not tick:
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    parts.append(cur.strip())
    return parts


def _is_sep(s: str) -> bool:
    return bool(re.match(r"^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?$", s.strip()))


def markdown_to_html(md: str) -> str:
    lines = md.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("```"):
            j = i + 1
            buf = []
            while j < len(lines) and not lines[j].startswith("```"):
                buf.append(lines[j])
                j += 1
            out.append('<pre class="flow">' + html.escape("\n".join(buf)) + "</pre>")
            i = j + 1
            continue
        if ln.strip().startswith("|") and i + 1 < len(lines) and _is_sep(lines[i + 1]):
            head = _split_row(ln)
            aligns = []
            for c in _split_row(lines[i + 1]):
                c = c.strip()
                aligns.append("right" if c.endswith(":") and not c.startswith(":") else "center" if c.startswith(":") and c.endswith(":") else "left")
            rows = []
            j = i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                rows.append(_split_row(lines[j]))
                j += 1
            t = ['<table class="t">', "<thead><tr>"]
            for k, h in enumerate(head):
                cls = ' class="n"' if aligns[k] == "right" else ""
                t.append(f"<th{cls}>{inline(h)}</th>")
            t.append("</tr></thead><tbody>")
            for r in rows:
                t.append("<tr>")
                for k in range(len(head)):
                    cell = r[k] if k < len(r) else ""
                    cls = ' class="n"' if aligns[k] == "right" else ""
                    t.append(f"<td{cls}>{cell_html(cell)}</td>")
                t.append("</tr>")
            t.append("</tbody></table>")
            out.append("\n".join(t))
            i = j
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", ln)
        if m:
            lvl = len(m.group(1))
            text = m.group(2).strip()
            if lvl == 1:
                i += 1
                continue
            if lvl == 2:
                out.append(f'<h2 class="sec">{inline(text)}</h2>')
            elif lvl == 3:
                out.append(f"<h3>{inline(text)}</h3>")
            else:
                out.append(f"<h4>{inline(text)}</h4>")
            i += 1
            continue
        if ln.strip() == "---":
            out.append("<hr>")
            i += 1
            continue
        if ln.startswith(">"):
            buf = []
            while i < len(lines) and lines[i].startswith(">"):
                buf.append(lines[i].lstrip("> ").rstrip())
                i += 1
            out.append('<div class="call">' + inline(" ".join(buf)) + "</div>")
            continue
        if re.match(r"^\s*[-*]\s+", ln):
            buf = []
            while i < len(lines) and re.match(r"^\s*[-*]\s+", lines[i]):
                buf.append(re.sub(r"^\s*[-*]\s+", "", lines[i]))
                i += 1
            out.append("<ul>" + "".join(f"<li>{inline(b)}</li>" for b in buf) + "</ul>")
            continue
        if re.match(r"^\s*\d+\.\s+", ln):
            buf = []
            while i < len(lines) and re.match(r"^\s*\d+\.\s+", lines[i]):
                buf.append(re.sub(r"^\s*\d+\.\s+", "", lines[i]))
                i += 1
            out.append("<ol>" + "".join(f"<li>{inline(b)}</li>" for b in buf) + "</ol>")
            continue
        if not ln.strip():
            i += 1
            continue
        buf = []
        start = i
        while (
            i < len(lines) and lines[i].strip() and not lines[i].startswith(("#", "|", ">", "```"))
            and lines[i].strip() != "---" and not re.match(r"^\s*([-*]|\d+\.)\s+", lines[i])
        ):
            buf.append(lines[i])
            i += 1
        if i == start:
            buf.append(lines[i])
            i += 1
        # A line ending in two spaces is a Markdown hard line break.
        parts: list[str] = []
        for k, part in enumerate(buf):
            if k:
                parts.append("<br>" if buf[k - 1].endswith("  ") else " ")
            parts.append(inline(part.strip()))
        out.append("<p>" + "".join(parts) + "</p>")
    return "\n".join(out)


def document_html(
    title: str, subtitle: str, meta_rows: list[tuple[str, str]], body_html: str, settings,
    tag: str = "Maseru Pulse — Platform Report", footer: str | None = None,
) -> str:
    logo = _logo_data_uri(settings)
    logo_html = f'<img class="logo" src="{logo}" alt="Nkhekhe Innovations">' if logo else '<div style="font-weight:700;color:#0A9B7A;font-size:16pt">NKHEKHE INNOVATIONS</div>'
    meta = "".join(f"<tr><td>{html.escape(k)}</td><td>{html.escape(v)}</td></tr>" for k, v in meta_rows)
    foot = footer or "Prepared from the Maseru Pulse store. Internal engineering and governance record. No source data was modified by report generation."
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="generator" content="Maseru Pulse report engine">
<title>{html.escape(title)} — {html.escape(subtitle)}</title>
<style>{CSS}</style></head><body>
<section class="cover">
  <div class="band"></div>
  <div class="top">
    {logo_html}
    <div class="tag">{html.escape(tag)}</div>
    <h1>{html.escape(title)}</h1>
    <h2>{html.escape(subtitle)}</h2>
  </div>
  <div class="body">
    <table class="meta">{meta}</table>
  </div>
  <div class="foot">{html.escape(foot)}</div>
</section>
<section class="page">
{body_html}
</section>
</body></html>"""


def find_browser() -> str | None:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        shutil.which("msedge"),
        shutil.which("google-chrome"),
        shutil.which("chromium"),
    ]
    return next((c for c in candidates if c and Path(c).exists()), None)


def render_pdf(html_path: str | Path, pdf_path: str | Path, timeout: int = 90) -> bool:
    browser = find_browser()
    if not browser:
        return False
    html_path = Path(html_path).resolve()
    pdf_path = Path(pdf_path).resolve()
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    if pdf_path.exists():
        pdf_path.unlink()
    url = html_path.as_uri()
    cmd = [browser, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
           f"--print-to-pdf={pdf_path}", url]
    try:
        subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except Exception:
        return False
    deadline = time.time() + 20
    last = -1
    while time.time() < deadline:
        if pdf_path.exists():
            size = pdf_path.stat().st_size
            if size > 1000 and size == last:
                return True
            last = size
        time.sleep(0.4)
    return pdf_path.exists() and pdf_path.stat().st_size > 1000
