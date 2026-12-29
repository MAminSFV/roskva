# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Crash the managed Rust agent under one live Python producer, without ROS."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
from queue import Queue
import secrets
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from roskva_cli import launch, supervision
from shared_io.roskva_wire import Sender
from observer.core import log_record
from qualification.recovery_smoke import Receiver, wait_for


def workload(folder):
    if any(name.startswith("OTEL_EXPORTER_") for name in os.environ) or "ROSKVA_SESSION_ID" in os.environ:
        raise AssertionError("managed workload inherited server settings")
    with (folder / "starts").open("a") as ledger:
        print(os.getpid(), file=ledger, flush=True)
    sender = Sender()
    try:
        for number, phase in enumerate(("before-crash", "after-restart"), 1):
            admitted = sender.emit({
                "type": "callback", "runtime": "rclpy", "boundary": "invoke", "kind": "timer",
                "entity": phase, "process": f"{os.getpid()}-abcd", "invocation": str(number),
                "start_unix_ns": time.time_ns(), "duration_ns": 1000, "outcome": "ok",
            })
            if not admitted:
                raise AssertionError(f"producer could not queue {phase}")
            deadline = time.monotonic() + 30
            while not (folder / phase).exists():
                if (folder / "stop").exists() or time.monotonic() >= deadline:
                    raise RuntimeError("managed recovery check stopped")
                time.sleep(0.02)
    finally:
        sender.close()
    return 17  # The supervisor must preserve the workload's original exit code.


def check_buffer_and_reused_port(agent, env, receiver):
    """Queue a real observer log offline. Reuse that live server's port and token on another launch."""
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

    start = supervision.start
    env = dict(env, ROSKVA_TOKEN=secrets.token_hex(32), ROSKVA_SCOPE="local")
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        sender = Sender()
        stack.callback(sender.close)
        sample = SimpleNamespace(msg="held-before-start", name="wheel", level=30, file="", function="",
                                 line=0, stamp=SimpleNamespace(sec=0, nanosec=123))
        row = log_record(sample, "unknown")
        assert sender.emit(row)
        time.sleep(0.25)
        old = start(stack, [agent, "serve"], {**env, "ROSKVA_SESSION_ID": secrets.token_hex(16)})
        wait_for(receiver, "/v1/logs", sample.msg, timeout=8)
        logs = [log for path, body in receiver.signals if path == "/v1/logs"
                for resource in ExportLogsServiceRequest.FromString(body).resource_logs
                for group in resource.scope_logs for log in group.log_records]
        assert len(logs) == 1 and logs[0].time_unix_nano == 0
        assert logs[0].observed_time_unix_nano == row["observed_unix_ns"]

        def loss_samples():
            return [point.as_int for path, body in receiver.signals if path == "/v1/metrics"
                    for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics
                    for group in resource.scope_metrics for metric in group.metrics
                    if metric.name == "ros2.collection.events" for point in metric.sum.data_points
                    if any(a.key == "reason" and a.value.string_value == "producer_queue_full"
                           for a in point.attributes)]

        with receiver.changed:
            assert receiver.changed.wait_for(lambda: loss_samples()[-1:] == [0], timeout=4)
            assert sender.emit(dict(type="health", reason="producer_queue_full", count=7))
            assert receiver.changed.wait_for(lambda: loss_samples()[-2:] == [7, 7], timeout=5)
        print("PASS: one isolated loss after baseline, exported cumulative count 0 → 7 → 7")

        def slow_server(resources, command, child_env, **kwargs):
            if command != [agent, "serve"]:
                raise AssertionError("started a producer on the pre-existing server")
            return start(resources, [sys.executable, "-c", "import time; time.sleep(10)"], child_env)

        with patch.object(supervision, "start", slow_server):
            try:
                launch.supervise([])
            except RuntimeError as exc:
                assert "session or scope mismatch" in str(exc) and old.poll() is None
            else:
                raise AssertionError("accepted the previous authenticated agent")
        print("PASS: buffered log kept its observation time, same-token and same-scope stale agent refused")


def check(agent):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    original_start = supervision.start
    servers = Queue()

    def record_start(stack, command, env, **kwargs):
        child = original_start(stack, command, env, **kwargs)
        if command == [agent, "serve"]:
            servers.put((child, env["ROSKVA_TOKEN"], env["ROSKVA_SESSION_ID"]))
        return child

    with ExitStack() as stack:
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        # Substitute only the ROS-dependent observer and launch command. The
        # supervisor, status checks, agent, producer and OTLP requests are real.
        (folder / "observer.py").write_text("import time\ntime.sleep(60)\n")
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver))
        receiver.changed, receiver.signals = threading.Condition(), []
        threading.Thread(target=receiver.serve_forever, daemon=True).start()
        stack.callback(receiver.shutdown)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        env = dict(PATH=os.environ["PATH"], ROSKVA_PORT=str(port), NO_PROXY="127.0.0.1",
                   OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}")
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        stack.enter_context(patch.object(supervision, "AGENT", agent))
        check_buffer_and_reused_port(agent, env, receiver)
        with receiver.changed:
            receiver.signals.clear()
        stack.enter_context(patch.object(launch, "ROOT", folder))
        stack.enter_context(patch.object(supervision, "start", record_start))
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
        job = pool.submit(launch.supervise, [], launch_command=[
            sys.executable, "-B", str(Path(__file__).resolve()), "--workload", str(folder)])
        try:
            first, token, session = servers.get(timeout=8)
            wait_for(receiver, "/v1/traces", "before-crash")
            first.kill()
            replacement, next_token, next_session = servers.get(timeout=8)
            if first.pid == replacement.pid or session == next_session or token != next_token:
                raise AssertionError("expected a new server process and session using the same token")
            wait_for(receiver, "/v1/metrics", "producer_connection_gap", timeout=8)
            (folder / "before-crash").touch()
            wait_for(receiver, "/v1/traces", "after-restart", timeout=8)
            (folder / "after-restart").touch()
            if job.result(timeout=12) != 17:
                raise AssertionError("supervisor lost the workload exit code")
        finally:
            (folder / "stop").touch()
        if not servers.empty() or first.poll() is None or replacement.poll() is None:
            raise AssertionError("unexpected agent start or incomplete supervisor cleanup")
        pid, = (folder / "starts").read_text().splitlines()
        seen = []
        for path, body in receiver.signals:
            if path != "/v1/traces":
                continue
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        attrs = {a.key: a.value.string_value for a in span.attributes}
                        seen.append((attrs["ros2.process.instance"], attrs["ros2.entity"]))
        if seen != [(f"{pid}-abcd", phase) for phase in ("before-crash", "after-restart")]:
            raise AssertionError(f"expected one span in each phase for PID {pid}, got {seen}")
        print("PASS: single workload PID, renewed agent session, same credentials, gap and fresh OTLP span")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--agent", type=Path)
    mode.add_argument("--workload", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.workload:
        sys.exit(workload(args.workload))
    check(args.agent.resolve())
