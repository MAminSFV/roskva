# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Build one offline page from the small Markdown subset used in GETTING_STARTED.md."""
from html import escape
from pathlib import Path
import re
import tomllib

ROOT = Path(__file__).resolve().parents[1]
INLINE = re.compile(r"`([^`]+)`|\*\*([^*]+)\*\*|\[([^\]]+)\]\((https?://[^) ]+)\)")


def inline(text):
    parts = []
    offset = 0
    for match in INLINE.finditer(text):
        parts.append(escape(text[offset:match.start()]))
        code, bold, label, url = match.groups()
        if code:
            parts.append(f"<code>{escape(code)}</code>")
        elif bold:
            parts.append(f"<strong>{escape(bold)}</strong>")
        else:
            parts.append(f'<a href="{escape(url)}">{escape(label)}</a>')
        offset = match.end()
    return "".join(parts) + escape(text[offset:])


def block(value):
    if value.startswith("### "):
        return f"<h2>{inline(value[4:])}</h2>"
    if value.startswith("```"):
        lang, *lines, end = value.splitlines()
        titles = {"```bash": "Bash", "```text": "Example output", "```yaml": "YAML"}
        if end != "```" or lang not in titles:
            raise ValueError("unsupported guide code block")
        title = titles[lang]
        content = escape("\n".join(lines), quote=False)
        return (f'<div class="snippet"><div class="bar"><span>{title}</span></div>'
                f'<pre tabindex="0"><code>{content}</code></pre></div>')
    if value.startswith("|"):
        rows = value.splitlines()
        if len(rows) < 3 or not re.fullmatch(r"[|: -]+", rows[1]):
            raise ValueError("invalid guide table")
        def row(line, tag):
            cells = line.strip("|").split("|")
            return "<tr>" + "".join(f"<{tag}>{inline(cell.strip())}</{tag}>" for cell in cells) + "</tr>"
        body = "".join(row(line, "td") for line in rows[2:])
        return f'<div class="table"><table><thead>{row(rows[0], "th")}</thead><tbody>{body}</tbody></table></div>'
    return f"<p>{inline(value)}</p>"


def render():
    guide = (ROOT / "GETTING_STARTED.md").read_text(encoding="utf-8")
    version = tomllib.loads((ROOT / "Cargo.toml").read_text())["package"]["version"]
    articles = []
    for section in re.split(r"^## ", guide, flags=re.MULTILINE):
        title, body = section.strip().split("\n", 1)
        if not articles:
            title = title.split(" · ")[-1]
        slug = re.sub("[^a-z0-9]+", "-", title.lower())
        content = "\n".join(block(part) for part in re.split(r"\n\n+", body.strip()))
        articles.append(f'<article id="{slug}"><h1>{escape(title)}</h1>\n{content}</article>')
    template = Path(__file__).with_name("webdocs.html").read_text(encoding="utf-8")
    return template.replace("{{VERSION}}", escape(version)).replace("{{ARTICLES}}", "\n".join(articles)).encode()


if __name__ == "__main__":
    path = ROOT / "dist/docs/index.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(render())
    print(path)
