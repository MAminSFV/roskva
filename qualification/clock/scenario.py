# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Drive real ROS service metadata across controlled /clock updates."""

from contextlib import ExitStack, contextmanager
from functools import partial
import multiprocessing
import time


def system_client_worker(connection, namespace):
    import rclpy
    from example_interfaces.srv import AddTwoInts
    from rclpy.clock import Clock, ClockType
    from rclpy.qos import QoSProfile
    from rclpy.service_introspection import ServiceIntrospectionState

    with connection, rclpy.init(args=[]):
        node = rclpy.create_node("clock_second_client", namespace=namespace, enable_rosout=False)
        try:
            client = node.create_client(AddTwoInts, namespace + "/system")
            clock = Clock(clock_type=ClockType.SYSTEM_TIME)
            client.configure_introspection(clock, QoSProfile(depth=16),
                                           ServiceIntrospectionState.METADATA)
            if not client.wait_for_service(timeout_sec=12):
                raise TimeoutError("second client could not discover the wheel")
            connection.send("ready")
            while (values := connection.recv()) is not None:
                a, b = values
                future = client.call_async(AddTwoInts.Request(a=a, b=b))
                rclpy.spin_until_future_complete(node, future, timeout_sec=12)
                if not future.done():
                    raise TimeoutError("second client did not receive a wheel reply")
                connection.send(future.result().sum)
        finally:
            node.destroy_node()


@contextmanager
def separate_system_client(namespace):
    # Some RMWs allocate request numbers process-wide. A second stock process
    # gives the independent clients separate counters without modifying metadata.
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    process = context.Process(target=system_client_worker, args=(child, namespace))
    process.start()
    child.close()
    try:
        if not parent.poll(16) or parent.recv() != "ready":
            raise RuntimeError("second service client failed to start")
        yield parent
    finally:
        if process.is_alive():
            try:
                parent.send(None)
            except (BrokenPipeError, EOFError):
                pass
        parent.close()
        process.join(timeout=3)
        if process.is_alive():
            process.terminate()
            process.join()


def run(mode, namespace, gate, rate):
    import rclpy
    from example_interfaces.srv import AddTwoInts
    from rcl_interfaces.msg import Log
    from rclpy.clock import Clock, ClockType
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.parameter import Parameter
    from rclpy.qos import QoSProfile
    from rclpy.service_introspection import ServiceIntrospectionState
    from rosgraph_msgs.msg import Clock as ClockMessage

    with ExitStack() as stack:
        stack.enter_context(rclpy.init(args=[]))
        client_node = rclpy.create_node("clock_client", namespace=namespace, enable_rosout=False,
            parameter_overrides=[Parameter("use_sim_time", value=mode != "unix")])
        server_node = rclpy.create_node("clock_wheel", namespace=namespace, enable_rosout=False)
        for node in (client_node, server_node):
            stack.callback(node.destroy_node)
        driver = SingleThreadedExecutor()
        driver.add_node(client_node)
        wheel = SingleThreadedExecutor()
        wheel.add_node(server_node)
        for executor in (driver, wheel):
            stack.callback(executor.shutdown)
        clock = client_node.get_clock() if mode != "unix" else Clock(clock_type=ClockType.SYSTEM_TIME)
        source = client_node.create_publisher(ClockMessage, "/clock", 10)
        logs = client_node.create_publisher(Log, "/rosout", 10)
        events, replies, issued_logs = [], [], []
        serviced = 0

        def wait(condition, executor=driver, label="condition", limit=None):
            until = time.monotonic() + 12
            if limit is not None:
                until = min(until, limit)
            while not condition():
                if time.monotonic() > until:
                    raise RuntimeError("timeout waiting for " + label)
                executor.spin_once(timeout_sec=0.03)

        def move(seconds):
            sample = ClockMessage()
            sample.clock.sec = seconds
            wait(lambda: source.get_subscription_count() > 0, label="/clock reader")
            source.publish(sample)
            wait(lambda: clock.now().nanoseconds == seconds * 10**9, label=f"ROS clock {seconds}s")

        def add(request, response):
            nonlocal serviced
            response.sum = request.a + request.b
            serviced += 1
            return response

        def capture(service, event):
            info = event.info
            if info.event_type in (info.REQUEST_SENT, info.RESPONSE_RECEIVED):
                events.append({"service": service, "gid": bytes(info.client_gid).hex(),
                               "sequence": int(info.sequence_number),
                               "phase": "request" if info.event_type == info.REQUEST_SENT else "response",
                               "stamp_ns": info.stamp.sec * 10**9 + info.stamp.nanosec})

        cases = {"simulated": ["paused", "backward", "forward"],
                 "unknown": ["unclassified", "disabled", "idle"], "unix": ["system"]}[mode]
        clients = {}
        remote = None
        for case in cases:
            service = namespace + "/" + case
            server_node.create_service(AddTwoInts, service, add)
            client_node.create_subscription(AddTwoInts.Event, service + "/_service_event", partial(capture, service), 16)
            clients[case] = []
            client = client_node.create_client(AddTwoInts, service)
            state = ServiceIntrospectionState.OFF if case == "disabled" else ServiceIntrospectionState.METADATA
            client.configure_introspection(clock, QoSProfile(depth=16), state)
            clients[case].append(client)
            if case == "system":
                remote = stack.enter_context(separate_system_client(namespace))

        def issue(client, a, b):
            if client is remote:
                remote.send((a, b))
                return remote.poll, remote.recv
            future = client.call_async(AddTwoInts.Request(a=a, b=b))
            return future.done, lambda: future.result().sum

        for case in cases:
            service = namespace + "/" + case
            wait(lambda: all(c.service_is_ready() for c in clients[case]), label="wheel " + case)
            wait(lambda: client_node.count_subscribers(service + "/_service_event") >= 2,
                 label="independent witness and observer " + case)
        wait(lambda: logs.get_subscription_count() >= 1, label="observer /rosout reader")
        if remote is not None:
            clients["system"].append(remote)

        def send_log(body):
            message = Log()
            message.stamp = clock.now().to_msg()
            message.name, message.msg, message.level = "clock_wheel", body, 30
            logs.publish(message)
            return {"body": message.msg, "stamp_ns": message.stamp.sec * 10**9 + message.stamp.nanosec}

        if mode != "unix":
            move(42)
        for case in cases:
            if case in ("disabled", "idle"):
                continue
            for index, client in enumerate(clients[case]):
                def warm(attempt, limit):
                    sent = len(events)
                    due = serviced + 1
                    done, answer = issue(client, 41, 1)
                    wait(lambda: serviced == due, wheel, "warm-up wheel callback", limit)
                    wait(done, label="warm-up response", limit=limit)
                    if answer() != 42:
                        raise AssertionError("incorrect warm-up result")
                    marker = f"{namespace}/warm/{case}/{index}/{attempt}"
                    send_log(marker)
                    until = min(limit, time.monotonic() + 0.4)
                    while len(events)-sent < 2 and time.monotonic() < until:
                        driver.spin_once(timeout_sec=0.02)
                    return marker, events[sent:]
                gate.step(namespace+"/"+case, index, mode, rate, warm)
        gate.seal()
        events.clear()
        tests = {"simulated": [("paused", 80, 80), ("backward", 80, 12), ("forward", 12, 20000)],
                 "unknown": [("unclassified", 7, 9), ("disabled", 9, 10)],
                 "unix": [("system", None, None)] * 5}[mode]
        for index, (case, before, after) in enumerate(tests):
            if before is not None:
                move(before)
            sent = len(events)
            count = len(clients[case])
            pending = [issue(c, index + 1, 41-index) for c in clients[case]]
            if case != "disabled":
                wait(lambda: len(events) == sent + count, label="captured request(s) for " + case)
            # The wheel executor has not received a spin since the requests were issued.
            # Hold it until the service source clock reaches the test's selected response time.
            if after is not None:
                move(after)
            due = serviced + count
            wait(lambda: serviced == due, wheel, "wheel callback(s) for " + case)
            wait(lambda: all(done() for done, _ in pending), label="client future(s) for " + case)
            replies.extend(answer() for _, answer in pending)
            if case != "disabled":
                wait(lambda: len(events) == sent + count * 2, label="captured response(s) for " + case)
            issued_logs.append(send_log(f"{namespace}/{case}/log/{index}"))
        until = time.monotonic() + 0.35
        while time.monotonic() < until:
            driver.spin_once(timeout_sec=0.03)
        if any(value != 42 for value in replies):
            raise AssertionError("unexpected wheel reply")
        return {"client_events": events, "workload_replies": replies, "workload_logs": issued_logs,
                "client_configuration": {case: ("off" if case == "disabled" else "metadata") for case in cases}}

if __name__ == "__main__":
    import argparse
    import json
    from pathlib import Path
    from gate import Gate
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["simulated", "unknown", "unix"], required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--witness", type=Path, required=True)
    parser.add_argument("--gate-port", type=int, required=True)
    parser.add_argument("--sample-rate", type=int, required=True)
    options = parser.parse_args()
    gate = Gate(options.gate_port, options.witness.with_name("readiness.json"))
    options.witness.write_text(json.dumps(run(options.mode, options.namespace, gate, options.sample_rate), indent=2) + "\n")
