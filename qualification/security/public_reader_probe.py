# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run the installed observer with a diagnostic on the fixture's public service reader."""
import json
import os
from pathlib import Path
import runpy
import sys
import time

from rclpy.event_handler import SubscriptionEventCallbacks
from rclpy.node import Node


def main():
    create = Node.create_subscription
    output = Path(os.environ["PUBLIC_READER_TIMELINE"])
    with output.open("x", buffering=1) as records:
        def record(event, **fields):
            data = {"event": event, "unix_ns": time.time_ns(), "steady_ns": time.monotonic_ns(), **fields}
            records.write(json.dumps(data) + "\n")

        def matched(info):
            record("match_notification", current=info.current_count, change=info.current_count_change)

        def subscribe(self, msg_type, topic, callback, qos_profile, **kwargs):
            if topic != "/access/inspect_public/_service_event":
                return create(self, msg_type, topic, callback, qos_profile, **kwargs)
            if kwargs.get("event_callbacks") is not None:
                raise RuntimeError("fixture would replace installed event callbacks")

            def received(message):
                info = message.info
                record("delivery", phase=int(info.event_type), sequence=info.sequence_number,
                       gid=bytes(info.client_gid).hex(),
                       source_ns=info.stamp.sec * 10**9 + info.stamp.nanosec)
                return callback(message)

            record("create_enter")
            kwargs["event_callbacks"] = SubscriptionEventCallbacks(matched=matched)
            reader = create(self, msg_type, topic, received, qos_profile, **kwargs)
            record("create_return", matched_publishers=reader.get_publisher_count())
            return reader

        Node.create_subscription = subscribe
        sys.path.insert(0, os.getcwd())
        try:
            runpy.run_module("observer", run_name="__main__", alter_sys=True)
        finally:
            Node.create_subscription = create


if __name__ == "__main__":
    main()
