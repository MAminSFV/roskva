# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check attribution and confidentiality when an enforced observer starts before service discovery."""
import argparse
import base64
from contextlib import ExitStack
from functools import partial
import hashlib
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from xml.etree import ElementTree as ET


PUBLIC = "/access/inspect_public"
PRIVATE = "/access/inspect_private"


def save(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def stop(child):
    if child.poll() is None:
        child.send_signal(signal.SIGINT)
        try:
            child.wait(timeout=8)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def extend_policy(target):
    document = ET.parse(Path(__file__).with_name("policy.xml"))
    client = document.find(".//enclave[@path='/access/witness']/profiles/profile")
    source = document.find(".//enclave[@path='/access/source']/profiles/profile")
    observer = document.find(".//enclave[@path='/access/observer']/profiles/profile")
    requests = ET.SubElement(client, "services", request="ALLOW")
    reads = ET.SubElement(source, "topics", subscribe="ALLOW")
    for name in (PUBLIC, PRIVATE):
        event = name + "/_service_event"
        ET.SubElement(requests, "service").text = name
        ET.SubElement(reads, "topic").text = event
        ET.SubElement(client.find("topics[@publish='ALLOW']"), "topic").text = event
        decision = "ALLOW" if name == PUBLIC else "DENY"
        ET.SubElement(observer.find(f"topics[@subscribe='{decision}']"), "topic").text = event
    document.write(target, encoding="utf-8", xml_declaration=True)


def serve(event_path):
    import rclpy
    from example_interfaces.srv import AddTwoInts
    from rclpy.executors import ExternalShutdownException

    def add(request, response):
        response.sum = request.a + request.b
        return response

    with rclpy.init(args=["--ros-args", "--enclave", "/access/source"]):
        node = rclpy.create_node("source", namespace="/access", enable_rosout=False, start_parameter_services=False)
        try:
            events = {PUBLIC: [], PRIVATE: []}
            def capture(name, event):
                info = event.info
                if info.event_type in (info.REQUEST_SENT, info.RESPONSE_RECEIVED):
                    events[name].append({"phase": "request" if info.event_type == info.REQUEST_SENT else "response",
                        "sequence": info.sequence_number, "gid": bytes(info.client_gid).hex(),
                        "stamp_ns": info.stamp.sec * 10**9 + info.stamp.nanosec})
                    temp = event_path.with_suffix(".tmp")
                    save(temp, events)
                    temp.replace(event_path)
            for name in (PUBLIC, PRIVATE):
                node.create_service(AddTwoInts, name, add)
                node.create_subscription(AddTwoInts.Event, name + "/_service_event", partial(capture, name), 16)
            rclpy.spin(node)
        except (KeyboardInterrupt, ExternalShutdownException):
            pass
        finally:
            node.destroy_node()


def collect_witness():
    import rclpy
    from example_interfaces.srv import AddTwoInts
    from rclpy.clock import Clock, ClockType
    from rclpy.qos import QoSProfile
    from rclpy.service_introspection import ServiceIntrospectionState

    with rclpy.init(args=["--ros-args", "--enclave", "/access/witness"]):
        node = rclpy.create_node("witness", namespace="/access", enable_rosout=False, start_parameter_services=False)
        try:
            clients = {}
            clock = Clock(clock_type=ClockType.SYSTEM_TIME)
            for name in (PUBLIC, PRIVATE):
                clients[name] = node.create_client(AddTwoInts, name)
                clients[name].configure_introspection(clock, QoSProfile(depth=16), ServiceIntrospectionState.METADATA)
            def wait(test, timeout=10):
                end = time.monotonic() + timeout
                while not test():
                    if time.monotonic() >= end:
                        raise TimeoutError(f"service readiness={ [c.service_is_ready() for c in clients.values()] }, "
                                           f"matched readers={matches()}")
                    rclpy.spin_once(node, timeout_sec=0.05)
            def matches():
                return [node.count_subscribers(n + "/_service_event") for n in (PUBLIC, PRIVATE)]
            wait(lambda: all(c.service_is_ready() for c in clients.values()) and matches() == [2, 1], 20)
            match_record = os.environ.get("PUBLIC_MATCH_RECORD")
            if match_record:
                def has_public_match():
                    lines = Path(match_record).read_bytes().split(b"\n")[:-1]
                    for line in reversed(lines):
                        if not line.startswith(b"{"):
                            continue
                        event = json.loads(line)
                        if event["event"] == "service_reader_match" and event["service"] == PUBLIC:
                            return (event["matched_publishers"] or 0) > 0
                        if event["event"] == "match_notification":
                            return event["current"] > 0
                        if event["event"] == "create_return":
                            return event["matched_publishers"] > 0
                    return False
                wait(has_public_match, 20)
            replies = {PUBLIC: [], PRIVATE: []}
            for value in (11, 17, 29):
                for name, client in clients.items():
                    future = client.call_async(AddTwoInts.Request(a=value, b=19))
                    wait(future.done)
                    replies[name].append(future.result().sum)
            return {"replies": replies, "actual_event_readers": matches()}
        finally:
            node.destroy_node()


def spans(signals):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    result = []
    for path, body in signals:
        if path == "/v1/traces":
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        result.append({"name": span.name, "kind": int(span.kind), "start": span.start_time_unix_nano,
                                       "end": span.end_time_unix_nano, "id": span.span_id.hex()})
    return result


def capture_agent(stack, product, env):
    from recovery_smoke import Receiver, start_agent

    receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver))
    receiver.changed, receiver.signals = threading.Condition(), []
    threading.Thread(target=receiver.serve_forever, daemon=True).start()
    stack.callback(receiver.shutdown)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    agent_env = dict(env, ROSKVA_PORT=str(port), ROSKVA_TOKEN=secrets.token_hex(32),
                     OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}")
    agent = start_agent(product / "roskva-agent", agent_env)
    stack.callback(stop, agent)
    return agent_env, agent, receiver


def write_wire(path, receiver):
    with receiver.changed, path.open("x") as raw:
        for route, body in receiver.signals:
            raw.write(json.dumps({"path": route, "protobuf_base64": base64.b64encode(body).decode()}) + "\n")


def run(product, out, domain, rmw, probe_reader=False, wait_public_match=False, wait_reported_match=False,
        client_provider=False, keystore=None):
    sys.path.insert(0, str(product / "verification"))
    out.mkdir(parents=True, exist_ok=False)
    policy = out / "policy.xml"
    extend_policy(policy)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ROS_SECURITY_", "ROSKVA_", "OTEL_")) and k != "PUBLIC_MATCH_RECORD"}
    env.update(ROS_DOMAIN_ID=str(domain), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST", RMW_IMPLEMENTATION=rmw)
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        store = keystore or Path(tmp) / "keys"
        if keystore is None:
            subprocess.run(["ros2", "security", "create_keystore", store], env=env, check=True, capture_output=True)
            subprocess.run(["ros2", "security", "generate_artifacts", "-k", store, "-p", policy, "-e",
                            "/access/source", "/access/witness", "/access/observer"], env=env, check=True, capture_output=True)
        enclave = store / "enclaves/access/observer"
        ca = enclave / "permissions_ca.cert.pem"
        signed = subprocess.check_output(["openssl", "smime", "-verify", "-text", "-in", enclave / "permissions.p7s",
            "-nointern", "-certfile", ca, "-CAfile", ca, "-no-CApath", "-no-CAstore"], stderr=subprocess.PIPE)
        (out / "signed-observer-grant.xml").write_bytes(signed)
        for public_file in ("governance.p7s", "permissions.p7s", "permissions_ca.cert.pem"):
            (out / public_file).write_bytes((enclave / public_file).read_bytes())
        grant = ET.fromstring(signed).find("permissions/grant")
        for decision, name in (("allow", PUBLIC), ("deny", PRIVATE)):
            assert name + "/_service_event" in [t.text[2:] for t in grant.findall(f"{decision}_rule/subscribe/topics/topic")]
        env.update(ROS_SECURITY_ENABLE="true", ROS_SECURITY_STRATEGY="Enforce", ROS_SECURITY_KEYSTORE=str(store))
        env, agent, receiver = capture_agent(stack, product, env)
        # The workload and its release condition stay identical in both modes. Independent
        # agent credentials and OTLP receivers make the capture origin observable on the wire.
        client_env, scored_agent, scored_receiver = capture_agent(stack, product, env) if client_provider else (
            env, agent, receiver)
        diagnostic = out / "observer.log"
        console = stack.enter_context(diagnostic.open("xb"))
        entry = ["-m", "observer"]
        if wait_reported_match:
            env["PUBLIC_MATCH_RECORD"] = str(diagnostic)
        if probe_reader or wait_public_match:
            entry = [str(Path(__file__).with_name("public_reader_probe.py"))]
            env["PUBLIC_READER_TIMELINE"] = str(out / "public-reader.ndjson")
            if wait_public_match:
                env["PUBLIC_MATCH_RECORD"] = env["PUBLIC_READER_TIMELINE"]
        obs = subprocess.Popen([sys.executable, *entry, "--interval", "0.2", "--service", PUBLIC,
            "--service", PRIVATE, "--unix-service", PUBLIC, "--unix-service", PRIVATE,
            "--ros-args", "--enclave", "/access/observer"],
            cwd=product, env=env, stdout=console, stderr=console)
        stack.callback(stop, obs)
        try:
            deadline = time.monotonic() + 10
            while b"service_graph_available" not in diagnostic.read_bytes():
                if time.monotonic() >= deadline or obs.poll() is not None:
                    raise TimeoutError("observer startup before services")
                time.sleep(.03)
            service_log = stack.enter_context((out / "service.log").open("xb"))
            event_path = out / "independent-events.json"
            service = subprocess.Popen([sys.executable, __file__, "--serve", str(event_path)], env=env,
                                       stdout=service_log, stderr=subprocess.STDOUT)
            stack.callback(stop, service)
            witness_path = out / "client.json"
            client_command = [sys.executable]
            if client_provider:
                client_command.extend([str(product / "launch/roskva.py"), "run", "--strict",
                                       "--client-unix-service", PUBLIC, "--client-unix-service", PRIVATE,
                                       "--client-observer-enclave", "/access/observer"])
            client_command.extend([__file__, "--witness-output", str(witness_path)])
            with (out / "witness.log").open("xb") as log:
                subprocess.run(client_command, env=client_env, stdout=log, stderr=subprocess.STDOUT,
                               timeout=50, check=True)
            witness = json.loads(witness_path.read_bytes())
            deadline = time.monotonic() + 12
            while True:
                events = json.loads(event_path.read_bytes()) if event_path.is_file() else {}
                if all(len(events.get(n, [])) == 6 for n in (PUBLIC, PRIVATE)):
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError("independent service-event subscriber missed metadata")
                time.sleep(.05)
            witness["events"] = events
            save(out / "witness.json", witness)
            with scored_receiver.changed:
                scored_receiver.changed.wait_for(lambda: len(spans(scored_receiver.signals)) >= 3, timeout=12)
        finally:
            stop(obs)
            stop(agent)
            if client_provider:
                stop(scored_agent)
                write_wire(out / "passive-otlp.ndjson", receiver)
            write_wire(out / "otlp.ndjson", scored_receiver)
        actual = spans(scored_receiver.signals)
        pairs = {}
        for e in witness["events"][PUBLIC]:
            pairs.setdefault((e["gid"], e["sequence"]), {})[e["phase"]] = e["stamp_ns"]
        checks = {"replies": all(v == [30, 36, 48] for v in witness["replies"].values()),
                  "independent_client_events": all(len(v) == 6 for v in witness["events"].values()),
                  "actual_reader_counts": witness["actual_event_readers"] == [2, 1],
                  "allowed_span_matches_witness": len(actual) == len(pairs) == 3
                      and all(s["name"] == PUBLIC and s["kind"] == 3 for s in actual)
                      and sorted((s["start"], s["end"]) for s in actual)
                      == sorted((v["request"], v["response"]) for v in pairs.values()),
                  "private_name_absent_from_combined_output": PRIVATE.encode() not in diagnostic.read_bytes()
                      and (not client_provider or PRIVATE.encode() not in (out / "witness.log").read_bytes()),
                  "private_name_absent_from_wire": all(PRIVATE.encode() not in b for _, b in scored_receiver.signals)}
        if client_provider:
            passive = spans(receiver.signals)
            timings = [(s["start"], s["end"]) for s in passive]
            expected = {(v["request"], v["response"]) for v in pairs.values()}
            checks.update(passive_graph_observed=any(b"ros2.graph" in body for _, body in receiver.signals),
                          passive_private_absent=all(PRIVATE.encode() not in b for _, b in receiver.signals),
                          passive_only_witnessed_pairs=all(s["name"] == PUBLIC and s["kind"] == 3 for s in passive)
                              and len(set(timings)) == len(timings) and set(timings) <= expected)
        save(out / "result.json", {"verdict": "pass" if all(checks.values()) else "fail", "checks": checks, "spans": actual,
             "capture": "client-provider" if client_provider else "passive",
             "rmw": rmw, "domain": domain, "observer_sha256": hashlib.sha256((product / "observer/__main__.py").read_bytes()).hexdigest()})
        return int(not all(checks.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product-root", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--keystore", type=Path, help="externally provisioned fixture enclaves for this domain")
    parser.add_argument("--domain", type=int)
    parser.add_argument("--witness-output", type=Path)
    parser.add_argument("--serve", type=Path)
    parser.add_argument("--probe-reader", action="store_true", help="timestamp public reader delivery and match callbacks")
    parser.add_argument("--client-provider", action="store_true",
                        help="launch the unmodified client with source capture and audit its own OTLP stream")
    readiness = parser.add_mutually_exclusive_group()
    readiness.add_argument("--wait-public-match", action="store_true",
                        help="diagnostic only: start requests after the public reader reports a DDS match")
    readiness.add_argument("--wait-reported-match", action="store_true",
                           help="start requests after the installed observer reports a positive public reader count")
    parser.add_argument("--rmw", default="rmw_cyclonedds_cpp", choices=["rmw_cyclonedds_cpp", "rmw_fastrtps_cpp"])
    args = parser.parse_args()
    if args.serve:
        serve(args.serve)
    elif args.witness_output:
        save(args.witness_output, collect_witness())
    elif args.product_root and args.out and args.domain is not None and 0 <= args.domain <= 230:
        if args.client_provider and (args.probe_reader or args.wait_public_match or args.wait_reported_match):
            parser.error("client provider acceptance requires the stock observer and immediate workload")
        sys.exit(run(args.product_root.resolve(strict=True), args.out.resolve(), args.domain, args.rmw,
                     args.probe_reader, args.wait_public_match, args.wait_reported_match, args.client_provider,
                     args.keystore.resolve(strict=True) if args.keystore else None))
    else:
        parser.error("supply a product root, a new output path, and an isolated domain")
