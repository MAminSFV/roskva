# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Fixed, authenticated input bursts for the private timing harness and its loopback agent."""
from contextlib import ExitStack
import json
import socket
import threading
import time

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest


STREAMS = 4
FRAMES_PER_STREAM = 1024
PERIOD_NS = 100_000_000
MAX_ROUNDS = 80
ADMISSION = "timing_fixture_input"
FENCE = "timing_fixture_drained"
FRAME = json.dumps({"type": "health", "reason": ADMISSION, "count": 1}, separators=(",", ":")).encode() + b"\n"
BURST = FRAME * FRAMES_PER_STREAM


def timer_samples(receiver):
    with receiver.changed:
        blobs = [body for path, body in receiver.signals if path == "/v1/traces"]
    result = []
    for body in blobs:
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
            for scope in resource.scope_spans:
                for span in scope.spans:
                    if span.name != "ros2.callback.invoke":
                        continue
                    attrs = {a.key: a.value.string_value for a in span.attributes}
                    if attrs.get("ros2.kind") == "timer" and attrs.get("ros2.runtime") == "rclpy":
                        result.append({"process": attrs["ros2.process.instance"], "entity": attrs["ros2.entity"],
                                       "invocation": attrs["ros2.invocation"], "start": span.start_time_unix_nano,
                                       "end": span.end_time_unix_nano})
    return result


class InputPressure:
    def __init__(self, env, receiver, periods, steady_ns, start_event=None):
        self.env = env
        self.receiver = receiver
        self.now = steady_ns
        self.periods = periods
        # Cover approximately 40% of the 100 Hz grid, leaving a recovery tail.
        self.rounds = min(MAX_ROUNDS, max(1, (periods + 12) // 25))
        self.sessions = 0
        self.offered = 0
        self.bursts = []
        self.end_unix = 0
        self.before = None
        self.start_event = start_event
        self.error = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="timing-input-fixture", daemon=True)

    def _authenticated(self, stack):
        peer = stack.enter_context(socket.create_connection(("127.0.0.1", int(self.env["ROSKVA_PORT"])), timeout=2))
        # Unbuffered reads: the remaining socket will receive the EOF following shutdown.
        peer.sendall(self.env["ROSKVA_TOKEN"].encode("ascii") + b"\n")
        reply = b""
        while len(reply) < 3:
            part = peer.recv(3 - len(reply))
            if not part:
                break
            reply += part
        if reply != b"OK\n":
            raise RuntimeError("private local agent rejected timing input")
        return peer

    def _run(self):
        try:
            with ExitStack() as stack:
                peers = [self._authenticated(stack) for _ in range(STREAMS)]
                self.sessions = len(peers)
                until = time.monotonic() + 20
                if self.start_event is not None:
                    if not self.start_event.wait(20):
                        raise TimeoutError("pressure start signal")
                else:
                    while not self.stop.is_set() and time.monotonic() < until:
                        spans = timer_samples(self.receiver)
                        if spans:
                            self.before = spans[-1]
                            break
                        self.stop.wait(0.05)
                    if self.before is None:
                        raise RuntimeError("no exported timer invocation before pressure")
                schedule = time.monotonic_ns()
                for index in range(self.rounds):
                    wait = max(0, (schedule + index * PERIOD_NS - time.monotonic_ns()) / 1e9)
                    if self.stop.wait(wait):
                        raise RuntimeError("pressure interrupted")
                    start = self.now()
                    for peer in peers:
                        peer.sendall(BURST)
                        self.offered += FRAMES_PER_STREAM
                    self.bursts.append([start, self.now()])
                # The Rust input reader closes each socket only after consuming its final line.
                for peer in peers:
                    peer.shutdown(socket.SHUT_WR)
                for peer in peers:
                    if peer.recv(1) != b"":
                        raise RuntimeError("unexpected agent data after pressure")
                self.end_unix = time.time_ns()
                # This marker enters the one agent's queue after every pressure input
                # decision. Let the small admitted backlog drain before sending it.
                if not self.stop.wait(0.2):
                    fence = self._authenticated(stack)
                    fence.sendall(json.dumps({"type": "health", "reason": FENCE, "count": 1}).encode() + b"\n")
        except (OSError, RuntimeError, ValueError) as exc:
            self.error = str(exc)

    def close(self):
        self.stop.set()
        self.thread.join(timeout=10)

    def finish(self, witness, metric_values):
        self.thread.join(timeout=3)
        if self.thread.is_alive():
            self.close()
        def total(reason):
            return max(metric_values(self.receiver, "ros2.collection.events", {"reason": reason}), default=0)
        deadline = time.monotonic() + 5
        while self.error is None and time.monotonic() < deadline:
            if total(FENCE) and total("input_full"):
                break
            time.sleep(0.1)
        admitted = total(ADMISSION)
        missing = self.offered - admitted
        dropped = total("input_full")
        first = witness.get("first_release_ns", 0)
        last = first + witness.get("period_ns", 0) * (self.periods - 1)
        overlapping = [b for b in self.bursts if first <= b[0] <= b[1] <= last]
        in_pressure = [r for r in witness.get("rows", []) if self.bursts and self.bursts[0][0] <= r[1] <= self.bursts[-1][1]]
        spans = timer_samples(self.receiver)
        fresh = [s for s in spans if self.before and s["process"] == self.before["process"]
                 and s["entity"] == self.before["entity"] and s["invocation"] != self.before["invocation"]
                 and self.end_unix > 0 and s["start"] > self.end_unix]
        checks = {"authenticated_input_sessions": self.sessions == STREAMS,
                  "complete_finite_pressure": self.error is None and len(self.bursts) == self.rounds,
                  "all_bursts_inside_wheel_grid": len(overlapping) == self.rounds,
                  "independent_wheel_callbacks_during_pressure": bool(in_pressure),
                  "admission_and_positive_known_drops": total(FENCE) == 1 and 0 < admitted < self.offered
                     and 0 < missing <= dropped,
                  "fresh_wheel_timer_export_after_pressure": bool(fresh)}
        return checks, {"stream_count": self.sessions, "frames_per_stream_per_round": FRAMES_PER_STREAM,
                        "round_period_ns": PERIOD_NS, "rounds_planned": self.rounds, "hard_round_cap": MAX_ROUNDS,
                        "offered_frames": self.offered, "payload_bytes_offered": self.offered * len(FRAME),
                        "pressure_frames_admitted": admitted, "pressure_frames_missing_at_fence": missing,
                        "agent_input_full_all_streams": dropped, "post_drain_fence_count": total(FENCE),
                        "pressure_bursts_ros_steady_ns": self.bursts, "wheel_grid_bounds_ros_steady_ns": [first, last],
                        "fully_overlapping_bursts": len(overlapping), "witnessed_callbacks_in_pressure": len(in_pressure),
                        "pressure_drained_unix_ns": self.end_unix, "pre_pressure_timer_span": self.before,
                        "first_fresh_timer_span": min(fresh, key=lambda r: r["start"]) if fresh else None,
                        "error": self.error}
