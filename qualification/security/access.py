# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise an SROS2-enforced observer against a public and a private ROS topic."""

import argparse
import base64
from datetime import datetime, timezone
import hashlib
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[2]
PUBLIC = "/access/public"
PRIVATE = "/access/private"


def policy_variant(base, output, variant):
    if variant == "literal":
        return base
    document = ElementTree.parse(base)
    profile = document.find(".//enclave[@path='/access/observer']/profiles/profile")
    deny = profile.find("topics[@subscribe='DENY']")
    if variant == "wildcard":
        deny.find("topic").text = "/access/priv*"
    elif variant == "default-deny":
        profile.remove(deny)
    else:
        raise ValueError("unknown synthetic policy")
    document.write(output, encoding="utf-8", xml_declaration=True)
    return output


def worker(role, receipt=None):
    import rclpy
    from std_msgs.msg import String

    if role == "dds-control":
        from rclpy.impl.implementation_singleton import rclpy_implementation
        with rclpy.init(args=["--ros-args", "--enclave", "/access/observer"]):
            node = rclpy.create_node("direct_reader_control", enable_rosout=False, start_parameter_services=False)
            try:
                public = node.create_subscription(String, PUBLIC, lambda _: None, 10)
                try:
                    node.create_subscription(String, PRIVATE, lambda _: None, 10)
                except rclpy_implementation.RCLError:
                    result = json.dumps({"public_reader": public is not None, "private_reader": "RCLError"})
                    if receipt is not None:
                        with receipt.open("x") as out:
                            out.write(result + "\n")
                    print(result, flush=True)
                    return
                raise RuntimeError("native reader unexpectedly created")
            finally:
                node.destroy_node()

    public = os.environ["ACCESS_PUBLIC_CANARY"]
    private = os.environ["ACCESS_PRIVATE_CANARY"]
    with rclpy.init(args=["--ros-args", "--enclave", "/access/" + role]):
        node = rclpy.create_node(role, namespace="/access", enable_rosout=False, start_parameter_services=False)
        try:
            if role == "source":
                pubs = [node.create_publisher(String, topic, 10) for topic in (PUBLIC, PRIVATE)]
                control = Path(os.environ["ACCESS_CONTROL_DIR"])
                until = time.monotonic() + 25
                while True:
                    matched = [p.get_subscription_count() for p in pubs]
                    if matched[0] >= 2 and matched[1] >= 1:
                        break
                    if time.monotonic() >= until:
                        raise RuntimeError(f"publisher match deadline expired: {matched}")
                    rclpy.spin_once(node, timeout_sec=0.05)
                (control / "matches.json").write_text(json.dumps(matched))
                pubs[0].publish(String(data="public readiness"))
                while not (control / "score").exists():
                    if time.monotonic() >= until:
                        raise RuntimeError("public observer warm-up was not acknowledged")
                    rclpy.spin_once(node, timeout_sec=0.05)
                for _ in range(30):
                    for pub, data in zip(pubs, (public, private)):
                        pub.publish(String(data=data))
                    time.sleep(.03)
                until = time.monotonic() + 15
                while not (control / "drained").exists():
                    if time.monotonic() >= until:
                        raise RuntimeError("scored observation drain expired")
                    rclpy.spin_once(node, timeout_sec=0.05)
                return
            counts = [0, 0]

            def record(index, expected):
                def receive(message):
                    if message.data == expected:
                        counts[index] += 1
                return receive
            readers = [node.create_subscription(String, topic, record(i, value), 10)
                       for i, (topic, value) in enumerate(((PUBLIC, public), (PRIVATE, private)))]
            deadline = time.monotonic() + 40
            while min(counts) < 30 and time.monotonic() < deadline:
                rclpy.spin_once(node, timeout_sec=0.15)
            if min(counts) < 30:
                raise RuntimeError("the authorized independent witness missed an input stream")
            print(json.dumps(counts), flush=True)
            del readers
        finally:
            node.destroy_node()


def run(agent_binary, target, domain, product_root, variant="literal", rmw="rmw_fastrtps_cpp", discover_types=False, keystore=None):
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    sys.path.insert(0, str(product_root / "verification"))
    from recovery_smoke import Receiver, start_agent

    policy = policy_variant(Path(__file__).with_name("policy.xml"), target.with_suffix(".policy.xml"), variant)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_", "ROS_SECURITY_"))}
    env.update(ROS_DOMAIN_ID=str(domain), RMW_IMPLEMENTATION=rmw,
               ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST")
    canaries = {"ACCESS_PUBLIC_CANARY": secrets.token_hex(16), "ACCESS_PRIVATE_CANARY": secrets.token_hex(16)}
    def receipts():
        counts = {PUBLIC: 0, PRIVATE: 0}
        for route, data in receiver.signals:
            if route != "/v1/metrics":
                continue
            for resource in ExportMetricsServiceRequest.FromString(data).resource_metrics:
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name == "ros2.topic.observed.messages":
                            for pt in metric.sum.data_points:
                                topic = next((a.value.string_value for a in pt.attributes if a.key == "ros2.topic"), "")
                                if topic in counts:
                                    counts[topic] = max(counts[topic], pt.as_int)
        return counts
    with tempfile.TemporaryDirectory() as work, ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as receiver:
        if keystore is None:
            store = str(Path(work) / "keys")
            subprocess.run(["ros2", "security", "create_keystore", store], env=env, check=True, capture_output=True)
            subprocess.run(["ros2", "security", "generate_artifacts", "-k", store, "-p", str(policy),
                            "-e", "/access/source", "/access/witness", "/access/observer"],
                           env=env, check=True, capture_output=True)
        else:
            store = str(keystore.resolve(strict=True))
        enclave = Path(store) / "enclaves/access/observer"
        ca = str(enclave / "permissions_ca.cert.pem")
        for document_name in ("governance", "permissions"):
            document = subprocess.check_output(
                ["openssl", "smime", "-verify", "-text", "-nointern", "-certfile", ca, "-CAfile", ca,
                 "-no-CApath", "-no-CAstore", "-in", str(enclave / (document_name + ".p7s"))],
                stderr=subprocess.PIPE)
            target.with_suffix(".signed-" + document_name + ".xml").write_bytes(document)
            target.with_suffix("." + document_name + ".p7s").write_bytes((enclave / (document_name + ".p7s")).read_bytes())
        target.with_suffix(".permissions_ca.cert.pem").write_bytes(Path(ca).read_bytes())
        governance = ElementTree.parse(target.with_suffix(".signed-governance.xml")).getroot()
        domain_rule = governance.find("domain_access_rules/domain_rule")
        protected = domain_rule.find("topic_access_rules/topic_rule")
        if (domain_rule.findtext("domains/id") != str(domain)
                or domain_rule.findtext("allow_unauthenticated_participants") != "false"
                or domain_rule.findtext("enable_join_access_control") != "true"
                or protected.findtext("topic_expression") != "*"
                or protected.findtext("enable_read_access_control") != "true"):
            raise RuntimeError("signed governance does not enforce the target domain and reader authentication")
        grant = ElementTree.parse(target.with_suffix(".signed-permissions.xml")).getroot().find("permissions/grant")
        allowed = [value.text for value in grant.findall("allow_rule/subscribe/topics/topic")]
        denied = [value.text for value in grant.findall("deny_rule/subscribe/topics/topic")]
        expected = {"literal": ["rt"+PRIVATE], "wildcard": ["rt/access/priv*"], "default-deny": []}
        signed_domains = {item.text for item in grant.findall("*/domains/id")}
        if (grant.findtext("default") != "DENY" or denied != expected[variant] or "rt"+PUBLIC not in allowed
                or "rt"+PRIVATE in allowed or signed_domains != {str(domain)}):
            raise RuntimeError("observer's signed DDS grants do not express the intended policy")
        env.update(ROS_SECURITY_ENABLE="true", ROS_SECURITY_STRATEGY="Enforce", ROS_SECURITY_KEYSTORE=store)
        receipt = target.with_suffix(".dds.json")
        direct = subprocess.run([sys.executable, __file__, "--worker", "dds-control",
                                 "--control-receipt", str(receipt)], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)
        target.with_suffix(".dds.log").write_bytes(direct.stdout)
        direct_result = json.loads(receipt.read_bytes()) if receipt.is_file() else None
        direct_named_private = ("rt" + PRIVATE).encode() in direct.stdout
        if (direct.returncode or direct_result != {"public_reader": True, "private_reader": "RCLError"}
                or (rmw == "rmw_fastrtps_cpp" and not direct_named_private)):
            raise RuntimeError("direct public/private DDS reader control failed")
        receiver.signals = []
        receiver.changed = threading.Condition()
        threading.Thread(target=receiver.serve_forever, daemon=True).start()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        env.update(ROSKVA_PORT=str(port), ROSKVA_TOKEN=secrets.token_hex(32),
                   OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}", NO_PROXY="127.0.0.1")
        worker_env = {k: v for k, v in env.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
        control = Path(work)
        worker_env.update(canaries, ACCESS_CONTROL_DIR=work)
        agent = start_agent(agent_binary, env)
        obs, witness, source = None, None, None
        try:
            with target.with_suffix(".observer.log").open("w+b") as diagnostics:
                suffix = "" if discover_types else "=std_msgs/msg/String"
                obs = subprocess.Popen([sys.executable, "-m", "observer", "--topic", PUBLIC+suffix,
                                        "--topic", PRIVATE+suffix, "--interval", "0.5",
                                        "--ros-args", "--enclave", "/access/observer"], cwd=product_root, env=env,
                                       stdout=diagnostics, stderr=diagnostics)
                if discover_types:
                    # Force one actual graph scan before any type is discoverable.
                    deadline = time.monotonic() + 10
                    while b"graph_available" not in target.with_suffix(".observer.log").read_bytes():
                        if obs.poll() is not None or time.monotonic() >= deadline:
                            raise RuntimeError("observer discovery readiness expired")
                        time.sleep(0.02)
                witness = subprocess.Popen([sys.executable, __file__, "--worker", "witness"], env=worker_env,
                                           stdout=subprocess.PIPE, text=True)
                source = subprocess.Popen([sys.executable, __file__, "--worker", "source"], env=worker_env)
                with receiver.changed:
                    if not receiver.changed.wait_for(lambda: receipts()[PUBLIC] == 1, timeout=30):
                        raise RuntimeError("no isolated public warm-up receipt")
                plugin_paths = []
                if rmw == "rmw_cyclonedds_cpp" and sys.platform == "linux":
                    lines = Path(f"/proc/{obs.pid}/maps").read_text().splitlines()
                    plugin_paths = sorted({line.split(maxsplit=5)[5] for line in lines
                                           if "libdds_security_" in line or "librmw_cyclonedds_cpp.so" in line})
                    target.with_suffix(".mapped.json").write_text(json.dumps(
                        {path: hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in plugin_paths},
                        indent=2) + "\n")
                    required = {"libdds_security_ac.so", "libdds_security_auth.so", "libdds_security_crypto.so",
                                "librmw_cyclonedds_cpp.so"}
                    if {Path(path).name for path in plugin_paths} != required:
                        raise RuntimeError("observer process did not map the expected Cyclone DDS security plugins")
                (control / "score").touch()
                with receiver.changed:
                    if not receiver.changed.wait_for(lambda: receipts()[PUBLIC] >= 31, timeout=12):
                        raise RuntimeError(f"scored public drain failed: {receipts()}")
                (control / "drained").touch()
                source.wait(timeout=5)
                if source.returncode:
                    raise RuntimeError(f"source exit {source.returncode}")
                witness_output, _ = witness.communicate(timeout=5)
                if witness.returncode or obs.poll() is not None:
                    diagnostics.seek(0)
                    raise RuntimeError("witness or observer failed: " + diagnostics.read(2400).decode(errors="replace"))
                counts = json.loads(witness_output.strip().splitlines()[-1])
                time.sleep(2)
                obs.send_signal(signal.SIGINT)
                obs.wait(timeout=10)
                agent.send_signal(signal.SIGINT)
                agent.wait(timeout=10)
                diagnostics.seek(0)
                diagnostic_bytes = diagnostics.read()
            content = b"".join(data for _, data in receiver.signals)
            totals = receipts()
            observed_public, private_receipts = totals[PUBLIC], totals[PRIVATE]
            no_bodies = all(value.encode() not in diagnostic_bytes + content for value in canaries.values())
            no_named_series = PRIVATE.encode() not in content
            adapter_lines = b"\n".join(line for line in diagnostic_bytes.splitlines()
                                       if line.startswith((b"roskva observer ", b'{"event":')))
            no_local_private = PRIVATE.encode() not in adapter_lines
            no_combined_private = PRIVATE.encode() not in diagnostic_bytes
            passed = (observed_public == 31 and counts == [30, 30] and private_receipts == 0
                      and no_bodies and no_named_series and no_local_private and no_combined_private)
            result = {"verdict": "pass" if passed else "fail", "utc": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
                      "architecture": platform.machine(), "ros_distro": env.get("ROS_DISTRO"),
                      "middleware": rmw, "domain": domain, "strategy": "Enforce",
                      "variant": variant, "selection": "discovered" if discover_types else "typed",
                      "direct_dds_control": direct_result,
                      "direct_dds_diagnostic_names_private_topic": direct_named_private,
                      "signed_permissions_sha256": hashlib.sha256((enclave / "permissions.p7s").read_bytes()).hexdigest(),
                      "policy_sha256": hashlib.sha256(policy.read_bytes()).hexdigest(),
                      "agent_sha256": hashlib.sha256(agent_binary.read_bytes()).hexdigest(),
                      "warmup_public": 1, "scored_public": observed_public - 1,
                      "publisher_matched_readers": json.loads((control / "matches.json").read_bytes()),
                      "denied_name_absent_from_adapter_reports": no_local_private,
                      "denied_name_absent_from_combined_local_output": no_combined_private,
                      "signed_observer_grant_verified": {"default": "DENY", "allowed": allowed, "denied": denied},
                      "authorized_witness": {"public": counts[0], "private": counts[1]},
                      "observer_export": {"public_receipts": observed_public, "private_receipts": private_receipts},
                      "canaries_absent_from_wire_and_adapter_diagnostics": no_bodies,
                      "denied_topic_absent_from_otlp": no_named_series}
            target.write_text(json.dumps(result, indent=2)+"\n")
            print(json.dumps(result))
            if not passed:
                raise RuntimeError("SROS2 acceptance failed; inspect the recorded coverage and redaction checks")
        finally:
            for child in (source, witness, obs, agent):
                if child is not None and child.poll() is None:
                    child.kill()
                    child.wait()
            receiver.shutdown()
            with receiver.changed, target.with_suffix(".otlp.ndjson").open("w") as raw:
                for route, body in receiver.signals:
                    raw.write(json.dumps({"path": route, "protobuf_base64": base64.b64encode(body).decode()}) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", type=Path)
    parser.add_argument("--product-root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--keystore", type=Path, help="provisioned fixture enclaves for this domain and policy")
    parser.add_argument("--domain", type=int, default=131)
    parser.add_argument("--variant", choices=["literal", "wildcard", "default-deny"], default="literal")
    parser.add_argument("--rmw", choices=["rmw_fastrtps_cpp", "rmw_cyclonedds_cpp"], default="rmw_fastrtps_cpp")
    parser.add_argument("--discover-types", action="store_true", help="start a name-only observer before publishers")
    parser.add_argument("--worker", choices=["source", "witness", "dds-control"])
    parser.add_argument("--control-receipt", type=Path)
    args = parser.parse_args()
    if args.worker:
        worker(args.worker, args.control_receipt)
    elif args.agent and args.out and 0 <= args.domain <= 230:
        run(args.agent.resolve(strict=True), args.out, args.domain, args.product_root.resolve(strict=True),
            args.variant, args.rmw, args.discover_types, args.keystore)
    else:
        parser.error("provide --agent, --out and a valid isolated ROS domain")
