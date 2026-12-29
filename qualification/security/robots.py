# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""ROS-side oracle for a single domain of the two-robot scope/churn trial."""

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import secrets
import time


def run(tag, rounds, out):
    import rclpy
    from example_interfaces.srv import AddTwoInts
    from rclpy.clock import Clock, ClockType
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.qos import QoSProfile
    from rclpy.service_introspection import ServiceIntrospectionState
    from std_msgs.msg import String

    ns, topic, service = "/robot", "/robot/ticks", "/robot/add"
    with ExitStack() as stack:
        stack.enter_context(rclpy.init(args=[]))
        wheel = rclpy.create_node("wheel", namespace=ns, start_parameter_services=False)
        witness = rclpy.create_node("witness", namespace=ns, enable_rosout=False, start_parameter_services=False)
        for node in (wheel, witness):
            stack.callback(node.destroy_node)
        if tag == "beta":
            sensor = rclpy.create_node("extra_sensor", namespace=ns, enable_rosout=False, start_parameter_services=False)
            stack.callback(sensor.destroy_node)
        executor = SingleThreadedExecutor()
        executor.add_node(wheel)
        executor.add_node(witness)
        stack.callback(executor.shutdown)
        def wait(predicate, why):
            end = time.monotonic() + 10
            while not predicate():
                if time.monotonic() >= end:
                    raise RuntimeError("discovery/receipt deadline: " + why)
                executor.spin_once(timeout_sec=0.02)
        private = "synthetic-body-" + secrets.token_hex(16)
        received, events, graph = [], [], []
        def got_tick(msg):
            marker, ordinal = msg.data.rsplit("/", 1)
            if marker != private:
                raise AssertionError("received a message from another scope")
            received.append(int(ordinal))
        def add(request, response):
            response.sum = request.a + request.b
            return response
        def got_event(msg):
            info = msg.info
            if info.event_type in (info.REQUEST_SENT, info.RESPONSE_RECEIVED):
                events.append({"sequence": info.sequence_number, "gid": bytes(info.client_gid).hex(),
                               "phase": "request" if info.event_type == info.REQUEST_SENT else "response",
                               "stamp_ns": info.stamp.sec * 10**9 + info.stamp.nanosec})

        ticks = wheel.create_publisher(String, topic, 10)
        witness.create_subscription(String, topic, got_tick, 10)
        wheel.create_service(AddTwoInts, service, add)
        client = witness.create_client(AddTwoInts, service)
        # The underlying rcl client retains a pointer to the supplied clock.
        clock = Clock(clock_type=ClockType.SYSTEM_TIME)
        client.configure_introspection(clock, QoSProfile(depth=16), ServiceIntrospectionState.METADATA)
        witness.create_subscription(AddTwoInts.Event, service + "/_service_event", got_event, 16)
        wait(lambda: client.service_is_ready() and ticks.get_subscription_count() == 2
             and witness.count_subscribers(service + "/_service_event") == 2, "observer and oracle")
        names = set(map(tuple, witness.get_node_names_and_namespaces()))
        if not {("wheel", ns), ("witness", ns)} <= names:
            raise AssertionError("independent witness could not resolve both duplicate names")
        # Graph matches can precede the first delivered samples. Ask the driver to
        # release one probe only after it receives a readiness log from each robot.
        deadline = time.monotonic() + 25
        while not (out.parent / 'probe.ready').exists():
            if time.monotonic() >= deadline:
                raise RuntimeError('timed out qualifying the rosout data path')
            wheel.get_logger().warning('wheel readiness ' + tag)
            until = time.monotonic() + 0.25
            while time.monotonic() < until:
                executor.spin_once(timeout_sec=0.02)
        ticks.publish(String(data=f'{private}/-1'))
        wait(lambda: received == [-1], 'local warm-up tick')
        warm_call = client.call_async(AddTwoInts.Request(a=5, b=6))
        wait(warm_call.done, 'warm-up service reply')
        wait(lambda: len(events) == 2, 'warm-up client service events')
        assert warm_call.result().sum == 11
        warm = {'tick': received[0], 'reply': warm_call.result().sum, 'events': events.copy()}
        warm_path = out.parent / (tag + '-warmup.json')
        temp = warm_path.with_suffix('.tmp')
        temp.write_text(json.dumps(warm, indent=2) + '\n')
        temp.replace(warm_path)
        wait(lambda: (out.parent / 'score.ready').exists(), 'receiver confirmed premeasurement counts')
        received.clear()
        events.clear()
        logs = f"wheel scope marker {tag}"
        wheel.get_logger().warning(logs)
        count = 0
        for i in range(rounds):
            scratch = rclpy.create_node("transient_"+str(i), namespace=ns, enable_rosout=False, start_parameter_services=False)
            try:
                unused = f"/robot/unused_{tag}_{i}"
                scratch.create_publisher(String, topic, 10)
                unused_pub = scratch.create_publisher(String, unused, 10)
                def ready():
                    info = witness.get_publishers_info_by_topic(topic)
                    return ({p.node_name for p in info} == {"wheel", scratch.get_name()}
                            and witness.count_publishers(unused) == 1)
                wait(ready, "rotating ROS publishers")
                if unused_pub.get_subscription_count() or witness.count_subscribers(unused):
                    raise AssertionError("unexpected reader on unselected topic")
                unused_pub.publish(String(data=private))
                for _ in range(1 if tag == "alpha" else 2):
                    ticks.publish(String(data=f"{private}/{count}"))
                    count += 1
                    wait(lambda: len(received) == count, "numbered wheel tick")
                info = witness.get_publishers_info_by_topic(topic)
                graph.append({"node": scratch.get_name(), "topic": unused,
                              "selected_writers": sorted([p.node_name, bytes(p.endpoint_gid).hex()] for p in info),
                              "unselected_readers": unused_pub.get_subscription_count()})
                end = time.monotonic() + 0.14
                while time.monotonic() < end:
                    executor.spin_once(timeout_sec=0.02)
            finally:
                scratch.destroy_node()
            wait(lambda: witness.count_publishers(topic) == 1 and witness.count_publishers(unused) == 0,
                 "disappearance of transient endpoints")
        replies = []
        for _ in range(2 if tag == "alpha" else 3):
            future = client.call_async(AddTwoInts.Request(a=31, b=11))
            wait(future.done, "add reply")
            replies.append(future.result().sum)
        wait(lambda: len(events) == 2 * len(replies), "complete independent client events")
        if received != list(range(count)) or any(reply != 42 for reply in replies):
            raise AssertionError("incorrect public tick stream or service replies")
        evidence = {"tag": tag, "wheel": wheel.get_fully_qualified_name(), "witness": witness.get_fully_qualified_name(),
                "graph": graph, "active_nodes_during_churn": 3 + (tag == "beta"), "ticks": received,
                "events": events, "replies": replies, "log_marker": logs, "payload_canary": private}
        temporary = out.with_suffix('.tmp')
        temporary.write_text(json.dumps(evidence, indent=2) + '\n')
        temporary.replace(out)
        # Keep the existing DDS writers and matched subscriptions alive while the
        # receiver drains what has already been emitted. No scored record is resent.
        until = time.monotonic() + 25
        while not (out.parent / 'drain.finished').exists():
            if time.monotonic() >= until:
                raise RuntimeError('telemetry drain did not release the workload')
            executor.spin_once(timeout_sec=0.05)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True, choices=["alpha", "beta"])
    parser.add_argument("--rounds", type=int, required=True)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    run(args.tag, args.rounds, args.out)
