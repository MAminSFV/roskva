# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check name-only discovery through a real ROS remap and the packaged OTLP exporter."""
import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time

from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from verification.recovery_smoke import Receiver
from verification.ros_userland import save, stop


def snapshot(body, topic):
    values = {}
    for resource in ExportMetricsServiceRequest.FromString(body).resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if not metric.name.startswith(("ros2.topic.", "ros2.graph.")):
                    continue
                data = metric.WhichOneof("data")
                point, = getattr(metric, data).data_points
                if metric.name.startswith("ros2.topic."):
                    labels = {a.key: a.value.string_value for a in point.attributes}
                    if labels.get("ros2.topic") != topic:
                        raise AssertionError(f"incorrect remapped label on {metric.name}: {labels}")
                values[metric.name] = point.count if data == "histogram" else point.as_int
    return values


def check(out):
    import rclpy
    from std_msgs.msg import Int64

    out.mkdir()
    prefix = "/remap_" + secrets.token_hex(6)
    alias, topic = prefix + "/input", prefix + "/actual"
    command = [sys.executable, "roskva", "observe", "--no-logs", "--interval", "0.2",
               "--topic-qos", "reliable", "--topic", alias, "--ros-args", "-r", alias + ":=" + topic]
    save(out / "command.json", command)
    with ExitStack() as stack:
        stack.enter_context(rclpy.init(args=[]))
        node = rclpy.create_node("remap_witness", namespace=prefix, enable_rosout=False)
        stack.callback(node.destroy_node)
        publisher = node.create_publisher(Int64, topic, 10)
        receiver = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver))
        receiver.changed, receiver.signals = threading.Condition(), []
        threading.Thread(target=receiver.serve_forever, daemon=True).start()
        stack.callback(receiver.shutdown)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ROSKVA_", "OTEL_"))}
        env.update(ROSKVA_PORT=str(port), ROSKVA_SCOPE=prefix[1:], NO_PROXY="127.0.0.1",
                   OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.server_port}")
        log = stack.enter_context((out / "observer.log").open("xb"))
        child = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=log)
        stack.callback(stop, child)
        cursor = 0

        def wait_for(total):
            nonlocal cursor
            deadline = time.monotonic() + 15
            latest = {}
            while child.poll() is None and time.monotonic() < deadline:
                rclpy.spin_once(node, timeout_sec=0.05)
                with receiver.changed:
                    packets = receiver.signals[cursor:]
                for path, body in packets:
                    cursor += 1
                    if path != "/v1/metrics":
                        raise AssertionError(f"unexpected signal {path}")
                    (out / f"metrics-{cursor:03}.pb").write_bytes(body)
                    latest = snapshot(body, topic)
                if latest.get("ros2.topic.observed.messages", 0) > total:
                    raise AssertionError(f"duplicate receipts: {latest}")
                if (latest.get("ros2.graph.nodes", 0) >= 1 and latest.get("ros2.graph.publishers", 0) >= 1
                        and latest.get("ros2.topic.publishers.visible") == latest.get("ros2.topic.publishers.matched") == 1
                        and latest.get("ros2.topic.coverage") == 1
                        and latest.get("ros2.topic.observed.messages") == total
                        and latest.get("ros2.topic.observed.gap", 0) == max(total - 1, 0)
                        and publisher.get_subscription_count() == 1 and node.count_subscribers(alias) == 0):
                    readers = node.get_subscriptions_info_by_topic(topic)
                    if len(readers) == 1 and readers[0].topic_type == "std_msgs/msg/Int64":
                        return latest
            raise AssertionError(f"expected {total} receipts on {topic}, observer exit {child.poll()}, saw {latest}")

        idle = wait_for(0)
        publisher.publish(Int64(data=-1))
        warm = wait_for(1)
        for value in range(3):
            publisher.publish(Int64(data=value))
        final = wait_for(4)
        save(out / "result.json", {"rmw": os.environ["RMW_IMPLEMENTATION"], "topic": topic,
                                   "reader_type": "std_msgs/msg/Int64", "idle": idle, "warm": warm,
                                   "final": final, "scored_receipts": 3})
    print("PASS: remapped Int64 reader, full writer coverage, three scored receipts and resolved OTLP labels")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    check(parser.parse_args().out)
