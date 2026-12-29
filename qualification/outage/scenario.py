# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run one isolated ROS wheel across QoS degradation, an HTTP 503 outage, and live recovery."""
import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time

from records import Trial, value

OPS = 3
INCOMPATIBLE = 12
GATE_S = 16
OUTAGE_S = 8
RECOVERY_S = 12
LOCAL_REFRESH_S = 6.5
SCOPE = "operator-wheel"
PREFIX = "/operator_wheel"
TOPIC = PREFIX + "/ticks"
SERVICE = PREFIX + "/add"


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def save(p, obj):
    p.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")


def wait(spin, predicate, label, timeout=GATE_S):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        spin()
    raise TimeoutError(label)


def topic_state(metrics, n, seen, matched, code):
    def read(name):
        return value(metrics, "ros2.topic." + name, **{"ros2.topic": TOPIC})
    return (read("observed.messages"), read("publishers.visible"), read("publishers.matched"), read("coverage")) == (
        n, seen, matched, code)


def service_count(metrics):
    return value(metrics, "ros2.service.round_trip.duration", **{"ros2.service": SERVICE})


def callbacks(metrics, kind):
    return value(metrics, "ros2.callback.duration", **{"ros2.kind": kind, "ros2.boundary": "ros2.callback.invoke",
                                                       "ros2.runtime": "rclpy"})


def flattened(rows, key):
    return [entry for row in rows for entry in row.get(key, [])]


def source_health(metrics):
    return {r["labels"].get("reason", r["labels"].get("ros2.reason", "")): r["value"] for r in metrics
            if r["name"] == "ros2.collection.events"}


def instantiate(trial, product, env, procs, threads, stock_wheel=False):
    launcher = product / "launch/roskva.py"
    wheel = product / "examples/wheel-controller/controller.py"
    commands = {"agent": [str(product / "roskva-agent"), "serve"],
                "observer": [sys.executable, "-m", "observer", "--interval", "0.2", "--topic-qos", "reliable",
                             "--topic", TOPIC + "=std_msgs/msg/Int64", "--service", SERVICE + "=example_interfaces/srv/AddTwoInts",
                             "--unix-service", SERVICE],
                "wheel": [sys.executable, str(launcher), "run", "--strict", str(wheel), "--ros-args",
                          "-r", "__ns:=" + PREFIX]}
    if stock_wheel:
        commands["wheel"] = [sys.executable, str(wheel), "--ros-args", "-r", "__ns:=" + PREFIX]
    for name, argv in commands.items():
        p = subprocess.Popen(argv, env=env, cwd=product, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        procs[name] = p
        th = threading.Thread(target=trial.observe, args=(name, p.stdout), daemon=True)
        th.start()
        threads.append(th)
        trial.mark("process_start", name=name, pid=p.pid, argv=argv)


def exercise(trial, procs, topic_value, request_value, checks, status, stock_wheel=False):
    import rclpy
    from example_interfaces.srv import AddTwoInts
    from rclpy.clock import Clock, ClockType
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.node import Node
    from rclpy.qos import QoSProfile, ReliabilityPolicy
    from rclpy.service_introspection import ServiceIntrospectionState
    from std_msgs.msg import Int64

    with rclpy.init(args=[]):
        node = Node("independent_driver", namespace=PREFIX)
        executor = SingleThreadedExecutor()
        executor.add_node(node)
        echoes, ticks = [], []
        any_qos = QoSProfile(depth=32, reliability=ReliabilityPolicy.BEST_EFFORT)
        node.create_subscription(Int64, TOPIC, lambda msg: ticks.append(msg.data), any_qos)
        node.create_subscription(Int64, PREFIX + "/last_tick", lambda msg: echoes.append(msg.data), 10)
        reliable = node.create_publisher(Int64, TOPIC, 10)
        service = node.create_client(AddTwoInts, SERVICE)
        clock = Clock(clock_type=ClockType.SYSTEM_TIME)
        service.configure_introspection(clock, QoSProfile(depth=20),
                                        ServiceIntrospectionState.METADATA)
        def spin():
            if any(p.poll() is not None for p in procs.values()):
                raise RuntimeError("a product process exited before the witness completed")
            executor.spin_once(timeout_sec=0.04)

        def call(i):
            # Preserve both operands and the exact original reply only in the independent witness.
            trial.mark("request", id=i, a=request_value, b=i)
            reply = service.call_async(AddTwoInts.Request(a=request_value, b=i))
            wait(spin, reply.done, "original service reply")
            ans = reply.result().sum
            trial.mark("reply", id=i, sum=ans)
            if ans != request_value + i:
                raise RuntimeError("incorrect wheel service reply")

        def tick(val):
            before = len(echoes)
            reliable.publish(Int64(data=val))
            trial.mark("reliable_publish", value=val)
            wait(spin, lambda: val in echoes[before:] and val in ticks, "independent matching wheel feedback")
            trial.mark("wheel_echo", value=val)

        def confirmed(phase, n, srv, visible, matched, code):
            m = trial.metrics(phase)
            return (topic_state(m, n, visible, matched, code) and service_count(m) == srv
                    and callbacks(m, "service") == (0 if stock_wheel else srv)
                    and callbacks(m, "subscription") == (0 if stock_wheel else n))
        try:
            trial.phase_start("warmup")
            wait(spin, lambda: reliable.get_subscription_count() == 3 and service.service_is_ready() and
                 node.count_subscribers(SERVICE + "/_service_event") == 1
                 and topic_state(trial.metrics("warmup"), 0, 1, 1, 1), "reliable observer, witness and wheel")
            # Establish that ROS log delivery works before using a one-shot wheel warning.
            deadline = time.monotonic() + GATE_S
            next_log = 0.0
            while "operator readiness marker" not in flattened(trial.rows("warmup"), "logs"):
                if time.monotonic() > deadline:
                    raise TimeoutError("live ROS log data-plane gate")
                if time.monotonic() >= next_log:
                    node.get_logger().info("operator readiness marker")
                    next_log = time.monotonic() + 0.35
                spin()
            tick(topic_value)
            call(1)
            wait(spin, lambda: confirmed("warmup", 1, 1, 1, 1, 1)
                 and "wheel smoke tick received" in flattened(trial.rows("warmup"), "logs")
                 and any(s["name"] == SERVICE for s in flattened(trial.rows("warmup"), "spans")), "warm-up data-plane gate")
            trial.phase_start("full_idle")
            wait(spin, lambda: confirmed("full_idle", 1, 1, 1, 1, 1), "full but idle coverage")
            trial.mark("idle", reliable_matches=reliable.get_subscription_count(), reliable_tick_count=len(ticks),
                       app_feedback=echoes[-1])

            status("before")
            trial.phase_start("outage")
            started = time.monotonic()
            incompatible = node.create_publisher(Int64, TOPIC, any_qos)
            wait(spin, lambda: incompatible.get_subscription_count() == 1 and reliable.get_subscription_count() == 3
                 and node.count_publishers(TOPIC) == 2, "independent QoS writer discovery")
            for i in range(INCOMPATIBLE):
                value_i = -topic_value - i
                incompatible.publish(Int64(data=value_i))
                wait(spin, lambda: value_i in ticks, "independent best-effort reader missed offered payload")
                trial.mark("incompatible_witness", index=i, value=value_i)
            for i in range(2, OPS + 2):
                call(i)
            trial.mark("partial", visible=node.count_publishers(TOPIC), reliable_matches=reliable.get_subscription_count(),
                       incompatible_matches=incompatible.get_subscription_count(), sent_incompatible=INCOMPATIBLE,
                       wheel_feedback=echoes[-1])
            node.get_logger().warning("operator outage log marker")
            while time.monotonic() < started + OUTAGE_S:
                spin()
            checks["independent_full_and_partial"] = set(echoes) == {topic_value} and len(ticks) == INCOMPATIBLE + 1
            checks["outage_no_accepted_request"] = not trial.rows("outage")
            checks["503_for_each_signal"] = {r["path"] for r in trial.rows("outage", 503)} == {
                "/v1/metrics", "/v1/logs", "/v1/traces"}
            checks["partial_zero_observed_in_rejected_request"] = any(topic_state(r.get("metrics", []), 1, 2, 1, 2)
                                                                       for r in trial.rows("outage", 503))
            status("during")
            trial.phase_start("restored_partial")
            recovery_cutoff = time.monotonic() + RECOVERY_S
            wait(spin, lambda: confirmed("restored_partial", 1, OPS + 1, 2, 1, 2),
                 "accepted cumulative metrics with still-partial coverage", RECOVERY_S)
            node.destroy_publisher(incompatible)
            trial.phase_start("restored_full")
            wait(spin, lambda: confirmed("restored_full", 1, OPS + 1, 1, 1, 1), "restored full metric")
            tick(topic_value + 1)
            call(OPS + 2)
            wait(spin, lambda: confirmed("restored_full", 2, OPS + 2, 1, 1, 1)
                 and "wheel smoke tick received" in flattened(trial.rows("restored_full"), "logs")
                 and any(s["name"] == SERVICE for s in flattened(trial.rows("restored_full"), "spans"))
                 and (stock_wheel or any(s["attrs"].get("ros2.kind") == "service" for s in flattened(trial.rows("restored_full"), "spans"))),
                 "fresh OTLP from original wheel", max(0, recovery_cutoff - time.monotonic()))
            checks["fresh_original_wheel_within_recovery_budget"] = time.monotonic() <= recovery_cutoff
            checks["independent_all_wheel_replies_and_echoes"] = len(ticks) == INCOMPATIBLE + 2 and set(echoes) == {
                topic_value, topic_value + 1}
            checks["upstream_loss_accounting"] = any(source_health(r.get("metrics", [])).get("export_failed", 0) > 0
                                                     for r in trial.rows("restored_full") + trial.rows("restored_partial"))
            status("after")
            # Endpoint changes are reported immediately; count-only notices can
            # be throttled. Keep the wheel and the unchanged readers alive for a
            # separate predeclared local-drain window after scoring OTLP.
            until_local = time.monotonic() + LOCAL_REFRESH_S
            while time.monotonic() < until_local:
                spin()
        finally:
            executor.shutdown()
            node.destroy_node()


def public_diagnostics(trial, snapshots, checks):
    def local(source):
        return [r for r in trial.local if r["source"] == source]
    observer = local("observer")
    config = []
    counts = []
    for row in observer:
        try:
            obj = json.loads(row["line"])
        except ValueError:
            continue
        if obj.get("event") == "observer_config":
            config.append(obj)
        if obj.get("event") == "topic_coverage" and obj.get("topic") == TOPIC:
            counts.append(dict(obj, observed_phase=row["phase"]))
    checks["local_observer_selection_and_policy"] = any(
        r.get("topic_qos") == "reliable" and r.get("selected_topics") == 1 and r.get("selected_services") == 1
        and r.get("log_clock") == "unknown" and str(r.get("domain_id")) == os.environ["ROS_DOMAIN_ID"]
        for r in config)
    checks["local_during_outage_partial_zero_new_receipts"] = any(
        r["observed_phase"] == "outage" and (r.get("coverage"), r.get("visible"), r.get("matched"), r.get("received"))
        == ("partial", 2, 1, 1) for r in counts)
    checks["local_after_recovery_matches"] = any(
        r["observed_phase"] == "restored_full" and (r.get("coverage"), r.get("visible"), r.get("matched"), r.get("received"))
        == ("full", 1, 1, 2) for r in counts)
    checks["local_partial_transition"] = (checks["local_during_outage_partial_zero_new_receipts"] or
                                          any(r["phase"] == "outage" and "topic_partial" in r["line"] for r in observer))
    checks["local_provider_install"] = any("rclpy callable capture active" in r["line"] for r in local("wheel"))
    checks["local_agent_export_issue"] = any(r["phase"] == "outage" and ("OTLP export issue" in r["line"] or
                                                   "export_failed" in r["line"]) for r in local("agent"))
    checks["local_status_available_in_all_phases"] = set(snapshots) == {"before", "during", "after"} and all(
        v.get("returncode") == 0 and isinstance(v.get("document"), dict) for v in snapshots.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product-root", type=Path, required=True)
    parser.add_argument("--reference-archive", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--domain", type=int, default=118)
    parser.add_argument("--teardown-probe", action="store_true", help="capture bounded Linux process state around the existing six-second SIGINT gate")
    parser.add_argument("--stock-wheel", action="store_true", help="run a matched stock-wheel control for the teardown probe")
    args = parser.parse_args()
    if args.stock_wheel and not args.teardown_probe:
        parser.error("--stock-wheel applies to the teardown comparison")
    if args.teardown_probe and not sys.platform.startswith("linux"):
        parser.error("--teardown-probe needs Linux procfs")
    product, archive, out = args.product_root.resolve(strict=True), args.reference_archive.resolve(strict=True), args.out.resolve()
    os.environ.update(ROS_DOMAIN_ID=str(args.domain), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST")
    from rclpy.utilities import get_rmw_implementation_identifier
    rmw = get_rmw_implementation_identifier()
    out.mkdir(parents=True, exist_ok=False)
    inputs = [Path(__file__).resolve(), Path(__file__).resolve().with_name("records.py"), archive,
              *[product / path for path in ("roskva-agent", "observer/__main__.py", "observer/core.py",
                "examples/wheel-controller/controller.py", "launch/roskva.py", "launch/rclpy_provider.py",
                "shared_io/roskva_wire.py")], *sorted((product / "launch/profiles").glob("*.json"))]
    inputs.extend(sorted((product / "adapters").rglob("*.py")))
    files = {str(p): digest(p) for p in inputs}
    save(out / "manifest.json", {"platform": platform.platform(), "architecture": platform.machine(), "rmw": rmw,
         "rclpy": importlib.metadata.version("rclpy"), "hashes": files, "domain": args.domain, "scope": SCOPE,
         "sample_rate": 1, "initial_deadline_s": GATE_S, "minimum_outage_s": OUTAGE_S, "recovery_deadline_s": RECOVERY_S,
         "local_post_recovery_refresh_s": LOCAL_REFRESH_S, "incompatible_publications": INCOMPATIBLE, "outage_service_calls": OPS, "reliable_ticks": 2,
         "command": [sys.executable, *sys.argv], "cwd": os.getcwd()})
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    token = secrets.token_hex(24)
    # Markers exercise integer printing, native serialized bytes, and string-bearing headers/bodies.
    topic_val = int.from_bytes(b"T" + secrets.token_bytes(7), "big")
    service_val = int.from_bytes(b"S" + secrets.token_bytes(7), "big")
    def integer_forms(numbers):
        return tuple(form for n in numbers for form in (
            str(n).encode(), n.to_bytes(8, "big", signed=True), n.to_bytes(8, "little", signed=True)))
    trial = Trial({"token": (token.encode(),), "header": (("test-header-" + secrets.token_hex(16)).encode(),),
                   "gateway_query": (("test-origin-" + secrets.token_hex(16)).encode(),),
                   "untrusted_503_body": (("test-503-" + secrets.token_hex(16)).encode(),),
                   "tick": integer_forms([topic_val, topic_val + 1, *(-topic_val - i for i in range(INCOMPATIBLE))]),
                   "service": integer_forms([service_val + i for i in range(OPS + 3)])})
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
    env.update(PYTHONUNBUFFERED="1", ROSKVA_PORT=str(port), ROSKVA_TOKEN=token, ROSKVA_ROBOT="wheel",
               ROSKVA_SCOPE=SCOPE, ROSKVA_INSTANCE="operator-agent", ROSKVA_SAMPLE_RATE="1",
               OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{trial.server.server_port}",
               OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer%20" + trial.credential, NO_PROXY="127.0.0.1")
    origin = f"http://127.0.0.1:{trial.server.server_port}"
    for sig in ("logs", "metrics", "traces"):
        env["OTEL_EXPORTER_OTLP_" + sig.upper() + "_ENDPOINT"] = origin + "/v1/" + sig + "?route=" + trial.query_marker
    save(out / "routing.json", {"origin": origin, "domain": args.domain, "scope": SCOPE, "robot": "wheel",
                                "agent_instance": "operator-agent", "sample_rate": 1})
    procs, threads, checks, snapshots, errors = {}, [], {}, {}, []

    def status(name):
        cmd = [str(product / "roskva-agent"), "status"]
        before = trial.stamp()
        result = subprocess.run(cmd, env=env, cwd=product, capture_output=True, text=True, timeout=4)
        text = (result.stdout + result.stderr).encode()
        findings = trial.redactions(text)
        trial.disclosures.extend(findings)
        record = dict(before, command=cmd, returncode=result.returncode, redactions=findings)
        if not findings:
            record.update(stdout=result.stdout, stderr=result.stderr)
            try:
                record["document"] = json.loads(result.stdout)
            except ValueError:
                pass
        snapshots[name] = record

    try:
        instantiate(trial, product, env, procs, threads, args.stock_wheel)
        exercise(trial, procs, topic_val, service_val, checks, status, args.stock_wheel)
    except Exception as exc:
        errors.append(repr(exc))
    finally:
        trial.phase_start("shutdown")
        for name in ("wheel", "observer", "agent"):
            p = procs.get(name)
            if p and p.poll() is None:
                if args.teardown_probe:
                    from teardown_probe import stop_and_record
                    if not stop_and_record(name, p, out):
                        errors.append(name + " exceeded shutdown deadline")
                    continue
                p.send_signal(signal.SIGINT)
                try:
                    p.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
                    errors.append(name + " exceeded shutdown deadline")
        for th in threads:
            th.join(timeout=2)
        trial.close(out)
    public_diagnostics(trial, snapshots, checks)
    checks["exact_resource_identity"] = bool(trial.requests) and all(
        a.get("ros2.scope") == SCOPE and a.get("service.instance.id") == "operator-agent" and a.get("robot.id") == "wheel"
        for row in trial.requests for a in row.get("resources", []))
    checks["authorized_and_no_payload_or_secret_exposure"] = not trial.disclosures and all(
        r["authorized"] and r["expected_query"] for r in trial.requests)
    after = {str(p): digest(p) for p in inputs}
    checks["inputs_unchanged"] = after == files
    spans = flattened(trial.rows("restored_full"), "spans")
    total_pid = procs.get("wheel").pid if "wheel" in procs else -1
    checks["fresh_same_process_service_callback"] = any(s["attrs"].get("ros2.kind") == "service" and
        s["attrs"].get("ros2.process.instance", "").startswith(str(total_pid) + "-") for s in spans)
    if args.stock_wheel:
        # A stock wheel keeps its real service metadata and contains no callback provider.
        checks["stock_wheel_without_provider_notice"] = not checks.pop("local_provider_install")
        checks.pop("fresh_same_process_service_callback")
        checks["stock_wheel_zero_callbacks"] = (not any(s["name"]=="ros2.callback.invoke" for s in flattened(trial.requests,"spans"))
                                               and all(v.get("document",{}).get("callbacks")==[] for v in snapshots.values()))
    save(out / "status.json", snapshots)
    save(out / "result.json", {"checks": checks, "errors": errors, "verdict": "pass" if not errors and all(checks.values()) else "fail",
         "hashes_after": after, "redaction_findings": trial.disclosures, "pids": {k: p.pid for k, p in procs.items()},
         "returncodes": {k: p.poll() for k, p in procs.items()}, "http_requests": len(trial.requests)})
    print(json.dumps({"checks": checks, "errors": errors}))
    return int(bool(errors) or not all(checks.values()))


if __name__ == "__main__":
    raise SystemExit(main())
