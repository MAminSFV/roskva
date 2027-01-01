# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Local file and terminal boundary for the Rust observation profile engine."""
from collections import Counter
import json
import os
import stat
import subprocess
import sys

from .environment import AGENT, preview_env

MAX_PROFILE = 64 * 1024
MAX_PREVIEW = 4 * 1024 * 1024


class ProfileError(RuntimeError):
    """An invalid profile or failed offline engine invocation."""


class SnapshotTooLarge(ProfileError):
    """Discovery exceeded the bounded input size. Retry on a later snapshot."""


def _display(value):
    """Keep untrusted file names, diagnostics and graph fields on one terminal line."""
    return value if value.isprintable() else ascii(value)[1:-1]


def _engine(action, payload):
    try:
        result = subprocess.run([AGENT, "profile", action], input=payload, capture_output=True,
                                env=preview_env(os.environ), timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProfileError("Cannot run the offline profile engine. Check the roskva-agent installation.") from exc
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        if detail.startswith("roskva-agent: roskva-agent serve | replay"):
            raise ProfileError("This agent lacks observation profiles. Run just build in a checkout "
                               "or install a matching Roskva package.")
        raise ProfileError(_display(detail) or f"Profile {action} failed.")
    try:
        report = json.loads(result.stdout)
        if not (isinstance(report, dict) and isinstance(report.get("warnings"), list)
                and all(isinstance(warning, str) for warning in report["warnings"])):
            raise ValueError
        return report
    except ValueError as exc:
        raise ProfileError("Invalid response from the offline profile engine.") from exc


def _load(path):
    def nonblocking(name, flags):
        return os.open(name, flags | os.O_NONBLOCK)

    try:
        with open(path, "rb", opener=nonblocking) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ProfileError("Expected a regular YAML file.")
            data = stream.read(MAX_PROFILE + 1)
    except OSError as exc:
        raise ProfileError(f"Cannot open {_display(str(path))} ({exc.strerror}).") from exc
    if len(data) > MAX_PROFILE:
        raise ProfileError("Profile exceeds 64 KiB.")
    try:
        yaml = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProfileError("Profile must be UTF-8.") from exc
    return yaml, _engine("validate", data)


def _warnings(report):
    for warning in report["warnings"]:
        print(f"Warning · {_display(warning)}", file=sys.stderr)


def validate(path):
    _, report = _load(path)
    _warnings(report)
    print(f"Valid observation profile · {_display(str(path))}")
    return 0


def _rows(label, nodes, topics, limits=None):
    def header(kind, rows):
        visible = sum(bool(value) for value in rows.values())
        budget = f" · {len(rows)}/{limits[kind]} names" if limits else ""
        print(f"{label} {kind} · {visible} visible · {len(rows) - visible} waiting{budget}")

    header("nodes", nodes)
    for name, count in sorted(nodes.items()):
        status = f"{count} visible" if count else "waiting"
        print(f"  {_display(name)} · {status}")
    header("topics", topics)
    for name, types in sorted(topics.items()):
        details = "waiting for publisher"
        if types:
            interfaces = ", ".join(map(_display, sorted(set(types))))
            count = len(types)
            details = f"{interfaces} · {count} publisher{'s' if count != 1 else ''}"
        print(f"  {_display(name)} · {details}")


def list_inventory(graph):
    _rows("Discovered", Counter(graph["nodes"]), graph["topics"])


def _logs(policy):
    if not policy["enabled"]:
        print("ROS logs · disabled")
        return
    loggers = policy["loggers"]
    include = ", ".join(loggers["include"])
    exclude = ", ".join(loggers["exclude"]) or "none"
    print(_display(f"ROS logs · {policy['min_severity']} and above · include {include} · exclude {exclude}"))
    print("The shared /rosout reader receives other participants' logs before filtering. "
          "Logger names cannot prove node ownership.")
    print("Forwarded logs retain the body, source location and timestamp.")


def prepare_report(path):
    """Validate before joining discovery, then resolve the same bytes even if the file changes."""
    yaml, _ = _load(path)

    def report(graph):
        payload = encode_snapshot({"yaml": yaml, "graph": graph})
        plan = _engine("preview", payload)
        print(f"Observation scope · {_display(os.getenv('ROSKVA_SCOPE', 'local'))}")
        try:
            _warnings(plan)
            _rows("Selected", plan["nodes"], plan["topics"], plan["limits"])
            _logs(plan["logs"])
        except (AttributeError, KeyError, TypeError) as exc:
            raise ProfileError("Invalid selection response from the offline profile engine.") from exc
        print("Preview only. No application subscriptions created. Publisher visibility does not verify delivery.")

    return report


def encode_snapshot(snapshot):
    payload = bytearray()
    encoder = json.JSONEncoder(separators=(",", ":"))
    for chunk in encoder.iterencode(snapshot):
        payload.extend(chunk.encode())
        if len(payload) > MAX_PREVIEW:
            raise SnapshotTooLarge("Discovery snapshot exceeds the 4 MiB preview limit.")
    return bytes(payload)


def live_snapshot(path, no_logs=False):
    """Keep file access in the caller's cwd. Preflight both native components before export."""
    from adapters.observer.profile import ProfileSession

    yaml, report = _load(path)
    data = yaml.encode()
    ProfileSession(data).close()
    try:
        policy = report["logs"]
        if no_logs or not policy["enabled"]:
            print("ROS logs · disabled", flush=True)
        else:
            print(f"ROS logs · {policy['min_severity']} and above · "
                  f"{len(policy['loggers']['include'])} include and {len(policy['loggers']['exclude'])} exclude rules",
                  flush=True)
    except (KeyError, TypeError) as exc:
        raise ProfileError("Invalid log policy response. Check the Roskva installation.") from exc
    return data
