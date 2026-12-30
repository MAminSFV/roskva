# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise fresh APT indexes and safe overlap with prior snapshots."""
from email.parser import Parser
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from deployment.apt import repository as apt


class ByHashTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        control = patch.object(apt.subprocess, "check_output", side_effect=lambda cmd, **kw: cmd[-1].read_text())
        control.start()
        self.addCleanup(control.stop)
        self.sign = self.enterContext(patch.object(apt, "sign", side_effect=self.fake_sign))

    @staticmethod
    def fake_sign(root, suite, fingerprint):
        (root / "roskva.gpg").write_bytes(b"fixture")

    def pair(self, version, extra=""):
        folder = self.base / version
        folder.mkdir(exist_ok=True)
        with (folder / "SHA256SUMS").open("w") as sums:
            for arch in apt.ARCHES:
                path = folder / f"{apt.PACKAGE}_{version}_{arch}.deb"
                path.write_text(f"Package: {apt.PACKAGE}\nVersion: {version}\nArchitecture: {arch}\n{extra}")
                sums.write(f"{apt.digest(path)}  {path.name}\n")
        return folder

    def snapshot(self, name, packages, *previous):
        output = self.base / name
        apt.build(packages, output, "A" * 40, previous)
        return output

    def test_each_signed_index_has_a_standalone_copy_per_suite_and_arch(self):
        root = self.snapshot("current", [self.pair("1.0.0~rc.2-1"), self.pair("1.0.0-1")])
        for suite in (root / "dists").iterdir():
            fields = Parser().parsestr((suite / "Release").read_text())
            self.assertEqual(fields["Acquire-By-Hash"], "yes")
            rows = [row.split() for row in fields["SHA256"].splitlines() if row.strip()]
            self.assertEqual(len(rows), 4)
            for checksum, size, path in rows:
                canonical = suite / path
                hashed = canonical.parent / "by-hash/SHA256" / checksum
                self.assertFalse(hashed.is_symlink())
                self.assertFalse(hashed.samefile(canonical))
                self.assertEqual(apt.digest(hashed), checksum)
                self.assertEqual(hashed.stat().st_size, int(size))
                self.assertEqual(hashed.read_bytes(), canonical.read_bytes())

    def test_two_older_generations_survive_without_copying_unrelated_files(self):
        one, two, three = [self.pair(f"1.0.0~rc.{n}-1") for n in (1, 2, 3)]
        first = self.snapshot("first", [one])
        second = self.snapshot("second", [one, two], first)
        extra = second / "dists/rc/main/binary-amd64/by-hash/SHA256" / ("0" * 64)
        extra.write_text("unrelated")
        current = self.snapshot("current", [one, two, three], first, second)
        self.assertFalse((current / extra.relative_to(second)).exists())
        for arch in apt.ARCHES:
            rel = Path(f"dists/rc/main/binary-{arch}")
            for generation in (first, second, current):
                for name in ("Packages", "Packages.gz"):
                    source = generation / rel / name
                    cached = current / rel / "by-hash/SHA256" / apt.digest(source)
                    self.assertEqual(cached.read_bytes(), source.read_bytes())
            self.assertEqual(len(list((current / rel / "by-hash/SHA256").iterdir())), 6)

    def test_missing_or_reused_package_versions_fail_before_signing(self):
        rc = self.pair("1.0.0~rc.1-1")
        stable = self.pair("1.0.0-1")
        previous = self.snapshot("previous", [stable, rc])
        self.sign.reset_mock()
        for inputs in ([rc], [stable], [self.pair("1.0.0-1", "Description: changed\n"), rc]):
            with self.assertRaisesRegex(ValueError, "published package"):
                self.snapshot("attempt", inputs, previous)
            self.assertFalse((self.base / "attempt").exists())
        self.sign.assert_not_called()

    def test_changed_and_redirected_previous_indexes_fail_before_signing(self):
        inputs = [self.pair("1.0.0-1")]
        previous = self.snapshot("previous", inputs)
        self.sign.reset_mock()
        index = previous / "dists/stable/main/binary-amd64/Packages.gz"
        index.write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "index mismatch"):
            self.snapshot("attempt", inputs, previous)
        index.unlink()
        index.symlink_to(inputs[0] / "SHA256SUMS")
        with self.assertRaisesRegex(ValueError, "unsafe previous index"):
            self.snapshot("attempt", inputs, previous)
        self.sign.assert_not_called()
