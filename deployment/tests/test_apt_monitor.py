# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise the public monitor offline with generated indexes and a simulated verifier."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from deployment.apt import monitor, repository


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 1, tzinfo=timezone.utc)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        records = {arch: {"1~rc.1-1": f"Architecture: {arch}\n"} for arch in repository.ARCHES}
        with patch.object(repository, "datetime") as clock:
            clock.now.return_value = self.now
            self.suite = repository.write_indexes(self.root, records, "rc")
        self.release = self.suite / "Release"
        (self.suite / "InRelease").write_bytes(self.release.read_bytes())
        (self.suite / "Release.gpg").write_bytes(b"detached")
        (self.root / "roskva.gpg").write_bytes(b"fixture")
        self.enterContext(patch.object(monitor, "KEY_SHA256", sha256(b"fixture").hexdigest()))
        self.gpgv = self.enterContext(patch.object(monitor.subprocess, "run", side_effect=self.verify))

    def verify(self, cmd, cwd, check, capture_output):
        self.assertTrue(check and capture_output)
        self.assertEqual(cmd[:5], ["gpgv", "--keyring", cwd / "roskva.gpg", "--status-fd", "2"])
        self.assertEqual((cwd / "roskva.gpg").read_bytes(), b"fixture")
        data = b""
        if cmd[-1] == "InRelease":
            self.assertEqual(cmd[5:], ["--output", "-", "InRelease"])
            data = (cwd / "InRelease").read_bytes()
        else:
            self.assertEqual(cmd[5:], ["Release.gpg", "Release"])
        return subprocess.CompletedProcess(cmd, 0, data, b"[GNUPG:] VALIDSIG test")

    def check(self, **elapsed):
        monitor.check(lambda name: (self.root / name).read_bytes(), "rc", self.now + timedelta(**elapsed))

    def test_renewal_deadline_critical_and_expired(self):
        self.check(days=21, seconds=-1)
        self.assertEqual(self.gpgv.call_count, 2)
        for days, status in [(21, "renewal due"), (23, "critical"), (30, "expired"), (31, "expired")]:
            with self.subTest(days=days), self.assertRaisesRegex(ValueError, status):
                self.check(days=days)
        with self.assertRaisesRegex(ValueError, "validity window"):
            self.check(seconds=-11)

    def test_pinned_key_and_both_signatures_are_mandatory(self):
        with patch.object(monitor, "KEY_SHA256", "0" * 64), self.assertRaisesRegex(ValueError, "trusted pin"):
            self.check()
        self.gpgv.assert_not_called()
        for status in [b"", b"[GNUPG:] EXPKEYSIG test\n[GNUPG:] VALIDSIG test"]:
            self.gpgv.side_effect = [subprocess.CompletedProcess([], 0, b"", status)]
            with self.assertRaisesRegex(ValueError, "signature"):
                self.check()
        self.gpgv.side_effect = [subprocess.CompletedProcess([], 0, b"", b"[GNUPG:] VALIDSIG test"),
                                subprocess.CalledProcessError(1, "gpgv")]
        with self.assertRaises(subprocess.CalledProcessError):
            self.check()

    def test_signed_views_must_agree(self):
        self.release.write_bytes(b"different")
        with self.assertRaisesRegex(ValueError, "differ"):
            self.check()

    def test_invalid_or_ambiguous_metadata_is_rejected(self):
        data = self.release.read_bytes()
        for before, after in [(b"Date:", b"Date: invalid\nDate:"), (b"Suite: rc", b"Suite: stable"),
                              (b"Valid-Until:", b"Other:"), (b"Valid-Until:", b"Valid-Until: bogus"),
                              (b"31 Oct 2026 00", b"31 Oct 2026 01"), (b"By-Hash: yes", b"By-Hash: no"),
                              (b"SHA256:", b"Other:"), (b"main/binary-arm64", b"../binary-arm64")]:
            with self.subTest(after=after), self.assertRaises(ValueError):
                self.assertIn(before, data)
                for name in ("InRelease", "Release"):
                    (self.suite / name).write_bytes(data.replace(before, after))
                self.check()

    def test_missing_or_modified_by_hash_file_fails_for_both_architectures(self):
        for arch in repository.ARCHES:
            index = next((self.suite / f"main/binary-{arch}/by-hash/SHA256").iterdir())
            data = index.read_bytes()
            index.write_bytes(b"!" * len(data))
            with self.assertRaisesRegex(ValueError, "by-hash"):
                self.check()
            index.unlink()
            with self.assertRaises(FileNotFoundError):
                self.check()
            index.write_bytes(data)
