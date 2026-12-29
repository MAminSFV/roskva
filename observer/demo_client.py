# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Generate a metadata-only client round trip against the wheel-controller fixture."""

import time


def main():
    import rclpy
    from example_interfaces.srv import AddTwoInts
    from rclpy.clock import Clock, ClockType
    from rclpy.qos import QoSProfile
    from rclpy.service_introspection import ServiceIntrospectionState

    with rclpy.init():
        node = rclpy.create_node("wheel_acceptance_client")
        try:
            client = node.create_client(AddTwoInts, "/toy/add")
            clock = Clock(clock_type=ClockType.SYSTEM_TIME)
            client.configure_introspection(clock, QoSProfile(depth=16), ServiceIntrospectionState.METADATA)
            if not client.wait_for_service(timeout_sec=15):
                raise RuntimeError("Wheel service unavailable after 15 seconds")
            deadline = time.monotonic() + 15
            while not node.count_subscribers("/toy/add/_service_event"):
                if time.monotonic() >= deadline:
                    raise RuntimeError("No event subscriber discovered within 15 seconds")
                rclpy.spin_once(node, timeout_sec=0.1)
            for _ in range(3):
                future = client.call_async(AddTwoInts.Request(a=19, b=23))
                rclpy.spin_until_future_complete(node, future, timeout_sec=10)
                if not future.done() or future.result().sum != 42:
                    raise RuntimeError("Wheel service failed to return 42 within 10 seconds")
                print("sum=42", flush=True)
                rclpy.spin_once(node, timeout_sec=0.25)
        finally:
            node.destroy_node()


if __name__ == "__main__":
    main()
