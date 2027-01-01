# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Verify the offline guide works from an extracted package without a checkout."""
from http.client import HTTPConnection
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deployment"))
import inventory
import webdocs


class DocumentationTests(unittest.TestCase):
    def test_markdown_links_resolve_without_local_evidence(self):
        files = set(inventory.qualification_sources(ROOT).values())
        directories = {parent for path in files for parent in path.parents}
        for page in sorted(files):
            if page.suffix != ".md":
                continue
            prose = "\n".join(page.read_text().split("```")[::2])
            for link in re.findall(r"\]\(([^)]+)\)", prose):
                if link.startswith(("https://", "http://", "mailto:")):
                    continue
                path, _, fragment = link.partition("#")
                target = (page.parent / path).resolve() if path else page
                with self.subTest(page=page.relative_to(ROOT), link=link):
                    self.assertTrue(target in files or target in directories)
                    if fragment and target.suffix == ".md":
                        headings = re.findall(r"^#+ (.+)$", target.read_text(), re.M)
                        anchors = {re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in headings}
                        self.assertIn(fragment, anchors)

    def test_self_contained_guide_and_escaped_command_examples(self):
        html = webdocs.render().decode()
        ids = re.findall(r'<article id="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 1 + (ROOT / "GETTING_STARTED.md").read_text().count("\n## "))
        self.assertIn("installation", ids)
        self.assertIn("roskva observe --local --no-logs", html)
        self.assertNotRegex(html, r'<(?:script|img|iframe)\b[^>]*\bsrc=')
        self.assertNotIn("{{ARTICLES}}", html)
        self.assertNotIn("<script>", webdocs.block("```bash\necho '<script>'\n```"))
        self.assertIn("<span>YAML</span>", html)
        self.assertIn("&lt;tag&gt;", webdocs.block("```yaml\nname: '<tag>'\n```"))
        self.assertNotIn("href=", webdocs.inline("[unsafe](javascript:alert)"))

    def test_packaged_server_exposes_only_the_guide(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copy(ROOT / "roskva", root)
            shutil.copytree(ROOT / "roskva_cli", root / "roskva_cli",
                            ignore=shutil.ignore_patterns("__pycache__"))
            page = webdocs.render()
            (root / "GETTING_STARTED.html").write_bytes(page)
            (root / "private.txt").write_text("not part of the guide")
            with subprocess.Popen([sys.executable, "roskva", "docs", "--port", "0"], cwd=root,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as process:
                try:
                    line = process.stdout.readline()
                    self.assertIn("http://127.0.0.1:", line)
                    port = int(line.rstrip("/\n").rsplit(":", 1)[1])
                    for method, path, status in (("GET", "/", 200), ("HEAD", "/index.html", 200),
                                                 ("GET", "/private.txt", 404), ("GET", "/../private.txt", 404)):
                        conn = HTTPConnection("127.0.0.1", port, timeout=4)
                        try:
                            conn.request(method, path)
                            response = conn.getresponse()
                            self.assertEqual(response.status, status)
                            if status == 200:
                                self.assertEqual(response.read(), page if method == "GET" else b"")
                        finally:
                            conn.close()
                finally:
                    process.terminate()
                    process.wait(timeout=5)
