# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Query callbacks sent directly from the running packaged agent into the real local LGTM stack."""
import argparse
import json
import os
from pathlib import Path
import platform
import secrets
import signal
import socket
import subprocess
import sys
import time

from scoped_gate import GATEWAY, Queries, digest, save


def wait(spin, predicate, description):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if predicate():
            return
        spin()
    raise TimeoutError(description)


def run(args):
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.clock import Clock, ClockType
    from rclpy.qos import QoSProfile
    from rclpy.service_introspection import ServiceIntrospectionState
    from rclpy.utilities import get_rmw_implementation_identifier
    from std_msgs.msg import Int64
    from example_interfaces.srv import AddTwoInts

    root, out = args.product_root.resolve(), args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    agent = root / "roskva-agent"
    launcher = root / "launch/roskva.py"
    wheel = root / "examples/wheel-controller/controller.py"
    archive = args.reference_archive.resolve(strict=True)
    checks = Queries(out / "queries")
    tag = secrets.token_hex(6)
    scope, prefix, robot, instance = "direct-" + tag, "/direct_" + tag, "wheel-" + tag, "agent-" + tag
    secured = getattr(args, "secured_fixture", False)
    if secured:
        prefix = "/secure_wheel"
        if os.getenv("ROS_SECURITY_ENABLE") != "true" or os.getenv("ROS_SECURITY_STRATEGY") != "Enforce" or get_rmw_implementation_identifier() != "rmw_cyclonedds_cpp":
            raise ValueError("expected signed Cyclone fixture configuration")
    def enclave(role):
        return ["--enclave", "/live/" + role] if secured else []
    topic, svc = prefix + "/ticks", prefix + "/add"
    os.environ.update(ROS_DOMAIN_ID=str(args.domain), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    env.update(ROSKVA_TOKEN=secrets.token_hex(32), ROSKVA_PORT=str(port), ROSKVA_SAMPLE_RATE="1",
               ROSKVA_SCOPE=scope, ROSKVA_ROBOT=robot, ROSKVA_INSTANCE=instance,
               OTEL_EXPORTER_OTLP_ENDPOINT=GATEWAY, PYTHONUNBUFFERED="1", NO_PROXY="127.0.0.1")
    files = [Path(__file__).resolve(), Path(__file__).resolve().with_name("scoped_gate.py"), archive, agent,
             launcher, wheel, root / "observer/__main__.py", root / "observer/core.py", root / "launch/rclpy_provider.py",
             root / "shared_io/roskva_wire.py", *sorted((root / "launch/profiles").glob("*.json"))]
    files.extend(sorted((root / "adapters").rglob("*.py")))
    before = {str(p): digest(p) for p in files}
    who = {'ros2_scope': scope, 'robot_id': robot, 'instance': instance}
    selectors = ",".join(f'{k}="{v}"' for k, v in who.items())
    gate_start = time.time_ns()
    save(out / "manifest.json", dict(platform=platform.platform(), domain=args.domain, rmw=get_rmw_implementation_identifier(),
         references=before, sample_rate=1, destination=GATEWAY, resource=who, node_namespace=prefix, topic=topic, service=svc,
         invocations={"service": 3, "subscription": 2}, query_timeout_s=70, command=[sys.executable, *sys.argv]))
    children, logs, replies, ticks, measured = {}, [], [], [], {}
    def launch(name, cmd):
        file = (out / (name + ".log")).open("w")
        logs.append(file)
        children[name] = subprocess.Popen(cmd, cwd=root, env=env, stdout=file, stderr=file)
        return {"pid": children[name].pid, "command": list(map(str, cmd))}
    def stop(name):
        child = children.get(name)
        if child and child.poll() is None:
            child.send_signal(signal.SIGINT)
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                raise AssertionError(name + " did not stop on SIGINT")
    def single_positive(res):
        rows = res["data"]["result"]
        assert len(rows) == 1 and int(float(rows[0]["value"][1])) >= 2, rows
    def scoped_prom(metric):
        return metric + "{" + selectors + "}"
    problems = []
    try:
        commands = {"agent": launch("agent", [agent, "serve"]),
                    "observer": launch("observer", [sys.executable, "-m", "observer", "--topic", topic + "=std_msgs/msg/Int64",
                               "--service", svc + "=example_interfaces/srv/AddTwoInts", "--unix-service", svc, "--interval", "0.2", *(["--ros-args", *enclave("observer")] if secured else [])]),
                    "wheel": launch("wheel", [sys.executable, launcher, "run", "--strict", wheel, "--ros-args", *enclave("wheel"), "-r", "__ns:=" + prefix])}
        save(out / "processes.json", commands)
        with rclpy.init(args=(["--ros-args", *enclave("driver")] if secured else [])):
            driver = rclpy.create_node("ground_truth", namespace=prefix, start_parameter_services=False)
            ex = SingleThreadedExecutor()
            ex.add_node(driver)
            try:
                echoes = []
                driver.create_subscription(Int64, prefix + "/last_tick", lambda msg: echoes.append(msg.data), 10)
                writer = driver.create_publisher(Int64, topic, 10)
                client = driver.create_client(AddTwoInts, svc)
                clock = Clock(clock_type=ClockType.SYSTEM_TIME)
                client.configure_introspection(clock, QoSProfile(depth=16), ServiceIntrospectionState.METADATA)
                def spin():
                    assert all(p.poll() is None for p in children.values()), "live product exited"
                    ex.spin_once(timeout_sec=0.025)
                wait(spin, lambda: writer.get_subscription_count() == 2 and client.service_is_ready()
                     and driver.count_subscribers(svc + "/_service_event") == 1, "ROS entities and observer did not converge")
                checks.require("graph", "mimir/api/v1/query", {"query":scoped_prom("ros2_graph_nodes")}, single_positive)
                # Emit only in the readiness phase; scored warnings come from the
                # untouched application. Wait until Loki confirms a real ROS log.
                marker = "direct-ready-" + tag
                def ready(res):
                    if not any(v[1] == marker for row in res["data"]["result"] for v in row["values"]):
                        driver.get_logger().warning(marker)
                        raise AssertionError("waiting for attributed log path")
                logs_selector = '{service_name="roskva-agent",ros2_scope="' + scope + '",robot_id="' + robot + '"}'
                checks.require("rosout-ready","loki/loki/api/v1/query_range",
                               dict(query=logs_selector + " |= " + json.dumps(marker),start=gate_start), ready)
                for i in (11, 29):
                    lo, steady = time.time_ns(), time.monotonic_ns()
                    writer.publish(Int64(data=i))
                    wait(spin, lambda: i in echoes, "actual wheel feedback")
                    ticks.append(dict(sent=i, echoed=i, begin_ns=lo, end_ns=time.time_ns(),
                                      steady_begin_ns=steady, steady_end_ns=time.monotonic_ns()))
                for i in (3, 9, 17):
                    lo, steady = time.time_ns(), time.monotonic_ns()
                    future = client.call_async(AddTwoInts.Request(a=i, b=19))
                    wait(spin, future.done, "actual wheel reply")
                    result = future.result().sum
                    replies.append(dict(a=i, b=19, result=result, begin_ns=lo,end_ns=time.time_ns(),
                                        steady_begin_ns=steady, steady_end_ns=time.monotonic_ns()))
                    assert result == i + 19
            finally:
                ex.shutdown()
                driver.destroy_node()
        save(out / "witness.json", {"replies": replies, "ticks": ticks})
        stop("wheel")
        # The ROS-side sender drains at exit. Query only the authenticated agent
        # status; the data destination remains the real Collector throughout.
        def final_status():
            proc = subprocess.run([agent, "status"], cwd=root, env=env, capture_output=True, text=True, timeout=5)
            assert proc.returncode == 0, proc.stderr
            snap = json.loads(proc.stdout)
            save(out / "agent-status.json", snap)
            callback, = snap["callbacks"]
            assert callback["process"].startswith(str(children["wheel"].pid) + "-") and callback["runtime"] == "rclpy"
            if callback["counts"]["service"] == len(replies) and callback["counts"]["subscription"] == len(ticks):
                assert set(snap["export_origins"].values()) == {GATEWAY}
                assert all(s["unconfirmed_items"] == s["rejected_items"] == s["queue_dropped_items"] == 0 for s in snap["export"].values())
                measured.update(process=callback["process"], counts=callback["counts"])
                return True
            return False
        wait(lambda: time.sleep(0.15), final_status, "final callback counts in the agent")
        assert measured["counts"]["timer"] > 0
        def histogram(data):
            rows = data["data"]["result"]
            assert len(rows) == 3, rows
            counts = {}
            for row in rows:
                labels = row["metric"]
                assert labels["ros2_runtime"] == "rclpy" and labels["ros2_boundary"] == "ros2.callback.invoke"
                assert not {"ros2_invocation","ros2_entity","ros2_process_instance"} & labels.keys()
                counts[labels["ros2_kind"]] = int(row["value"][1])
            assert counts == measured["counts"], counts
        checks.require("callback-histogram", "mimir/api/v1/query", {"query":scoped_prom("ros2_callback_duration_count")}, histogram)
        def count_two(res):
            rows = res["data"]["result"]
            assert len(rows) == 1 and rows[0]["metric"]["ros2_topic"] == topic and int(rows[0]["value"][1]) == 2
        checks.require("tick-count", "mimir/api/v1/query", {"query":scoped_prom("ros2_topic_observed_messages")}, count_two)
        def exact_logs(data):
            warnings = [(v[1], r["stream"]) for r in data["data"]["result"] for v in r["values"]]
            assert len(warnings) == len(ticks) and all(msg == "wheel smoke tick received" and
                labels.get("ros2_logger") == prefix[1:] + ".wheel_controller" and labels.get("severity_text") == "WARN"
                for msg, labels in warnings), warnings
        checks.require("wheel-warnings","loki/loki/api/v1/query_range", dict(
            query=logs_selector + ' |= "wheel smoke tick received"', start=gate_start,end=time.time_ns()), exact_logs)
        def exact_service_traces(data):
            found = []
            for trace in data.get("traces", []):
                span, = trace["spanSet"]["spans"]
                tid, sid = trace["traceID"].zfill(32), span["spanID"].zfill(16)
                assert len(tid) == 32 and len(sid) == 16 and int(tid, 16) and int(sid, 16)
                begin = int(span["startTimeUnixNano"])
                end = begin + int(span["durationNanos"])
                assert trace["rootTraceName"] == span["name"] == "ros2.callback.invoke"
                assert trace["rootServiceName"] == "roskva-agent" and begin <= end
                found.append({"trace_id": tid, "span_id": sid, "start_ns": begin, "end_ns": end})
            found.sort(key=lambda r: r["start_ns"])
            assert len(found) == len(replies) == len({r["trace_id"] for r in found}) == len({r["span_id"] for r in found})
            for actual, witness in zip(found, replies, strict=True):
                assert witness["begin_ns"] <= actual["start_ns"] <= actual["end_ns"] <= witness["end_ns"], (actual, witness)
            measured["service_traces"] = found
        traceql = ('{resource.ros2.scope = ' + json.dumps(scope) + ' && resource.robot.id = ' + json.dumps(robot)
                   + ' && resource.service.instance.id = ' + json.dumps(instance)
                   + ' && name = "ros2.callback.invoke" && span.ros2.runtime = "rclpy" && span.ros2.kind = "service"'
                   + ' && span.ros2.process.instance = ' + json.dumps(measured["process"]) + ' && span.ros2.outcome = "ok"}')
        checks.require("service-traces","tempo/api/search", dict(q=traceql, limit=12,start=replies[0]["begin_ns"]//10**9-2,
                       end=replies[-1]["end_ns"]//10**9+2), exact_service_traces)
        if secured or getattr(args,"check_client_rtt",False):
            from client_rtt import check_client_round_trips
            measured["client_round_trips"] = check_client_round_trips(checks,scope,instance,svc,replies)
    except Exception as exc:
        problems.append(repr(exc))
    finally:
        for name in ("wheel","observer","agent"):
            try:
                stop(name)
            except Exception as exc:
                problems.append(repr(exc))
        for file in logs:
            file.close()
        save(out / "witness.json", {"replies":replies, "ticks":ticks})
        after = {str(p):digest(p) for p in files}
        if after != before:
            problems.append("input files changed")
        save(out / "result.json", {"verdict":"fail" if problems else "pass", "errors":problems, "direct_gateway":GATEWAY,
               "grafana_query_receipts":sorted(p.name for p in checks.folder.glob("*.json")), "sha256_after":after,
               "child_exit":{name:p.poll() for name,p in children.items()}, **measured})
    print(json.dumps({"errors":problems, **measured}))
    return int(bool(problems))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product-root", required=True, type=Path)
    parser.add_argument("--reference-archive", required=True, type=Path)
    parser.add_argument("--secured-fixture", action="store_true", help="use fixed signed synthetic names and verify service CLIENT spans")
    parser.add_argument("--check-client-rtt", action="store_true", help="also verify the live service metadata count and client span interval for each actual reply")
    parser.add_argument("--domain", type=int, default=122)
    parser.add_argument("--out", required=True, type=Path)
    if not __debug__:
        parser.error("enable assertions for the verification checks")
    raise SystemExit(run(parser.parse_args()))
