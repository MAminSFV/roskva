# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compare two real multi-threaded ROS timer invocations to an independent fixture."""
import argparse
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

ROOT = Path(__file__).resolve().parents[2]


def collect(listener, token, records, errors):
    try:
        with listener.accept()[0] as conn, conn.makefile("rb") as stream:
            if stream.readline(257) != token.encode() + b"\n":
                raise ValueError("invalid local producer credential")
            conn.sendall(b"OK\n")
            for line in stream:
                record = json.loads(line)
                if record["type"] == "callback":
                    records.append(record)
    except (ValueError, OSError) as error:
        errors.append(str(error))


def check(output):
    fixture = Path(__file__).with_name("concurrent_wheel.py")
    launcher = [sys.executable, str(ROOT / "launch/roskva.py")]
    tolerance_ns = 250_000
    records, errors = [], []
    with tempfile.TemporaryDirectory() as directory, socket.socket() as listener:
        work = Path(directory)
        profile = work / "profile.json"
        profile.write_bytes(subprocess.check_output([*launcher, "profile"]))
        witness = work / "witness.json"
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(15)
        token = secrets.token_hex(32)
        receiver = threading.Thread(target=collect, args=(listener, token, records, errors), daemon=True)
        receiver.start()
        env = {**os.environ, "ROSKVA_PORT": str(listener.getsockname()[1]), "ROSKVA_TOKEN": token}
        subprocess.run([*launcher, "run", "--strict", "--profile", str(profile), str(fixture), str(witness)],
                       check=True, timeout=20, env=env)
        receiver.join(timeout=2)
        body = sorted(json.loads(witness.read_text()).values(), key=lambda window: window[2])
    by_start = sorted(records, key=lambda r: r["start_unix_ns"])
    # Both timer wrappers normally enter within a few microseconds of the witness.
    # Permit either pairing when their starts are too close to distinguish by order.
    pairing = min((by_start, by_start[::-1]), key=lambda spans: sum(
        abs(s["start_unix_ns"] - wall) + abs(s["duration_ns"] - (end - start))
        for s, (start, end, wall) in zip(spans, body)))
    checks = {
        "count": len(records) == len(body) == 2,
        "transport_ok": not receiver.is_alive() and not errors,
        "two_entities": len({r["entity"] for r in records}) == 2,
        "two_invocations": len({r["invocation"] for r in records}) == 2,
        "one_incarnation": len({r["process"] for r in records}) == 1,
        "timer_callables": all((r["runtime"], r["kind"], r["boundary"], r["outcome"])
                              == ("rclpy", "timer", "invoke", "ok") for r in records),
        "witness_overlap": max(w[0] for w in body) < min(w[1] for w in body),
        "intervals_match": all(abs(r["duration_ns"] - (end - start)) <= tolerance_ns
                               and abs(r["start_unix_ns"] - wall) <= tolerance_ns
                               for r, (start, end, wall) in zip(pairing, body)),
    }
    result = {"executor": "MultiThreadedExecutor(2)", "tolerance_ns": tolerance_ns,
              "fixture_sha256": hashlib.sha256(fixture.read_bytes()).hexdigest(),
              "checks": checks, "witness_monotonic_start_end_and_wall_start_ns": body,
              "callback_records": records}
    output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(checks))
    return int(not all(checks.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    sys.exit(check(parser.parse_args().out))
