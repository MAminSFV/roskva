# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Linux controls for distinguishing a clean child from one known to ignore SIGINT."""
import json
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

from teardown_probe import stop_and_record


@unittest.skipUnless(sys.platform.startswith('linux'), 'requires Linux procfs')
class DeadlineControls(unittest.TestCase):
    def check_child(self, handler, forced):
        code = ('import signal, time, sys\n'
                f'signal.signal(signal.SIGINT, {handler})\n'
                'print("ready", flush=True)\n'
                'while True: signal.pause()\n')
        with tempfile.TemporaryDirectory() as d, subprocess.Popen([sys.executable,'-c',code],stdout=subprocess.PIPE,text=True) as child:
            self.assertEqual(child.stdout.readline().strip(),'ready')
            try:
                self.assertEqual(stop_and_record('control',child,Path(d)),not forced)
            finally:
                if child.poll() is None:
                    child.kill()
            receipt=json.loads((Path(d)/'teardown-control.json').read_bytes())
            self.assertEqual(receipt['forced'],forced)
            self.assertEqual(receipt['returncode'],-signal.SIGKILL if forced else 0)
            self.assertEqual(receipt['samples'][0]['threads'][0]['tid'],child.pid)
            if forced:
                self.assertGreaterEqual(receipt['deadline_expired_monotonic_ns']-receipt['send_return_monotonic_ns'],6_000_000_000)
                self.assertTrue(any(s['monotonic_ns']-receipt['send_begin_monotonic_ns']>=5_800_000_000 and s['threads'] for s in receipt['samples']))
                self.assertTrue(all(int(s['threads'][0]['SigIgn'],16)&(1<<(signal.SIGINT-1)) for s in receipt['samples'] if s['threads']))

    def test_clean(self):
        self.check_child('lambda *_: sys.exit(0)',False)

    def test_ignores_sigint(self):
        self.check_child('signal.SIG_IGN',True)


if __name__=='__main__':
    unittest.main()
