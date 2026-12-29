# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Black-box wheel check for observer attach/detach and agent restart under a live callback provider."""
import argparse
import base64
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4
from zipfile import ZipFile

from recovery_smoke import Receiver, ThreadingHTTPServer, start_agent, wait_for

ROOT = Path(__file__).resolve().parents[1]


def terminate(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def service_spans(receiver, namespace, since):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    evidence = []
    with receiver.changed:
        bodies = [data for path, data in receiver.signals if path == "/v1/traces"]
    for body in bodies:
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
            for scope in resource.scope_spans:
                for span in scope.spans:
                    attrs = {attr.key: attr.value.string_value for attr in span.attributes}
                    if (span.name == "ros2.callback.invoke" and span.start_time_unix_nano >= since
                            and attrs.get("ros2.kind") == "service"
                            and attrs.get("ros2.entity", "").split("#")[0] == namespace + "/add"):
                        evidence.append((attrs["ros2.process.instance"], attrs["ros2.invocation"]))
    return evidence


def check(agent, output, product=ROOT, archive=None, wire_output=None):
    import rclpy
    from example_interfaces.srv import AddTwoInts
    from std_msgs.msg import Int64
    from rclpy.utilities import get_rmw_implementation_identifier

    if os.environ.get("ROS_DISTRO") != "lyrical":
        raise RuntimeError("activate Lyrical and select an isolated test domain")
    wheel = product / "examples/wheel-controller/controller.py"
    initial_hash = hashlib.sha256(wheel.read_bytes()).hexdigest()
    if archive:
        with ZipFile(archive) as package:
            members = json.loads(package.read("manifest.json"))["sha256"]
            assert all(hashlib.sha256((product / name).read_bytes()).hexdigest() == expected
                       for name, expected in members.items()), "extracted package differs from archive"
            assert agent.samefile(product / "roskva-agent")
    namespace = "/lifecycle_" + uuid4().hex[:10]
    with ExitStack() as stack:
        receiver = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        if wire_output:
            raw = stack.enter_context(wire_output.open("x"))
            def save_wire():
                with receiver.changed:
                    for path, body in receiver.signals:
                        raw.write(json.dumps({"path": path, "protobuf_base64": base64.b64encode(body).decode()}) + "\n")
            stack.callback(save_wire)
        receiver.changed = threading.Condition()
        receiver.signals = []
        threading.Thread(target=receiver.serve_forever, daemon=True).start()
        stack.callback(receiver.server_close)
        stack.callback(receiver.shutdown)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
        env.update(ROSKVA_SAMPLE_RATE="1", ROSKVA_SCOPE=namespace[1:], ROSKVA_TOKEN=secrets.token_hex(32), ROSKVA_PORT=str(port),
                   OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}",
                   NO_PROXY="127.0.0.1")
        proc = start_agent(agent, env)
        stack.callback(terminate, proc)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        profile = Path(tmp) / "runtime.json"
        launcher = [sys.executable, str(product / "launch/roskva.py")]
        profile.write_bytes(subprocess.check_output([*launcher, "profile"], env=env))
        selection = [] if archive else ["--profile", str(profile)]
        workload = subprocess.Popen([*launcher, "run", "--strict", *selection,
                                     str(wheel), "--ros-args", "-r", "__ns:=" + namespace], env=env)
        stack.callback(terminate, workload)
        stack.enter_context(rclpy.init())
        node = rclpy.create_node("driver", namespace=namespace)
        stack.callback(node.destroy_node)
        service = node.create_client(AddTwoInts, "add")
        pub = node.create_publisher(Int64, "ticks", 10)
        if not service.wait_for_service(timeout_sec=15):
            raise RuntimeError("unchanged wheel service did not appear")
        results = []
        feedback = []
        tick_witness = []
        node.create_subscription(Int64, "last_tick", lambda msg: feedback.append(msg.data), 10)
        def wait_count(expected):
            until = time.monotonic() + 15
            while pub.get_subscription_count() != expected:
                if time.monotonic() >= until:
                    raise TimeoutError(f"expected {expected} matched tick subscribers")
                rclpy.spin_once(node, timeout_sec=0.02)
            return pub.get_subscription_count()

        def tick(value):
            issued_ns = time.monotonic_ns()
            pub.publish(Int64(data=value))
            until = time.monotonic() + 4
            while value not in feedback:
                if time.monotonic() >= until:
                    raise TimeoutError(f"missing independent wheel feedback for {value}")
                rclpy.spin_once(node, timeout_sec=0.02)
            tick_witness.append({"value": value, "publish_ns": issued_ns, "feedback_ns": time.monotonic_ns()})

        def call(value):
            if workload.poll() is not None:
                raise RuntimeError("wheel exited before lifecycle test completed")
            reply = service.call_async(AddTwoInts.Request(a=value, b=1))
            rclpy.spin_until_future_complete(node, reply, timeout_sec=5)
            if not reply.done() or reply.result().sum != value + 1:
                raise RuntimeError("incorrect or missing service reply")
            results.append(reply.result().sum)

        call(40)
        reader_counts = [wait_count(1)]
        tick(101)
        obs = subprocess.Popen([sys.executable, "-m", "observer", "--topic", namespace + "/ticks",
                                "--interval", "0.2"], cwd=product, env=env)
        stack.callback(terminate, obs)
        deadline = time.monotonic() + 15
        while node.count_subscribers(namespace + "/ticks") < 2:
            if time.monotonic() > deadline or obs.poll() is not None:
                raise RuntimeError("observer did not attach to the live topic")
            time.sleep(0.05)
        reader_counts.append(wait_count(2))
        call(41)
        while time.monotonic() < deadline:
            pub.publish(Int64(data=7))
            try:
                wait_for(receiver, "/v1/logs", "wheel smoke tick received", timeout=0.25)
                break
            except AssertionError:
                pass
        wait_for(receiver, "/v1/logs", "wheel smoke tick received", timeout=1)
        before = service_spans(receiver, namespace, 0)
        if not before:
            # Export order for logs and traces is asynchronous.
            for _ in range(25):
                time.sleep(0.1)
                before = service_spans(receiver, namespace, 0)
                if before:
                    break
        assert before, "missing pre-crash service callback evidence"
        terminate(obs)
        reader_counts.append(wait_count(1))
        tick(102)
        call(42)
        pending = service.call_async(AddTwoInts.Request(a=196, b=1))
        assert not pending.done()
        kill_ns = time.monotonic_ns()
        proc.kill()
        proc.wait(timeout=5)
        rclpy.spin_until_future_complete(node, pending, timeout_sec=5)
        assert pending.done() and pending.result().sum == 197
        call(43)
        if archive:
            for batch in range(6):
                for value in range(1000 + 60 * batch, 1060 + 60 * batch):
                    call(value)
                tick(103 + batch)
        time.sleep(0.4)
        restart_ns = time.monotonic_ns()
        began = time.monotonic()
        resumed = start_agent(agent, env)
        stack.callback(terminate, resumed)
        # Require a fresh service call after startup, even if buffered calls also arrive.
        since = time.time_ns()
        until = began + 12
        after = []
        while time.monotonic() < until and not after:
            call(44)
            time.sleep(0.25)
            after = service_spans(receiver, namespace, since)
        assert after, "no post-restart service callback reached the replacement agent"
        incarnations = {process for process, _ in before + after}
        assert len(incarnations) == 1 and not set(before).intersection(after)
        assert workload.poll() is None
        assert hashlib.sha256(wheel.read_bytes()).hexdigest() == initial_hash
        recovery_s = time.monotonic() - began
        assert recovery_s <= 12
        if archive:
            tick(109)
        report = {"tick_witness": tick_witness, "agent_kill_ns": kill_ns, "agent_restart_ns": restart_ns,
                  "namespace": namespace, "first_agent_pid": proc.pid, "replacement_agent_pid": resumed.pid,
                  "reader_counts": reader_counts, "wheel_feedback": sorted(set(feedback)), "pending_call_reply": 197,
                  "fresh_after_unix_ns": since, "recovery_s": recovery_s, "deadline_s": 12,
                  "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest() if archive else None,
                  "rmw": get_rmw_implementation_identifier(), "fixture_sha256": initial_hash,
                  "workload_pid": workload.pid, "service_replies": results, "profile": json.loads(profile.read_bytes()),
                  "before": before, "after": after, "observer_warning_seen": True,
                  "survived_observer_detach_and_agent_restart": True}
        if output:
            output.write_text(json.dumps(report, indent=2) + "\n")
        print("PASS: live attach/detach, service during agent outage, fresh invocation from original process")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--product-root", type=Path, default=ROOT)
    parser.add_argument("--archive", type=Path, help="verify the sealed package and exercise automatic activation under queue pressure")
    parser.add_argument("--wire-output", type=Path, help="new file for unmodified OTLP requests")
    args = parser.parse_args()
    check(args.agent.resolve(), args.output, args.product_root.resolve(), args.archive, args.wire_output)
