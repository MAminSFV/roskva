# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise the controlled SIGTERM protocol with synthetic child-process evidence."""
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import platform
import runpy
import signal
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
with patch.object(sys, 'path', [str(ROOT / 'qualification'), *sys.path]):
    import ros_userland_shutdown_location as trial
    from ros_userland_shutdown_audit import audit


class ShutdownControls(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / 'cases'
        self.archive = self.root / 'test.zip'

    def exercise(self, product, profile, env, case, *, launch, termination, shutdown_probe):
        self.assertEqual(termination, signal.SIGTERM)
        prefix = shutdown_probe.command_prefix(case)
        _, flag, fixture, site, directory = prefix
        self.assertEqual((flag, directory), ('--probe', str(case)))
        self.assertEqual(case.name, f'{fixture}-{site}-{launch}')
        wheel = product / 'examples/wheel-controller/controller.py'
        entry = trial.entry_point(fixture, wheel)
        failed = fixture == 'reference' and site == 'constructor'
        command = ['python'] + (['launch/roskva.py', 'run', '--strict'] if launch == 'automatic' else [])
        trial.save(case / 'command.json', [*command, *prefix, str(wheel)])
        trial.save(case / 'at-location.json', {
            'pid': 7, 'context_ok': True, 'monotonic_ns': 1, 'statement': trial.SITES[site],
            'entry_sha256': trial.sha(entry)})
        trial.save(case / 'release.json', {'pid': 7, 'context_ok': False, 'monotonic_ns': 2})
        trial.save(case / 'wheel-witness.json', {'wheel_pid': 7, 'reply': 42, 'published_tick': 71,
                                               'observed_feedback': [71]})
        trial.save(case / 'shutdown.json', {'exit_code': int(failed), 'signal': 'SIGTERM',
                                            'sent_to_running_process': True, 'forced': False})
        (case / 'wheel.log').write_text('wait_set = _rclpy.WaitSet(\nRCLError: failed to initialize wait set\n'
                                       if failed else '')

    def capture(self, kind, product, profile, case, **settings):
        case.mkdir()
        self.exercise(product, profile, {}, case, **settings)
        trial.save(case / 'packet-counts.json', {'/v1/traces': 1, '/v1/metrics': 1})

    def run_campaign(self):
        files = {'roskva-agent': b'fixture'}
        for name in ('examples/wheel-controller/controller.py', 'qualification/ros_userland_shutdown_reference.py'):
            files[name] = (ROOT / name).read_bytes()
        with ZipFile(self.archive, 'w') as archive:
            for name, data in files.items():
                archive.writestr(name, data)
            archive.writestr('manifest.json', json.dumps({'arch': 'x86_64', 'sha256': {
                name: hashlib.sha256(data).hexdigest() for name, data in files.items()}}))
        with patch.object(platform, 'machine', return_value='x86_64'), patch.dict(os.environ), \
                patch.object(trial, 'exercise_callbacks', self.exercise), patch.object(trial, 'capture', self.capture), \
                patch('builtins.print'):
            self.assertEqual(trial.campaign(self.archive, self.out), 0)
        self.assertEqual(audit(self.out)['verdict'], 'pass')

    def test_only_the_reference_propagates_a_shutdown_wait_set_error(self):
        class RCLError(Exception):
            pass

        class Node:
            def __init__(self, *args, **kwargs):
                self.context = SimpleNamespace(ok=lambda: False)

            create_publisher = create_subscription = create_timer = create_service = Mock()
            destroy_node = Mock()

        wheel = ROOT / trial.WHEEL
        modules = {
            'rclpy': SimpleNamespace(init=nullcontext, spin=Mock(side_effect=RCLError('invalid context'))),
            'rclpy.executors': SimpleNamespace(ExternalShutdownException=InterruptedError),
            'rclpy.node': SimpleNamespace(Node=Node),
            'rclpy.impl.implementation_singleton': SimpleNamespace(rclpy_implementation=SimpleNamespace(RCLError=RCLError)),
            'example_interfaces.srv': SimpleNamespace(AddTwoInts=object),
            'std_msgs.msg': SimpleNamespace(Int64=int),
        }
        with patch.dict(sys.modules, modules), patch.object(sys, 'path', [str(wheel.parent), *sys.path]):
            runpy.run_path(str(trial.entry_point('shipped', wheel)), run_name='__main__')
            with self.assertRaisesRegex(RCLError, 'invalid context'):
                runpy.run_path(str(trial.entry_point('reference', wheel)), run_name='__main__')
            self.assertEqual(Node.destroy_node.call_count, 2)

    def test_reference_failure_and_shipped_clean_shutdown_are_both_mandatory(self):
        self.run_campaign()
        self.assertEqual(len(audit(self.out)['checks']), 8)
        for mode in ('stock', 'automatic'):
            self.reject(f'reference-constructor-{mode}/shutdown.json', exit_code=0)
            self.reject(f'shipped-constructor-{mode}/shutdown.json', exit_code=1)
            self.reject(f'shipped-loop-{mode}/shutdown.json', forced=True)
            self.reject(f'reference-loop-{mode}/release.json', context_ok=True)

    def test_reject_incomplete_cases_substituted_entry_and_lost_export(self):
        self.run_campaign()
        self.reject('shipped-loop-automatic/packet-counts.json', **{'/v1/traces': 0})
        self.reject('reference-constructor-automatic/shutdown.json', signal='SIGINT')
        self.reject('shipped-constructor-stock/at-location.json', statement='wrong location')
        self.reject('reference-constructor-stock/at-location.json', entry_sha256='0' * 64)
        plan = self.out / 'plan.json'
        data = json.loads(plan.read_bytes())
        data['case_order'].pop()
        plan.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            audit(self.out)

    def reject(self, path, **changes):
        path = self.out / path
        content = path.read_bytes()
        path.write_text(json.dumps({**json.loads(content), **changes}))
        try:
            self.assertEqual(audit(self.out)['verdict'], 'fail')
        finally:
            path.write_bytes(content)
