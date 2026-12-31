# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise an installed profile preview on a disposable ROS 2 Lyrical domain."""
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import tempfile
import time
from uuid import uuid4


def preview(cli, profile, witness, topics, receiver):
    """Watch a real discovery session independently of its terminal report."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "ROSKVA_"))}
    env.update(OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.getsockname()[1]}",
               NO_PROXY="127.0.0.1")
    command = [cli, "preview", "--config", profile, "--seconds", "5"]
    def participants():
        return set(map(tuple, witness.get_node_names_and_namespaces()))

    seen = participants()
    deadline = time.monotonic() + 30
    first = last = None
    with tempfile.TemporaryFile(mode="w+") as report, subprocess.Popen(
            command, env=env, stdout=report, start_new_session=True) as proc:
        try:
            while proc.poll() is None:
                if time.monotonic() >= deadline:
                    raise TimeoutError("profile preview timed out")
                added = participants() - seen
                if any(name.startswith("roskva_preview_") for name, _ in added):
                    last = time.monotonic()
                    first = first or last
                for topic in topics:
                    if witness.get_subscriptions_info_by_topic(topic):
                        raise AssertionError(f"unexpected reader on fixture topic {topic}")
                for endpoint in witness.get_subscriptions_info_by_topic("/rosout"):
                    if endpoint.node_name.startswith("roskva_preview_"):
                        raise AssertionError("preview subscribed to /rosout")
                if select.select([receiver], [], [], 0.05)[0]:
                    raise AssertionError("connection to the OTLP endpoint during preview")
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
        report.seek(0)
        output = report.read()
        print(output, end="", flush=True)
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, command)
        if first is None or last - first < 1:
            raise AssertionError("insufficient independent discovery of the preview participant")
        return output


def check(output, expected):
    """Check actual rows, including missing entries and duplicate selections."""
    rows = {}
    for line in output.splitlines():
        if line.lstrip().startswith("/"):
            name, details = line.strip().split(maxsplit=1)
            if name in rows:
                raise AssertionError(f"duplicate row for {name}")
            rows[name] = details
    if rows.keys() != expected.keys():
        raise AssertionError(f"unexpected or missing rows {rows.keys() ^ expected.keys()}")
    for name, marker in expected.items():
        if marker not in rows[name]:
            raise AssertionError(f"expected {marker} for {name}, got {rows[name]}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roskva", type=Path, required=True, help="installed roskva executable")
    parser.add_argument("--domain", type=int, required=True, help="unused isolated ROS domain")
    args = parser.parse_args()
    if not 0 <= args.domain <= 230 or os.getenv("ROS_DISTRO") != "lyrical":
        parser.error("source ROS 2 Lyrical and specify an unused domain in 0–230")
    cli = args.roskva.resolve(strict=True)
    os.environ.update(ROS_DOMAIN_ID=str(args.domain), ROS_AUTOMATIC_DISCOVERY_RANGE="LOCALHOST")
    import rclpy
    from rclpy.utilities import get_rmw_implementation_identifier
    from std_msgs.msg import String

    root = "/trial_" + uuid4().hex[:10]
    robot = root + "/robot1"
    print(f"Domain {args.domain} · {get_rmw_implementation_identifier()} · {root}", flush=True)
    with ExitStack() as stack:
        stack.enter_context(rclpy.init(args=[]))
        drivers, topics, expected = [], [], {}
        for namespace in (robot, robot + "0", robot + "/debug"):
            node = rclpy.create_node("driver", namespace=namespace, start_parameter_services=False,
                                     cli_args=["--ros-args", "-r", "raw:=scan"])
            stack.callback(node.destroy_node)
            drivers.append(node)
            node.create_publisher(String, "raw", 10)
            topics.append(namespace + "/scan")
            expected[namespace + "/driver"] = "visible"
            expected[namespace + "/scan"] = "std_msgs/msg/String"

        receiver = stack.enter_context(socket.socket())
        receiver.bind(("127.0.0.1", 0))
        receiver.listen()
        profile = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "profile.yaml"
        # Positive control. Both robots and the excluded subtree must be discoverable.
        rules = f"""version: 1
nodes:
  include: ["{root}/**/driver"]
topics:
  include: ["{root}/**/scan", "{robot}/scan", "{robot}/pending"]
logs:
  enabled: true
  min_severity: WARN
  loggers:
    include: ["**"]
"""
        expected[robot + "/pending"] = "waiting"
        profile.write_text(rules)
        check(preview(cli, profile, drivers[0], topics, receiver), expected)
        profile.write_text(rules + f"""namespaces:
  include: ["{robot}"]
  exclude: ["{robot}/debug"]
""")
        selected = {name: status for name, status in expected.items()
                    if name.rpartition("/")[0] == robot}
        check(preview(cli, profile, drivers[0], topics, receiver), selected)
    print("PASS · two-robot profile preview, remap, exclusions, waiting and discovery-only checks")


if __name__ == "__main__":
    main()
