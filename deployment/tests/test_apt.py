# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Portable snapshot and installer regressions. Real APT runs via just smoke-apt."""
from datetime import timedelta
from email.parser import Parser
from email.utils import parsedate_to_datetime
import gzip
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from deployment.apt import repository as apt
from deployment.apt.smoke import tamper_origin


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.output = self.base / "snapshot"
        self.packages = self.base / "packages"
        self.packages.mkdir()
        self.key = "A" * 40
        # Stand in for dpkg-deb on macOS. Linux integration uses the actual .deb files.
        control = patch.object(apt.subprocess, "check_output", side_effect=lambda cmd, **kw: cmd[-1].read_text())
        control.start()
        self.addCleanup(control.stop)

    def package(self, arch, version="0.1.0-1", control_arch=None):
        path = self.packages / f"{apt.PACKAGE}_{version}_{arch}.deb"
        path.write_text(f"Package: {apt.PACKAGE}\nVersion: {version}\nArchitecture: {control_arch or arch}\n")
        with (self.packages / "SHA256SUMS").open("a") as sums:
            sums.write(f"{apt.digest(path)}  ./{path.name}\n")
        return path

    def test_index_hashes_cover_each_version_on_both_architectures(self):
        versions = ("0.1.0-1", "0.1.1-1")
        for arch in apt.ARCHES:
            for version in versions:
                self.package(arch, version)
        records = apt.package_records([self.packages], self.output)
        suite = apt.write_indexes(self.output, records, "stable")
        release = Parser().parsestr((suite / "Release").read_text())
        self.assertEqual(parsedate_to_datetime(release["Valid-Until"]) - parsedate_to_datetime(release["Date"]),
                         timedelta(days=30))
        hashes = release["SHA256"].split()
        self.assertEqual(len(hashes), 12)
        for checksum, size, name in zip(hashes[::3], hashes[1::3], hashes[2::3]):
            path = suite / name
            self.assertEqual((apt.digest(path), path.stat().st_size), (checksum, int(size)))
        for arch in apt.ARCHES:
            directory = suite / "main" / f"binary-{arch}"
            data = (directory / "Packages").read_bytes()
            self.assertEqual(gzip.decompress((directory / "Packages.gz").read_bytes()), data)
            entries = [Parser().parsestr(row) for row in data.decode().strip().split("\n\n")]
            self.assertEqual([p["Version"] for p in entries], list(versions))
            for entry in entries:
                self.assertEqual(entry["Package"], "ros-lyrical-roskva-agent")
                self.assertEqual(entry["Architecture"], arch)
                target = self.output / entry["Filename"]
                self.assertEqual(entry["SHA256"], apt.digest(target))
                self.assertEqual(entry["Size"], str(target.stat().st_size))

    def test_signature_negative_control_changes_the_generated_origin(self):
        for arch in apt.ARCHES:
            self.package(arch, "0.1.0~rc.1-1")
        records = apt.package_records([self.packages], self.output)
        suite = apt.write_indexes(self.output, records, "rc")
        release = (suite / "Release").read_bytes()
        self.assertEqual(tamper_origin(release), release.replace(b"Origin: Roskva", b"Origin: BAD Roskva"))
        with self.assertRaisesRegex(ValueError, "Origin"):
            tamper_origin(b"Suite: rc\n")

    def test_mixed_snapshot_signs_disjoint_rc_and_stable_indexes(self):
        for arch in apt.ARCHES:
            for version in ("0.1.0~rc.1-1", "0.1.0~rc.2-2", "0.1.0-1"):
                self.package(arch, version)
        def sign_fixture(root, suite, key):
            (root / "roskva.gpg").write_bytes(b"fixture")

        with patch.object(apt, "sign", side_effect=sign_fixture) as sign:
            apt.build([self.packages], self.output, self.key)
        for name in ("LICENSE", "NOTICE"):
            self.assertEqual((self.output / name).read_bytes(), (ROOT / name).read_bytes())
        for name in ("install.sh", "index.html"):
            self.assertEqual((self.output / name).read_bytes(), (ROOT / "deployment/apt" / name).read_bytes())
        self.assertEqual([call.args[1].name for call in sign.call_args_list], ["rc", "stable"])
        for channel in ("stable", "rc"):
            suite = self.output / "dists" / channel
            release = Parser().parsestr((suite / "Release").read_text())
            self.assertEqual((release["Origin"], release["Label"]), ("Roskva", "Roskva"))
            self.assertEqual((release["Suite"], release["Codename"]), (channel, channel))
            for arch in apt.ARCHES:
                data = (suite / "main" / f"binary-{arch}" / "Packages").read_text()
                versions = {Parser().parsestr(row)["Version"] for row in data.strip().split("\n\n")}
                expected = {"0.1.0-1"} if channel == "stable" else {"0.1.0~rc.1-1", "0.1.0~rc.2-2"}
                self.assertEqual(versions, expected)

    def test_rc_pair_must_have_identical_version_and_valid_debian_syntax(self):
        self.package("arm64", "0.1.0~rc.1-1")
        self.package("amd64", "0.1.0~rc.2-1")
        self.refused("both amd64 and arm64")
        self.package("amd64", "0.1.0-rc.1-1")
        self.refused("unexpected Debian input")

    def refused(self, reason):
        with patch.object(apt, "sign") as sign, self.assertRaisesRegex(ValueError, reason):
            apt.build([self.packages], self.output, self.key)
        sign.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_incomplete_pairs_and_duplicate_inputs_are_rejected(self):
        self.package("arm64")
        self.refused("both amd64 and arm64")
        self.package("amd64")
        with self.assertRaisesRegex(ValueError, "duplicate package"):
            apt.build([self.packages, self.packages], self.output, self.key)

    def test_tampering_prevents_signing(self):
        self.package("amd64")
        self.package("arm64").write_bytes(b"changed")
        self.refused("checksum")

    def test_mislabelled_and_foreign_packages_are_rejected(self):
        self.package("arm64", control_arch="amd64")
        self.refused("Architecture mismatch")
        (self.packages / "foreign.deb").touch()
        self.refused("unexpected Debian input")

    def test_signature_failure_does_not_expose_partial_snapshot(self):
        for arch in apt.ARCHES:
            self.package(arch)
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            apt.build([self.packages], self.output, "short")
        with patch.object(apt.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "gpg")), \
                self.assertRaises(subprocess.CalledProcessError):
            apt.build([self.packages], self.output, self.key)
        self.assertFalse(self.output.exists())
        self.output.mkdir()
        with self.assertRaises(FileExistsError):
            apt.build([self.packages], self.output, self.key)


class InstallerTests(unittest.TestCase):
    def test_standalone_installer_resolves_exact_version_and_suite(self):
        # Run only the unprivileged argument parser, even when the test runner is root.
        script = (ROOT / "deployment/apt/install.sh").read_text()
        parser, marker, _ = script.partition("((EUID == 0))")
        self.assertTrue(marker)
        parser += 'echo "$suite $version"\n'
        args = ["--repo", "https://example.invalid/apt", "--key-sha256", "a" * 64, "--version"]
        for value, expected in [
            ("0.1.0", "stable 0.1.0-1"), ("1.0.0-3", "stable 1.0.0-3"),
            ("0.1.0-rc.1", "rc 0.1.0~rc.1-1"), ("v0.1.0-rc.1", "rc 0.1.0~rc.1-1"),
            ("0.1.0~rc.12-4", "rc 0.1.0~rc.12-4"),
        ]:
            with self.subTest(value=value):
                result = subprocess.check_output(["bash", "-c", parser, "install.sh", *args, value], text=True)
                self.assertEqual(result.strip(), expected)
        for value in ("0.1.0-rc.1-1", "0.1.0~rc.1", "0.1.0~rc.1-0", "0.1.0-rc.01",
                      "0.1.0rc1", "0.1.0-rc.0", "0.1.0-rc.*", "0.1.0-rc.1\n"):
            with self.subTest(value=value):
                result = subprocess.run(["bash", "-c", parser, "install.sh", *args, value], capture_output=True)
                self.assertEqual(result.returncode, 2)

    def test_unsafe_sources_missing_pins_and_floating_versions_fail_before_install(self):
        script = ROOT / "deployment/apt/install.sh"
        valid = ["--repo", "https://example.invalid/apt", "--key-sha256", "b" * 64, "--version", "0.1.0"]
        for override in (["--repo", "http://example.invalid"], ["--repo", "https://host\nTrusted: yes"],
                         ["--repo", "https://user:token@host"], ["--key-sha256", "short"],
                         ["--version", "latest"], ["--version", "0.1.0*"], ["--unknown"]):
            with self.subTest(override=override):
                result = subprocess.run(["bash", script, *valid, *override], capture_output=True, text=True)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("Usage:", result.stderr)
