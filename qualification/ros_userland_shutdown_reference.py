# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Negative control for shutdown during wait-set creation. Leave RCLError unhandled."""
import rclpy
from rclpy.executors import ExternalShutdownException

# The location probe puts the extracted wheel directory first on sys.path.
from controller import WheelController


if __name__ == "__main__":
    with rclpy.init():
        node = WheelController()
        try:
            rclpy.spin(node)
        except (KeyboardInterrupt, ExternalShutdownException):
            pass
        finally:
            node.destroy_node()
