# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise qualification discovery and entry points without starting any campaign."""
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "qualification" / "run.py"
TARGETS = runpy.run_path(str(RUNNER))["TARGETS"]


class QualificationTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.cwd = Path(work.name)
        self.env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

    def invoke(self, *args, script=RUNNER, isolated=False):
        options = ["-I", "-S"] if isolated else []
        return subprocess.run([sys.executable, "-B", *options, script, *args],
                              cwd=self.cwd, env=self.env, text=True, capture_output=True, timeout=10)

    def test_listing_works_without_site_packages_or_target_imports(self):
        result = self.invoke(isolated=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.invoke("--list", isolated=True).stdout, result.stdout)
        self.assertIn("timing", TARGETS)
        for name in TARGETS:
            self.assertIn(f"  {name} ", result.stdout)
        self.assertEqual(list(self.cwd.iterdir()), [])

    def test_guide_lists_each_available_target_once(self):
        guide = (ROOT / "qualification/README.md").read_text()
        rows = [line.split("|")[1] for line in guide.splitlines() if line.startswith("| `")]
        names = re.findall(r"`([a-z]+)`", " ".join(rows))
        self.assertCountEqual(names, TARGETS.keys())

    def test_missing_or_unknown_target_cannot_dispatch(self):
        for flag in ("--plan", "../verification/package.py", "all"):
            with self.subTest(flag=flag):
                result = self.invoke(flag, "unused")
                self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(list(self.cwd.iterdir()), [])

    def test_launcher_and_legacy_paths_show_same_target_help(self):
        for name, (relative, _) in TARGETS.items():
            with self.subTest(target=name):
                legacy = self.invoke("--help", script=ROOT / "verification" / relative)
                current = self.invoke(name, "--help")
                self.assertEqual(legacy.returncode, 0, legacy.stderr)
                self.assertEqual(current.returncode, 0, current.stderr)
                self.assertIn(Path(relative).name, current.stdout)
                self.assertEqual(current.stdout, legacy.stdout)

    def test_source_links_and_materialized_kit_members_match(self):
        source = ROOT / "qualification"
        legacy = ROOT / "verification"
        aliases = {Path(path).parts[0] for path, _ in TARGETS.values()}
        aliases.update({"LaunchOnce.lean", "ServiceCorrelation.lean", "RecorderAdmission.lean",
                        "signal-tests.md", "test-requirements.txt", "check_signal_trial.py"})
        aliases.update(path.name for path in legacy.iterdir() if path.is_symlink())
        for name in sorted(aliases):
            with self.subTest(name=name):
                old = legacy / name
                if old.is_symlink():
                    self.assertEqual(old.readlink(), Path("..") / "qualification" / name)
                new = source / name
                if new.is_file():
                    self.assertEqual(old.read_bytes(), new.read_bytes())
                else:
                    self.assertTrue(new.is_dir() and old.is_dir())
                    for member in new.rglob("*"):
                        if member.is_file() and "__pycache__" not in member.parts:
                            self.assertEqual((old / member.relative_to(new)).read_bytes(),
                                             member.read_bytes(), str(member))
