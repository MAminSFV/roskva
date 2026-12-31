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
FAST_DDS = "rmw_fastrtps_cpp"


def profile_command(root, agent, work):
    """Use the installed supervisor and its own agent, with both topics selected."""
    if agent != (root / "roskva-agent").resolve(strict=True):
        raise ValueError("profile evidence must identify the installed CLI's own agent")
    path = work / "reader.yaml"
    path.write_text(f'version: 1\ntopics:\n  include: ["{PUBLIC}", "{PRIVATE}"]\n')
    return [root / "roskva", "observe", "--config", path, "--topic-qos", "reliable"]


def metric_sets(signals, expected_scope=None):
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

    for route, data in signals:
        if route != "/v1/metrics":
            if expected_scope is not None:
                raise RuntimeError("unexpected signal from the metrics-only reader profile")
            continue
        for resource in ExportMetricsServiceRequest.FromString(data).resource_metrics:
            if expected_scope is not None:
                scopes = [a.value.string_value for a in resource.resource.attributes if a.key == "ros2.scope"]
                if scopes != [expected_scope]:
                    raise RuntimeError("reader trial received another observation scope")
            for scope in resource.scope_metrics:
                yield scope.metrics


def points(metrics, name, kind, label=None):
    for metric in metrics:
        if metric.name == name:
            for point in getattr(metric, kind).data_points:
                if label is None or any((a.key, a.value.string_value) == label for a in point.attributes):
                    yield point


def receipts(signals):
    counts = {PUBLIC: 0, PRIVATE: 0}
    for metrics in metric_sets(signals):
        for pt in points(metrics, "ros2.topic.observed.messages", "sum"):
            topic = next((a.value.string_value for a in pt.attributes if a.key == "ros2.topic"), "")
            if topic in counts:
                counts[topic] = max(counts[topic], pt.as_int)
    return counts


def delivery_evidence(signals, diagnostics, canaries, witness):
    """Score the common typed, discovered and profiled reader controls."""
    totals = receipts(signals)
    public, private = totals[PUBLIC], totals[PRIVATE]
    content = b"".join(data for _, data in signals)
    no_bodies = all(value.encode() not in diagnostics + content for value in canaries.values())
    no_named_series = PRIVATE.encode() not in content
    adapter_lines = b"\n".join(line for line in diagnostics.splitlines()
                               if line.startswith((b"roskva observer ", b'{"event":')))
    no_local_private = PRIVATE.encode() not in adapter_lines
    no_combined_private = PRIVATE.encode() not in diagnostics
    passed = (public == 31 and witness == [30, 30] and private == 0
              and no_bodies and no_named_series and no_local_private and no_combined_private)
    return passed, {
        "warmup_public": 1, "scored_public": public - 1,
        "denied_name_absent_from_adapter_reports": no_local_private,
        "denied_name_absent_from_combined_local_output": no_combined_private,
        "authorized_witness": {"public": witness[0], "private": witness[1]},
        "observer_export": {"public_receipts": public, "private_receipts": private},
        "canaries_absent_from_wire_and_adapter_diagnostics": no_bodies,
        "denied_topic_absent_from_otlp": no_named_series,
    }


def profile_evidence(signals, diagnostics, scope, domain):
    """Require a positive denial witness. Silence alone cannot establish enforcement."""
    events = [json.loads(line) for line in diagnostics.splitlines() if line.startswith(b'{"event":')]
    admissions = [row for row in events if row["event"] == "profile_admission"]
    configs = [row for row in events if row["event"] == "observer_config"]
    policies = [row["reader_prefilter"] for row in events if row["event"] == "observer_security"]
    selected = admissions[0]["selected"] if len(admissions) == 1 and admissions[0]["deferred"] == 0 else 0
    verified = (len(configs) == 1 and configs[0]["rmw"] == FAST_DDS
                and configs[0]["domain_id"] == domain and configs[0]["rosout"] is False
                and policies == ["verified_reader_denials"]
                and diagnostics.splitlines().count(b"roskva observer topic: topic_policy_denied") == 1)
    fresh, denied = False, 0
    for metrics in metric_sets(signals, scope):
        # These are cumulative counters. Repeated exports are not new denials.
        denials = [p.as_int for p in points(metrics, "ros2.collection.events", "sum",
                                            ("reason", "topic_policy_denied"))]
        denied = max([denied, *denials])
        public = [p.as_int for p in points(metrics, "ros2.topic.observed.messages", "sum",
                                           ("ros2.topic", PUBLIC))]
        # Require a single complete export after all 30 scored public receipts.
        if denials == [1] and public == [31]:
            fresh |= all([p.as_int for p in points(metrics, "ros2.observer." + name, "gauge")] == [expected]
                         for name, expected in (("fresh", 1), ("graph_available", 1), ("logs_enabled", 0)))
    return dict(profile_selected=selected, profile_fresh=fresh, profile_policy_denied=denied,
                profile_verified_reader_denials=verified, scope=scope)


def profile_passed(evidence, matches):
    # Observer and witness on public. Only the independent witness on private.
    return (matches == [2, 1] and evidence["profile_selected"] == 2
            and evidence["profile_fresh"] and evidence["profile_policy_denied"] == 1
            and evidence["profile_verified_reader_denials"])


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


def run(agent_binary, target, domain, product_root, variant="literal", rmw=FAST_DDS,
        discover_types=False, keystore=None, profile=False):
    # The installed runtime intentionally contains no qualification scripts.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] if profile else product_root / "verification"))
    from recovery_smoke import Receiver, start_agent

    if profile and (sys.platform != "linux" or os.getenv("ROS_DISTRO") != "lyrical" or rmw != FAST_DDS):
        raise ValueError("signed profile denials require Linux, Lyrical and Fast DDS")
    if profile and target.exists():
        raise FileExistsError("use a fresh output path for each reader policy")
    policy = policy_variant(Path(__file__).with_name("policy.xml"), target.with_suffix(".policy.xml"), variant)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_", "ROS_SECURITY_"))}
    env.update(ROS_DOMAIN_ID=str(domain), RMW_IMPLEMENTATION=rmw,
               ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST")
    canaries = {"ACCESS_PUBLIC_CANARY": secrets.token_hex(16), "ACCESS_PRIVATE_CANARY": secrets.token_hex(16)}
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
                or (rmw == FAST_DDS and not direct_named_private)):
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
        if profile:
            env["ROSKVA_SCOPE"] = "denial_" + secrets.token_hex(8)
            command = profile_command(product_root, agent_binary, control)
            selection = "profile"
            agent = None
        else:
            suffix = "" if discover_types else "=std_msgs/msg/String"
            command = [sys.executable, "-m", "observer", "--topic", PUBLIC+suffix, "--topic", PRIVATE+suffix]
            selection = "discovered" if discover_types else "typed"
            agent = start_agent(agent_binary, env)
        obs, witness, source = None, None, None
        try:
            with target.with_suffix(".observer.log").open("w+b") as diagnostics:
                obs = subprocess.Popen([*command, "--interval", "0.5", "--ros-args", "--enclave", "/access/observer"],
                                       cwd=control if profile else product_root, env=env, start_new_session=profile,
                                       stdout=diagnostics, stderr=diagnostics)
                if discover_types or profile:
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
                    if not receiver.changed.wait_for(lambda: receipts(receiver.signals)[PUBLIC] == 1, timeout=30):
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
                    if not receiver.changed.wait_for(lambda: receipts(receiver.signals)[PUBLIC] >= 31, timeout=12):
                        raise RuntimeError(f"scored public drain failed: {receipts(receiver.signals)}")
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
                obs.wait(timeout=20 if profile else 10)
                if agent is not None:
                    agent.send_signal(signal.SIGINT)
                    agent.wait(timeout=10)
                elif obs.returncode not in (0, 130):
                    raise RuntimeError(f"profile observation shutdown failed with exit {obs.returncode}")
                diagnostics.seek(0)
                diagnostic_bytes = diagnostics.read()
            passed, delivery = delivery_evidence(receiver.signals, diagnostic_bytes, canaries, counts)
            matches = json.loads((control / "matches.json").read_bytes())
            extra = {}
            if profile:
                extra = profile_evidence(receiver.signals, diagnostic_bytes, env["ROSKVA_SCOPE"], domain)
                passed = passed and profile_passed(extra, matches)
            result = {"verdict": "pass" if passed else "fail", "utc": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
                      "architecture": platform.machine(), "ros_distro": env.get("ROS_DISTRO"),
                      "middleware": rmw, "domain": domain, "strategy": "Enforce",
                      "variant": variant, "selection": selection, **delivery, **extra,
                      "direct_dds_control": direct_result,
                      "direct_dds_diagnostic_names_private_topic": direct_named_private,
                      "signed_permissions_sha256": hashlib.sha256((enclave / "permissions.p7s").read_bytes()).hexdigest(),
                      "policy_sha256": hashlib.sha256(policy.read_bytes()).hexdigest(),
                      "agent_sha256": hashlib.sha256(agent_binary.read_bytes()).hexdigest(),
                      "publisher_matched_readers": matches,
                      "signed_observer_grant_verified": {"default": "DENY", "allowed": allowed, "denied": denied}}
            target.write_text(json.dumps(result, indent=2)+"\n")
            print(json.dumps(result))
            if not passed:
                raise RuntimeError("SROS2 acceptance failed; inspect the recorded coverage and redaction checks")
        finally:
            if profile and obs is not None:
                # A failed supervisor can leave the observer and agent alive.
                try:
                    os.killpg(obs.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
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
    parser.add_argument("--rmw", choices=[FAST_DDS, "rmw_cyclonedds_cpp"], default=FAST_DDS)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--discover-types", action="store_true", help="start a name-only observer before publishers")
    selection.add_argument("--profile", action="store_true", help="run the installed CLI with a YAML profile on Fast DDS")
    parser.add_argument("--worker", choices=["source", "witness", "dds-control"])
    parser.add_argument("--control-receipt", type=Path)
    args = parser.parse_args()
    if args.worker:
        worker(args.worker, args.control_receipt)
    elif args.agent and args.out and 0 <= args.domain <= 230:
        run(args.agent.resolve(strict=True), args.out, args.domain, args.product_root.resolve(strict=True),
            args.variant, args.rmw, args.discover_types, args.keystore, args.profile)
    else:
        parser.error("provide --agent, --out and a valid isolated ROS domain")
