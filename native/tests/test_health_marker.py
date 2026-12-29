# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise the handler and nested qualification markers without a live ROS installation."""
import io
import json
import unittest
from unittest.mock import Mock

from evidence import send_health_marker


class HealthMarkerTest(unittest.TestCase):
    def test_authentication_precedes_trial_marker(self):
        peer = Mock()

        def reply(mode):
            self.assertEqual(mode, "rb")
            peer.sendall.assert_called_once_with(b"qualification-token\n")
            return io.BytesIO(b"OK\n")

        peer.makefile.side_effect = reply
        send_health_marker(peer, "qualification-token", "handler_trial_started")
        self.assertEqual(peer.sendall.call_count, 2)
        line, = peer.sendall.call_args.args
        self.assertTrue(line.endswith(b"\n"))
        self.assertEqual(json.loads(line), {"type": "health", "reason": "handler_trial_started", "count": 1})

    def test_unconfirmed_connection_never_receives_event(self):
        for response in (b"", b"OK", b"NO\n"):
            with self.subTest(response=response):
                peer = Mock()
                peer.makefile.return_value = io.BytesIO(response)
                with self.assertRaises(ConnectionError):
                    send_health_marker(peer, "qualification-token", "nested_trial_drained")
                peer.sendall.assert_called_once_with(b"qualification-token\n")
