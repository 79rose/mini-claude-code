#!/usr/bin/env python3
import argparse
import html
import json
import re
import time
import urllib.request
import urllib.error
from html.parser import HTMLParser
from pathlib import Path


BASE_URL = "https://learn.shareai.run/zh/s{num:02d}/"
ROOT = Path(__file__).resolve().parents[1]
DOCS_DIR = ROOT / "docs" / "zh"
AGENTS_DIR = ROOT / "agents"


def fetch(url: str) -> str:
    last_error = None
    for attempt in range(4):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read().decode("utf-8")
        except (urllib.error.URLError, ConnectionResetError) as exc:
            last_error = exc
            time.sleep(1 + attempt)
    raise last_error


def extract_prose_html(page_html: str) -> str:
    marker = '<div class="prose-custom">'
    start = page_html.find(marker)
    if start < 0:
        raise ValueError("prose-custom block not found")
    i = start + len(marker)
    depth = 1
    out = []
    while i < len(page_html):
        if page_html.startswith("<div", i):
            depth += 1
        elif page_html.startswith("</div>", i):
            depth -= 1
            if depth == 0:
                break
        out.append(page_html[i])
        i += 1
    return "".join(out)


class MarkdownConverter(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.parts = []
        self.href_stack = []
        self.list_stack = []
        self.list_item_open = False
        self.blockquote_depth = 0
        self.pre_depth = 0
        self.code_lang = ""
        self.skip_stack = []

    def text(self, value: str):
        if self.skip_stack:
            return
        self.parts.append(value)

    def newline(self, count: int = 1):
        self.parts.append("\n" * count)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"style", "script"}:
            self.skip_stack.append(tag)
            return
        if self.skip_stack:
            return
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.newline(2)
            self.parts.append("#" * int(tag[1]) + " ")
        elif tag == "p":
            self.newline(2)
        elif tag == "br":
            self.newline(1)
        elif tag in {"ul", "ol"}:
            self.list_stack.append({"tag": tag, "index": 0})
            self.newline(2)
        elif tag == "li":
            if self.list_stack:
                current = self.list_stack[-1]
                current["index"] += 1
                bullet = f"{current['index']}. " if current["tag"] == "ol" else "- "
            else:
                bullet = "- "
            self.newline(1)
            self.parts.append(bullet)
            self.list_item_open = True
        elif tag == "blockquote":
            self.blockquote_depth += 1
            self.newline(2)
            self.parts.append("> ")
        elif tag == "pre":
            self.pre_depth += 1
            self.newline(2)
        elif tag == "code":
            if self.pre_depth:
                cls = attrs.get("class", "")
                match = re.search(r"language-([\w-]+)", cls)
                self.code_lang = match.group(1) if match else ""
                self.parts.append(f"```{self.code_lang}\n")
            else:
                self.parts.append("`")
        elif tag in {"strong", "b"}:
            self.parts.append("**")
        elif tag in {"em", "i"}:
            self.parts.append("*")
        elif tag == "a":
            self.href_stack.append(attrs.get("href", ""))
            self.parts.append("[")
        elif tag == "hr":
            self.newline(2)
            self.parts.append("---")
            self.newline(2)
        elif tag == "table":
            self.newline(2)
        elif tag == "tr":
            self.parts.append("|")
        elif tag in {"th", "td"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if self.skip_stack:
            if self.skip_stack[-1] == tag:
                self.skip_stack.pop()
            return
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6", "p"}:
            self.newline(2)
        elif tag in {"ul", "ol"}:
            if self.list_stack:
                self.list_stack.pop()
            self.newline(2)
        elif tag == "li":
            self.list_item_open = False
        elif tag == "blockquote":
            self.blockquote_depth = max(0, self.blockquote_depth - 1)
            self.newline(2)
        elif tag == "code":
            if self.pre_depth:
                self.parts.append("\n```\n")
                self.code_lang = ""
            else:
                self.parts.append("`")
        elif tag == "pre":
            self.pre_depth = max(0, self.pre_depth - 1)
            self.newline(2)
        elif tag in {"strong", "b"}:
            self.parts.append("**")
        elif tag in {"em", "i"}:
            self.parts.append("*")
        elif tag == "a":
            href = self.href_stack.pop() if self.href_stack else ""
            self.parts.append(f"]({href})")
        elif tag == "tr":
            self.parts.append("\n")
        elif tag in {"th", "td"}:
            self.parts.append(" |")

    def handle_data(self, data):
        text = html.unescape(data)
        if self.skip_stack:
            return
        if self.blockquote_depth and text.strip():
            lines = text.splitlines()
            for idx, line in enumerate(lines):
                stripped = line.strip()
                if stripped:
                    if idx > 0:
                        self.newline(1)
                        self.parts.append("> ")
                    self.parts.append(stripped)
        else:
            self.text(text)

    def markdown(self) -> str:
        text = "".join(self.parts)
        text = re.sub(r"\n{3,}", "\n\n", text)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n\|\s*\n", "\n", text)
        return text.strip() + "\n"


def html_to_markdown(content_html: str) -> str:
    parser = MarkdownConverter()
    parser.feed(content_html)
    return parser.markdown()


def decode_next_payload(js_string: str) -> str:
    return json.loads('"' + js_string.replace('\\', '\\\\').replace('"', '\\"') + '"')


def extract_source(page_html: str) -> tuple[str, str]:
    source_match = re.search(r'\\"source\\":\\"\$(\w+)\\",\\"filename\\":\\"([^\\"]+)\\"', page_html)
    if not source_match:
        raise ValueError("source metadata not found")
    source_ref = source_match.group(1)
    filename = html.unescape(source_match.group(2))
    anchor_match = re.search(rf'{re.escape(source_ref)}:T[0-9a-fA-F]+,', page_html)
    if not anchor_match:
        raise ValueError(f"source anchor not found for ref {source_ref}")
    ref_match = re.search(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', page_html[anchor_match.end():], re.DOTALL)
    if not ref_match:
        raise ValueError(f"source payload not found for ref {source_ref}")
    raw = ref_match.group(1)
    text = raw.encode("utf-8").decode("unicode_escape")
    return filename, text.strip() + "\n"


def sync_one(version: int):
    url = BASE_URL.format(num=version)
    page_html = fetch(url)
    prose_html = extract_prose_html(page_html)
    markdown = html_to_markdown(prose_html)
    filename, source = extract_source(page_html)
    doc_name = re.search(rf'/zh/s{version:02d}/', url)
    if not doc_name:
        raise ValueError(f"bad version url: {url}")
    header_match = re.search(rf'<span class="rounded-lg[^>]*>s{version:02d}</span><h1[^>]*>([^<]+)</h1>', page_html)
    title = header_match.group(1) if header_match else f"s{version:02d}"
    slug = re.sub(r'[^a-z0-9]+', '-', filename.replace('.py', '').split('_', 1)[1].lower()).strip('-')
    doc_path = DOCS_DIR / f"s{version:02d}-{slug}.md"
    agent_path = AGENTS_DIR / filename
    doc_path.write_text(markdown, encoding="utf-8")
    agent_path.write_text(source, encoding="utf-8")
    return {
        "version": f"s{version:02d}",
        "title": title,
        "doc": str(doc_path.relative_to(ROOT)),
        "agent": str(agent_path.relative_to(ROOT)),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--end", type=int, default=19)
    parser.add_argument("--clean", action="store_true")
    args = parser.parse_args()
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    if args.clean:
        for path in DOCS_DIR.glob("s*.md"):
            path.unlink()
        for path in AGENTS_DIR.glob("s*.py"):
            if path.name != "s_full.py":
                path.unlink()
    items = []
    for version in range(args.start, args.end + 1):
        items.append(sync_one(version))
        print(f"synced s{version:02d}")
    print(json.dumps(items, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
