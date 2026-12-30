# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run documented installation checks offline with isolated command stubs."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class InstallExamples(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.calls = self.work / "calls"
        self.calls.touch()
        for name in ("mktemp", "rm"):
            (self.work / name).symlink_to(shutil.which(name))

    def stub(self, name, body):
        tool = self.work / name
        tool.write_text(f'#!/bin/sh\necho "{name} $*" >> "$CALLS"\n{body}\n')
        tool.chmod(0o755)

    def run_example(self, path, match, **values):
        blocks = (ROOT / path).read_text().split("```")[1::2]
        script, = [block.split("\n", 1)[1] for block in blocks if match in block]
        env = dict(PATH=str(self.work), CALLS=str(self.calls), TMPDIR=str(self.work), **values)
        return subprocess.run(["bash", "-c", script], executable=shutil.which("bash"), env=env,
                              cwd=self.work, text=True, capture_output=True)

    def test_invalid_release_signature_cannot_be_masked_by_matching_checksums(self):
        self.stub("cosign", "exit 1")
        self.stub("sha256sum", "exit 0")
        result = self.run_example("docs/releasing.md", "cosign verify-blob")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cosign verify-blob", self.calls.read_text())
        self.assertNotIn("sha256sum", self.calls.read_text())

    def test_cargo_example_uses_only_current_version_and_stops_on_extraction_failure(self):
        self.stub("just", "exit 0")
        self.stub("python3", "echo 1.2.3")
        self.stub("tar", "exit 1")
        self.stub("cargo", "exit 0")
        (self.work / "target/package").mkdir(parents=True)
        (self.work / "target/package/roskva-0.1.0.crate").touch()
        result = self.run_example("docs/releasing.md", "just package-cargo")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tar -xzf target/package/roskva-1.2.3.crate", self.calls.read_text())
        self.assertNotIn("cargo install", self.calls.read_text())

    @unittest.skipUnless(shutil.which("sha256sum"), "requires sha256sum")
    def test_standalone_installer_checks_download_before_sudo(self):
        (self.work / "sha256sum").symlink_to(shutil.which("sha256sum"))
        self.stub("curl", 'printf sample > install.sh; exit "$DOWNLOAD"')
        self.stub("sudo", "exit 0")
        good = hashlib.sha256(b"sample").hexdigest()
        for status, pin, allowed in (("1", good, False), ("0", "0" * 64, False), ("0", good, True)):
            with self.subTest(status=status, pin=pin):
                self.calls.write_text("")
                result = self.run_example("deployment/apt/README.md", "sudo -n bash ./install.sh",
                                          DOWNLOAD=status, ROSKVA_INSTALLER_SHA256=pin,
                                          ROSKVA_APT_URL="https://example.invalid",
                                          ROSKVA_APT_KEY_SHA256="b" * 64)
                self.assertEqual(result.returncode == 0, allowed, result.stderr)
                self.assertEqual("sudo " in self.calls.read_text(), allowed)

    def test_apt_guide_pins_match_installer_and_monitor(self):
        from runpy import run_path
        apt = ROOT / "deployment/apt"
        monitor = run_path(str(apt / "monitor.py"))
        pins = dict(line.split("=", 1) for line in (apt / "README.md").read_text().splitlines()
                    if line.startswith("ROSKVA_"))
        self.assertEqual(pins["ROSKVA_APT_URL"], monitor["REPO"])
        self.assertEqual(pins["ROSKVA_APT_KEY_SHA256"], monitor["KEY_SHA256"])
        self.assertEqual(pins["ROSKVA_INSTALLER_SHA256"], hashlib.sha256((apt / "install.sh").read_bytes()).hexdigest())

    def test_release_verification_restores_github_debian_filenames(self):
        (self.work / "mv").symlink_to(shutil.which("mv"))
        self.stub("cosign", "exit 0")
        self.stub("sha256sum", 'test -f "ros-lyrical-roskva-agent_0.1.0~rc.3-1_amd64.deb"')
        (self.work / "ros-lyrical-roskva-agent_0.1.0.rc.3-1_amd64.deb").touch()
        result = self.run_example("docs/releasing.md", "cosign verify-blob")
        self.assertEqual(result.returncode, 0, result.stderr)
