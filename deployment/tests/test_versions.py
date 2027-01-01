# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Version mapping, ordering and rejection at package boundaries."""
import re
import subprocess
import tomllib
import unittest

from packaging.version import Version

from deployment import versions


class ReleaseVersionTests(unittest.TestCase):
    def test_cargo_lock_and_tag_match_the_manifest(self):
        packages = tomllib.loads((versions.ROOT / "Cargo.lock").read_text())["package"]
        root, = [p for p in packages if "source" not in p]
        self.assertEqual((root["name"], root["version"]), ("roskva", versions.version()))
        tag = subprocess.check_output(["python3", versions.__file__, "tag"], text=True).strip()
        self.assertEqual(tag, "v" + versions.version())

    def test_locked_dependencies_keep_the_rc3_updates(self):
        # Check every locked copy, including transitive dependencies used by cargo install --locked.
        minimum = {
            "pin-project-lite": "0.2.19",
            "serde": "1.0.230",
            "serde_core": "1.0.230",
            "serde_derive": "1.0.230",
            "serde_json": "1.0.157",
        }
        packages = tomllib.loads((versions.ROOT / "Cargo.lock").read_text())["package"]
        for package in packages:
            name = package["name"]
            if name in minimum:
                with self.subTest(crate=name):
                    self.assertGreaterEqual(Version(package["version"]), Version(minimum[name]))

    def test_documented_package_versions_match_current_release(self):
        cargo = versions.version()
        guide = (versions.ROOT / "docs/package-ownership.md").read_text()
        for value in (cargo, "v" + cargo, versions.python_version(cargo), versions.debian_version(cargo)):
            with self.subTest(version=value):
                self.assertIn(f"`{value}`", guide)
        crate_guide = (versions.ROOT / "src/README.md").read_text()
        self.assertIn(f"cargo install --locked --version {cargo} roskva", crate_guide)
        self.assertIn("`cargo uninstall roskva`", crate_guide)

    def test_stable_and_numbered_candidates(self):
        for cargo, python, debian in (
            ("0.1.0-rc.1", "0.1.0rc1", "0.1.0~rc.1-1"),
            ("0.1.0-rc.2", "0.1.0rc2", "0.1.0~rc.2-1"),
            ("0.1.0-rc.3", "0.1.0rc3", "0.1.0~rc.3-1"),
            ("0.1.0-rc.4", "0.1.0rc4", "0.1.0~rc.4-1"),
            ("1.20.32-rc.12", "1.20.32rc12", "1.20.32~rc.12-1"),
            ("0.1.0", "0.1.0", "0.1.0-1"),
        ):
            with self.subTest(cargo=cargo):
                self.assertEqual(versions.python_version(cargo), python)
                self.assertEqual(versions.debian_version(cargo), debian)
                self.assertIsNotNone(re.fullmatch(versions.DEBIAN, debian))
        ordered = ["0.0.9", "0.1.0-rc.1", "0.1.0-rc.2", "0.1.0-rc.3", "0.1.0-rc.4", "0.1.0-rc.10", "0.1.0"]
        converted = [Version(versions.python_version(v)) for v in ordered]
        self.assertEqual(converted, sorted(set(converted)))

    def test_ambiguous_or_unsupported_versions_are_refused(self):
        for value in ("0.1", "00.1.0", "0.1.0rc1", "v0.1.0", "0.1.0-rc.0", "0.1.0-rc.01",
                      "0.1.0-rc", "0.1.0-beta.2", "0.1.0-rc.1+build", "0.1.0~rc.1-1", "0.1.0\n"):
            for convert in (versions.python_version, versions.debian_version):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    convert(value)
