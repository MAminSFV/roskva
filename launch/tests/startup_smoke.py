# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise one-start policy and callback exception propagation using an extracted candidate."""
import argparse
import base64
import hashlib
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
from uuid import uuid4

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest


ADAPTER_FILES = (
    "adapters/__init__.py", "adapters/shared/__init__.py", "adapters/shared/roskva_wire.py",
    "adapters/rclpy/__init__.py", "adapters/rclpy/launcher.py", "adapters/rclpy/provider.py",
)


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def adapter_files(root):
    """Include the implementation behind the public paths for newer kits."""
    return [root / name for name in ADAPTER_FILES if (root / name).is_file()]


def timer_spans(signals):
    result = []
    for path, data in signals:
        if path != "/v1/traces":
            continue
        for resource in ExportTraceServiceRequest.FromString(data).resource_spans:
            attrs = {a.key: a.value.string_value for a in resource.resource.attributes}
            for scope in resource.scope_spans:
                for span in scope.spans:
                    result.append({"name": span.name, "resource": attrs,
                                   **{a.key: a.value.string_value for a in span.attributes},
                                   "trace_id": span.trace_id.hex(), "span_id": span.span_id.hex(),
                                   "status": span.status.code, "start": span.start_time_unix_nano,
                                   "end": span.end_time_unix_nano})
    return result


def mark_receiver(env, receiver, name):
    from recovery_smoke import marker, wait_for

    with socket.create_connection(("127.0.0.1", int(env["ROSKVA_PORT"])), timeout=2) as peer:
        peer.sendall(env["ROSKVA_TOKEN"].encode() + b"\n")
        with peer.makefile("rb") as reader:
            if reader.readline(4) != b"OK\n":
                raise RuntimeError("agent rejected the verifier connection")
        peer.sendall(json.dumps(marker(name)).encode() + b"\n")
    wait_for(receiver, "/v1/logs", name, timeout=8)


def drive(mode, executor, folder, package, fixture, mismatch, domain, scope, receiver, start_agent):
    folder.mkdir()
    marker = folder / "wheel.ndjson"
    unconfirmed = mode in ("unconfirmed", "permissive-unconfirmed")
    enabled = mode == "traced" or unconfirmed
    launcher = [sys.executable, str(package / "launch/roskva.py"), "run"]
    if mode in ("refuse", "fallback"):
        launcher.extend(["--profile", str(mismatch)])
    if mode not in ("fallback", "permissive-unconfirmed"):
        launcher.append("--strict")
    cmd = ([sys.executable] if mode == "stock" else launcher) + [str(fixture), str(marker), executor]
    result = {"mode": mode, "executor": executor, "domain": domain, "scope": scope, "command": cmd}
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
    env.update(ROS_DOMAIN_ID=str(domain), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST", ROSKVA_SCOPE=scope,
               ROSKVA_INSTANCE=scope, ROSKVA_SAMPLE_RATE="1", ROSKVA_TOKEN=secrets.token_hex(32),
               OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}", NO_PROXY="127.0.0.1")
    agent = None
    with receiver.changed:
        initial = len(receiver.signals)
    error = None
    try:
        # Keep the port bound but non-listening in the unconfirmed case. A different
        # process cannot accept the provider's records during that workload launch.
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            env["ROSKVA_PORT"] = str(reservation.getsockname()[1])
            if not unconfirmed:
                reservation.close()
                agent = start_agent(package / "roskva-agent", env)
                mark_receiver(env, receiver, scope + "-before")
            run = subprocess.run(cmd, cwd=package, env=env, capture_output=True, text=True, timeout=12)
            result.update(returncode=run.returncode, stderr=run.stderr, stdout=run.stdout)
            records = [json.loads(line) for line in marker.read_text().splitlines()] if marker.exists() else []
            result["workload_marks"] = records
            expected = [] if mode == "refuse" else ["startup", "callback", "raising", "caught"]
            if run.returncode != (78 if mode == "refuse" else 43) or [r["event"] for r in records] != expected:
                raise AssertionError("return code or durable startup/callback sequence differs")
            if enabled and "rclpy callable capture active" not in run.stderr:
                raise AssertionError("matching installed profile was not selected")
            if mode in ("fallback", "refuse") and "rclpy capture unavailable" not in run.stderr:
                raise AssertionError("runtime mismatch was not reported")
            if records and (len({r["pid"] for r in records}) != 1 or
                            records[1]["argument_type"] != "TimerInfo" or records[1]["release_ns"] <= 0 or
                            (records[-1]["exception_type"], records[-1]["message"]) !=
                            ("WheelFault", "wheel encoder unavailable")):
                raise AssertionError("argument or original wheel exception changed")
            if not unconfirmed:
                mark_receiver(env, receiver, scope + "-after")
            if mode == "traced":
                with receiver.changed:
                    if not receiver.changed.wait_for(lambda: bool(timer_spans(receiver.signals[initial:])), timeout=8):
                        raise TimeoutError("no timer span reached the receiver")
    except subprocess.TimeoutExpired as exc:
        # TimeoutExpired carries bytes even when subprocess.run requested text.
        result["timeout_s"] = exc.timeout
        result["stdout"] = (exc.stdout or b"").decode(errors="replace")
        result["stderr"] = (exc.stderr or b"").decode(errors="replace")
        error = repr(exc)
    except Exception as exc:
        error = repr(exc)
    finally:
        if agent is not None:
            agent.send_signal(signal.SIGINT)
            try:
                agent.wait(timeout=8)
            except subprocess.TimeoutExpired:
                agent.kill()
                agent.wait()
                error = error or "agent did not drain by the deadline"
        with receiver.changed:
            signals = list(receiver.signals[initial:])
        with (folder / "otlp.ndjson").open("w") as stream:
            for path, body in signals:
                stream.write(json.dumps({"path": path, "protobuf_base64": base64.b64encode(body).decode()}) + "\n")
        result["spans"] = timer_spans(signals)
        if mode != "traced" and result["spans"]:
            error = error or "unexpected callback telemetry from a control launch"
    if error is None and mode == "traced":
        spans = result["spans"]
        if len(spans) != 1:
            error = f"expected one captured timer, saw {len(spans)}"
        else:
            s = spans[0]
            correct = (s["name"], s.get("ros2.kind"), s.get("ros2.runtime"), s.get("ros2.outcome"),
                       s["resource"].get("ros2.scope"), s["status"]) == (
                           "ros2.callback.invoke", "timer", "rclpy", "error", scope, 2)
            if not correct or not s["start"] <= records[1]["unix_ns"] <= records[2]["unix_ns"] <= s["end"]:
                error = "captured error boundary, scope, status or time disagreed with the wheel"
    result.update(verdict="fail" if error else "pass", error=error)
    write_json(folder / "result.json", result)
    return result["verdict"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product-root", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--domain", type=int, default=77)
    args = parser.parse_args()
    if os.environ.get("ROS_DISTRO") != "lyrical":
        parser.error("activate the installed Lyrical runtime")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    package = args.product_root.resolve(strict=True)
    sys.path.insert(0, str(package / "verification"))
    from recovery_smoke import Receiver, ThreadingHTTPServer, start_agent
    fixture = Path(__file__).resolve().with_name("startup_wheel.py")
    launcher = package / "launch/roskva.py"
    actual = json.loads(subprocess.check_output([sys.executable, str(launcher), "profile"], cwd=package))
    write_json(out / "actual-profile.json", actual)
    mismatch = out / "mismatched-profile.json"
    write_json(mismatch, dict(actual, executors_sha256="0" * 64))
    files = [fixture, Path(__file__), package / "roskva-agent", launcher, package / "launch/rclpy_provider.py",
             package / "shared_io/roskva_wire.py", *adapter_files(package),
             *sorted((package / "launch/profiles").glob("*.json"))]
    before = {str(f): digest(f) for f in files}
    cases = [(mode, executor) for executor in ("single", "multi") for mode in ("stock", "traced", "unconfirmed")]
    cases.extend([("refuse", "single"), ("fallback", "single"),
                  ("permissive-unconfirmed", "single"), ("permissive-unconfirmed", "multi")])
    run_id = uuid4().hex[:12]
    write_json(out / "manifest.json", {"platform": platform.platform(), "architecture": platform.machine(),
               "domain": args.domain, "profile": actual, "sha256": before, "cases": cases, "run_id": run_id,
               "workload_timeout_s": 12, "export_timeout_s": 8, "command": [sys.executable, *sys.argv]})
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as receiver:
        receiver.signals, receiver.changed = [], threading.Condition()
        thread = threading.Thread(target=receiver.serve_forever, daemon=True)
        thread.start()
        try:
            verdicts = {}
            for mode, executor in cases:
                name = f"{mode}-{executor}"
                verdicts[name] = drive(mode, executor, out / name, package, fixture, mismatch, args.domain,
                                       f"startup-{run_id}-{name}", receiver, start_agent)
        finally:
            receiver.shutdown()
            thread.join(timeout=2)
    after = {str(f): digest(f) for f in files}
    write_json(out / "result.json", {"cases": verdicts, "hashes_after": after, "unchanged": before == after})
    print(json.dumps(verdicts))
    return int(before != after or "fail" in verdicts.values())


if __name__ == "__main__":
    raise SystemExit(main())
