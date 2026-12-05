"""Render the manual and the perturbation guide into the platform's static pages, and the manual to PDF.

    uv run --no-project --with markdown python docs/build_manual.py [--pdf]
"""

import re
import subprocess
import sys
from pathlib import Path

import markdown

DOCS = Path(__file__).resolve().parent
OUT = DOCS.parent / "datecollect/static/manual"
PAGES = {"平台使用介绍.md": "index.html", "Platform_Guide_EN.md": "index_en.html", "扰动录制规范.md": "perturbation.html",
         "人工标注教程.md": "annotation.html"}
PDFS = {"index.html": "平台使用介绍.pdf", "index_en.html": "Platform_Guide_EN.pdf", "annotation.html": "人工标注教程.pdf"}

STYLE = """
@page { size: A4; margin: 16mm 15mm 18mm; }
:root { --ink: #193b35; --muted: #61786f; --line: #dfe8e3; --accent: #17765e; --soft: #eef7f2; }
* { box-sizing: border-box; }
body { margin: 0 auto; max-width: 960px; padding: 32px 28px 64px; color: var(--ink);
  font: 15px/1.75 "Noto Sans CJK SC", "Noto Sans SC", "Microsoft YaHei", "PingFang SC", sans-serif; }
h1 { font-size: 30px; margin: 0 0 6px; color: var(--accent); }
h2 { font-size: 22px; margin: 40px 0 12px; padding-bottom: 6px; border-bottom: 2px solid var(--line); }
h3 { font-size: 17px; margin: 26px 0 8px; }
h2, h3 { break-after: avoid; }
a { color: var(--accent); }
.doc-meta { color: var(--muted); margin: 0 0 18px; }
code { font-family: "Noto Sans Mono CJK SC", ui-monospace, monospace; font-size: 0.88em; background: var(--soft);
  padding: 1px 5px; border-radius: 4px; word-break: break-all; }
pre { background: #f4f7f6; border: 1px solid var(--line); border-radius: 8px; padding: 10px 14px; overflow-x: auto;
  white-space: pre-wrap; word-break: break-all; break-inside: avoid; }
pre code { background: none; padding: 0; }
table { width: 100%; border-collapse: collapse; margin: 10px 0 16px; font-size: 13.5px; break-inside: avoid; }
th, td { border: 1px solid var(--line); padding: 6px 9px; text-align: left; vertical-align: top; }
th { background: var(--soft); white-space: nowrap; }
td:first-child { white-space: nowrap; }
img { max-width: 100%; border: 1px solid var(--line); border-radius: 8px; display: block; margin: 10px auto;
  break-inside: avoid; }
p:has(> img) { text-align: center; }
.toc { background: #f7faf8; border: 1px solid var(--line); border-radius: 10px; padding: 12px 20px; margin: 18px 0; }
.toc ul { margin: 2px 0; padding-left: 20px; }
.toc > ul { padding-left: 4px; list-style: none; }
.flow { display: grid; grid-auto-flow: column; grid-auto-columns: 1fr; gap: 10px; margin: 14px 0 18px; break-inside: avoid; }
.flow div { position: relative; border: 1px solid #b9dccb; background: var(--soft); border-radius: 10px;
  padding: 10px; text-align: center; }
.flow div:not(:last-child)::after { content: "→"; position: absolute; right: -11px; top: 50%;
  transform: translateY(-50%); color: var(--accent); font-weight: 700; }
.flow b { display: block; color: var(--accent); }
.flow span { font-size: 12.5px; color: var(--muted); line-height: 1.5; }
.figure-pair { display: grid; grid-template-columns: 300px 1fr; gap: 22px; align-items: start; break-inside: avoid; }
.figure-pair img { margin: 0; }
.back { position: fixed; top: 14px; right: 18px; background: white; border: 1px solid var(--line);
  border-radius: 999px; padding: 4px 12px; font-size: 13px; text-decoration: none; }
@media print { body { max-width: none; padding: 0; font-size: 13px; } .back { display: none; }
  h2 { margin-top: 26px; } img { max-height: 200mm; width: auto; } a { text-decoration: none; }
  .figure-pair { grid-template-columns: 62mm 1fr; } .figure-pair img { max-height: 150mm; }
  .flow { gap: 8px; } .flow div { padding: 8px 5px; } .flow span { font-size: 10.5px; } }
@media screen and (max-width: 760px) { .flow { grid-auto-flow: row; } .figure-pair { grid-template-columns: 1fr; }
  .flow div:not(:last-child)::after { content: "↓"; right: 50%; top: auto; bottom: -15px; transform: none; } }
"""


def slugify(value, separator):
    return re.sub(r"[^\w\u4e00-\u9fff]+", separator, value).strip(separator).lower()


def render(name):
    text = (DOCS / name).read_text(encoding="utf-8")
    text = text.replace("../datecollect/static/manual/img/", "img/")
    for source, target in PAGES.items():
        text = text.replace(f"]({source}", f"]({target}")
    english = name.endswith("_EN.md")
    md = markdown.Markdown(extensions=["tables", "fenced_code", "attr_list", "md_in_html", "toc"],
                           extension_configs={"toc": {"slugify": slugify, "toc_depth": "2-3", "title": "Contents" if english else "目录"}})
    body = md.convert(text)
    title = re.search(r"^# (.+)$", text, re.MULTILINE).group(1)
    back = '<a class="back" href="index.html">← 使用手册</a>' if PAGES[name] in ("perturbation.html", "annotation.html") else ""
    lang = "en" if english else "zh-CN"
    return (f'<!doctype html>\n<html lang="{lang}">\n<head>\n<meta charset="utf-8">\n'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">\n<title>{title}</title>\n'
            f"<style>{STYLE}</style>\n</head>\n<body>\n{back}\n{body}\n</body>\n</html>\n")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for name, target in PAGES.items():
        (OUT / target).write_text(render(name), encoding="utf-8")
        print(f"写入 {OUT / target}")
    if "--pdf" in sys.argv:
        for page, name in PDFS.items():
            pdf = DOCS / name
            subprocess.run(["google-chrome", "--headless=new", "--no-sandbox", "--disable-gpu", "--no-pdf-header-footer",
                            f"--print-to-pdf={pdf}", (OUT / page).as_uri()], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            print(f"写入 {pdf}")


if __name__ == "__main__":
    main()
