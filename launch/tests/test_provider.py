# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
import asyncio
import inspect
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

LAUNCH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LAUNCH))
sys.path.insert(0, str(LAUNCH.parent))
import rclpy_provider
from shared_io.roskva_wire import Sender


async def await_or_execute(callback, *args):
    if inspect.iscoroutinefunction(callback):
        return await callback(*args)
    return callback(*args)


class Executor:
    def _take_timer(self, tmr):
        if hasattr(tmr.timer, "handle"):
            with tmr.handle:
                tmr.handle.call_timer_with_info()
        async def _execute():
            if tmr.callback:
                return await await_or_execute(tmr.callback)
        return _execute

    def _take_service(self, srv):
        async def _execute():
            return await await_or_execute(srv.callback, 12)
        return _execute

    def _take_subscription(self, sub):
        async def _execute():
            return await await_or_execute(sub.callback, "secret-message")
        return _execute


class Entity:
    topic_name = "/toy/ticks"
    srv_name = "requested_name"
    service_name = "/toy/remapped_service"


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sender = Mock()
        self.sender.emit.return_value = True
        self.original = await_or_execute
        self.original_timer = Executor._take_timer
        rclpy_provider.install(sys.modules[__name__], self.sender, deadline_ns=50)
        self.fixture = Executor()

    def tearDown(self):
        global await_or_execute
        await_or_execute = self.original
        Executor._take_timer = self.original_timer

    async def test_pause_after_reading_ros_clock_counts_toward_deadline(self):
        from unittest.mock import MagicMock
        timer = Entity()
        timer.handle = MagicMock()
        timer.handle.call_timer_with_info.return_value = dict(expected_call_time=100, actual_call_time=105)
        timer.clock = Mock()
        timer.clock.clock_type.name = "STEADY_TIME"
        now = 110

        def read_clock():
            nonlocal now
            reading = now
            now += 75  # Descheduled after the ROS clock sampled, before callable entry.
            return Mock(nanoseconds=reading)

        timer.clock.now.side_effect = read_clock
        timer.callback = lambda: now
        with patch.object(rclpy_provider, "time") as clock:
            clock.monotonic_ns.side_effect = lambda: now
            clock.time_ns.return_value = 1000
            self.assertEqual(await self.fixture._take_timer(timer)(), 185)
        event = self.sender.emit.call_args.args[0]
        self.assertEqual(event["duration_ns"], 0)
        self.assertEqual(event["timer"], {"start_delay_ns": 85, "deadline_ns": 50})

    @patch.object(rclpy_provider, "time")
    async def test_timer_schedule_belongs_to_take_even_if_completion_order_changes(self, clock):
        clock.monotonic_ns.return_value = 120
        clock.time_ns.return_value = 1000
        from unittest.mock import MagicMock
        timer = Entity()
        timer.callback = lambda: 42
        timer.clock = Mock()
        timer.clock.clock_type.name = "STEADY_TIME"
        timer.clock.now.return_value.nanoseconds = 120
        timer.handle = MagicMock()
        timer.handle.call_timer_with_info.side_effect = [
            dict(expected_call_time=t, actual_call_time=t+1) for t in [10, 100, 110, 125, 110]]
        first, second = self.fixture._take_timer(timer), self.fixture._take_timer(timer)
        self.assertEqual(await second(), 42)
        await first()
        timer.clock.clock_type.name = "ROS_TIME"
        await self.fixture._take_timer(timer)()
        timer.clock.clock_type.name = "STEADY_TIME"
        await self.fixture._take_timer(timer)()
        timer.clock.now.return_value.nanoseconds = 999  # incompatible epoch
        await self.fixture._take_timer(timer)()
        events = [c.args[0] for c in self.sender.emit.call_args_list]
        self.assertEqual([e.get("timer") for e in events], [
            {"start_delay_ns": 20, "deadline_ns": 50},
            {"start_delay_ns": 110, "deadline_ns": 50}, None, None, None])
        self.assertEqual(len({e["entity"] for e in events}), 1)
        self.assertEqual(timer.handle.call_timer_with_info.call_count, 5)

    async def test_subscription_and_service_preserve_results_and_args(self):
        entity = Entity()
        entity.callback = lambda msg: msg.upper()
        self.assertEqual(await self.fixture._take_subscription(entity)(), "SECRET-MESSAGE")
        record = self.sender.emit.call_args.args[0]
        self.assertEqual((record['kind'], record['boundary']), ('subscription', 'invoke'))
        self.assertNotIn("secret-message", json.dumps(record))
        entity.callback = lambda n: n + 30
        self.assertEqual(await self.fixture._take_service(entity)(), 42)
        self.assertEqual(self.sender.emit.call_args.args[0]['entity'].split('#')[0], '/toy/remapped_service')

    async def test_exceptions_survive_broken_telemetry(self):
        error = ValueError("test")
        entity = Entity()
        entity.callback = Mock(side_effect=error)
        self.sender.emit.side_effect = RuntimeError("transport failed")
        with self.assertRaises(ValueError) as raised:
            await self.fixture._take_timer(entity)()
        self.assertIs(raised.exception, error)
        self.assertEqual(self.sender.emit.call_args.args[0]['outcome'], 'error')

    async def test_skipped_and_other_dispatches(self):
        entity = Entity()
        entity.callback = None
        await self.fixture._take_timer(entity)()
        self.assertEqual(await await_or_execute(lambda: 7), 7)
        self.sender.emit.assert_not_called()

    async def test_overlapping_coroutines_and_cancellation(self):
        entity = Entity()
        pause = asyncio.Event()
        entity.callback = pause.wait
        one = asyncio.create_task(self.fixture._take_timer(entity)())
        two = asyncio.create_task(self.fixture._take_timer(entity)())
        await asyncio.sleep(0)
        two.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await two
        self.assertFalse(one.done())
        pause.set()
        self.assertTrue(await one)
        records = [c.args[0] for c in self.sender.emit.call_args_list]
        self.assertEqual({r['outcome'] for r in records}, {'ok', 'cancelled'})
        self.assertEqual(len({r['invocation'] for r in records}), 2)
        self.assertEqual(len({r['entity'] for r in records}), 1)


class LaunchTests(unittest.TestCase):
    def test_profile_rejection_and_single_normal_launch(self):
        with tempfile.TemporaryDirectory() as base:
            root = Path(base)
            marker = root / "count"
            target = root / "workload.py"
            target.write_text("import sys\nfrom pathlib import Path\n"
                              "p=Path(sys.argv[1]); p.write_text('started'+(p.read_text() if p.exists() else ''))\n"
                              "sys.exit(43)\n")
            cmd = [sys.executable, str(LAUNCH / "roskva.py"), "run", "--profile",
                   str(root / "absent.json")]
            env = {**os.environ, "ROS_DISTRO": "unknown"}
            strict = subprocess.run([*cmd, "--strict", str(target), str(marker)],
                                    env=env, capture_output=True)
            self.assertEqual(strict.returncode, 78)
            self.assertFalse(marker.exists())
            ordinary = subprocess.run([*cmd, str(target), str(marker)], env=env, capture_output=True)
            self.assertEqual(ordinary.returncode, 43)
            self.assertEqual(marker.read_text(), "started")


class ProviderLayoutTests(unittest.TestCase):
    def test_original_imports_share_provider_state(self):
        import client_service_provider
        from adapters.rclpy import client_service_provider as client, provider

        self.assertIs(rclpy_provider, provider)
        self.assertIs(client_service_provider, client)

    def test_client_preflight_checks_original_manifest_and_library(self):
        from adapters.rclpy import client_service_provider as client

        args = Mock(client_unix_service=["/step"], client_observer_enclave=None)
        manifest = json.dumps({"sha256": {"launch/" + client.LIBRARY: "bad"}}).encode()
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(Path, "read_bytes", autospec=True, side_effect=[manifest, b"fixture"]) as read, \
                self.assertRaisesRegex(ValueError, "provider digest mismatch"):
            client.preflight(args)
        self.assertEqual([call.args[0] for call in read.call_args_list],
                         [LAUNCH.parent / "manifest.json", LAUNCH / client.LIBRARY])

    def test_client_reexec_uses_public_wrapper_and_preserves_preload(self):
        from adapters.rclpy import client_service_provider as client, launcher

        wrapper = Path("/fixture/launch/roskva.py")
        args = ["run", "--strict", "--client-unix-service", "/step", "node.py"]
        modules = {"rclpy": Mock(), "rclpy.executors": Mock()}
        with patch.dict(sys.modules, modules), patch.dict(os.environ, {"LD_PRELOAD": "other.so"}), \
                patch.object(sys, "argv", [str(wrapper), *args]), \
                patch.object(launcher, "identify", return_value={}), \
                patch.object(Path, "glob", return_value=[Mock(read_bytes=lambda: b"{}")]), \
                patch.object(client, "preflight", return_value=(None, 0, ["/step"], 10)), \
                patch.object(os, "execve", side_effect=SystemExit) as reexec, self.assertRaises(SystemExit):
            launcher.main(wrapper=wrapper)
        interpreter, argv, env = reexec.call_args.args
        self.assertEqual(interpreter, sys.executable)
        self.assertEqual(argv, [sys.executable, str(wrapper), *args])
        self.assertEqual(env["LD_PRELOAD"], str(wrapper.resolve().with_name(client.LIBRARY)) + ":other.so")


class SenderTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "uses POSIX descriptor allocation")
    def test_idle_high_descriptor_reconnects_and_delivers(self):
        import fcntl
        import resource
        from contextlib import ExitStack

        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        if 0 < soft <= 1024:
            self.skipTest("requires a file descriptor >= 1024")
        with ExitStack() as stack:
            endpoints = []
            for _ in range(2):
                client, peer = socket.socketpair()
                with client:
                    high = socket.socket(fileno=fcntl.fcntl(client, fcntl.F_DUPFD, 1024))
                stack.enter_context(high)
                stack.enter_context(peer)
                peer.settimeout(3)
                peer.sendall(b"OK\n")
                endpoints.append((high, peer, stack.enter_context(peer.makefile("rb"))))
            first, second = endpoints
            stack.enter_context(patch.object(socket, "create_connection", side_effect=[first[0], second[0]]))
            stack.enter_context(patch.dict(os.environ, {"ROSKVA_TOKEN": "local-only-test-token"}))
            sender = Sender()
            stack.callback(sender.close)
            self.assertEqual(first[2].readline(), b"local-only-test-token\n")
            self.assertEqual(json.loads(first[2].readline())["reason"], "producer_connected")
            first[1].shutdown(socket.SHUT_RDWR)
            self.assertEqual(second[2].readline(), b"local-only-test-token\n")
            self.assertEqual(json.loads(second[2].readline())["reason"], "producer_connected")
            self.assertEqual(json.loads(second[2].readline())["reason"], "producer_connection_gap")
            self.assertTrue(sender.emit({"type": "health", "reason": "recovered", "count": 1}))
            self.assertEqual(json.loads(second[2].readline())["reason"], "recovered")

    def test_auth_and_recovery_after_initial_refusal(self):
        sink = Mock()
        sink.recv.return_value = b"OK\n"
        connected = threading.Event()
        delivered = threading.Event()

        def connect(*args, **kwargs):
            if not connected.is_set():
                raise ConnectionRefusedError()
            return sink

        def consume(line):
            if line.startswith(b'{') and json.loads(line).get("reason") == "fixture":
                delivered.set()

        sink.sendall.side_effect = consume
        with patch.dict(os.environ, {"ROSKVA_TOKEN": "local-only-test-token"}), \
                patch.object(socket, "create_connection", side_effect=connect), \
                patch("select.poll", return_value=None, create=True), \
                patch("select.select", return_value=([], [], [])):
            producer = Sender(capacity=1)
            self.assertTrue(producer.emit({"type": "health", "reason": "fixture", "count": 1}))
            self.assertFalse(producer.emit({"type": "health", "reason": "unused", "count": 1}))
            self.assertFalse(producer.emit({"type": "log", "body": "x" * 32768}))
            connected.set()
            self.assertTrue(delivered.wait(2))
            producer.close()
        sends = [c.args[0] for c in sink.sendall.call_args_list]
        self.assertEqual(sends[0], b"local-only-test-token\n")
        reasons = {json.loads(line)["reason"] for line in sends[1:]}
        self.assertEqual(reasons, {"producer_connected", "producer_queue_full",
                                   "producer_invalid_record", "fixture"})


if __name__ == '__main__':
    unittest.main()
