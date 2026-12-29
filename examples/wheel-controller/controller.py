# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""ROS 2 Lyrical smoke fixture. Run with the Python interpreter from the ROS installation."""

import rclpy
from example_interfaces.srv import AddTwoInts
from rclpy.executors import ExternalShutdownException
from rclpy.impl.implementation_singleton import rclpy_implementation
from rclpy.node import Node
from std_msgs.msg import Int64


class WheelController(Node):
    def __init__(self):
        super().__init__('wheel_controller', namespace='/toy')
        self.latest_tick = None
        self.feedback = self.create_publisher(Int64, 'last_tick', 10)
        self.create_subscription(Int64, 'ticks', self.receive_tick, 10)
        self.create_timer(0.25, self.publish_feedback)
        self.create_service(AddTwoInts, 'add', self.add)

    def receive_tick(self, message):
        self.latest_tick = message.data
        self.get_logger().warning('wheel smoke tick received')

    def publish_feedback(self):
        if self.latest_tick is not None:
            self.feedback.publish(Int64(data=self.latest_tick))

    def add(self, request, response):
        response.sum = request.a + request.b
        return response


def main():
    with rclpy.init():
        node = WheelController()
        try:
            rclpy.spin(node)
        except (KeyboardInterrupt, ExternalShutdownException):
            pass
        except rclpy_implementation.RCLError:
            # Ctrl+C can invalidate the context while spin builds the next wait set.
            if node.context.ok():
                raise
        finally:
            node.destroy_node()


if __name__ == '__main__':
    main()
