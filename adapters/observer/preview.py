# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""One local ROS discovery snapshot. Never create an agent, sender or log reader."""
import sys
import time
import uuid

from .core import graph_inventory, graph_snapshot


def _render(counts, inventory, report):
    print(f"Nodes {counts['nodes']} · Publishers {counts['publishers']} · "
          f"Subscriptions {counts['subscriptions']}")
    if report is not None:
        report(inventory)
    elif not counts["nodes"]:
        print("No other nodes visible. Check ROS_DOMAIN_ID, middleware and discovery settings "
              "in the same shell as your application. Try roskva preview --seconds 10.")
    else:
        print("Next, run roskva dashboard up for local Grafana or roskva test-export for an existing collector.")


def main(seconds, report=None):
    try:
        import rclpy
        from rclpy.node import Node
        from rclpy.utilities import get_rmw_implementation_identifier
    except ImportError:
        print("ROS unavailable. Source /opt/ros/lyrical/setup.bash and run roskva doctor.",
              file=sys.stderr)
        return 2

    with rclpy.init(args=[]):
        node = Node(f"roskva_preview_{uuid.uuid4().hex[:8]}", enable_rosout=False,
                    start_parameter_services=False)
        try:
            print(f"ROS domain {node.context.get_domain_id()} · {get_rmw_implementation_identifier()}")
            print(f"Discovering for {seconds}s · no log collection or OTLP export", flush=True)
            time.sleep(seconds)
            counts, inventory = graph_snapshot(node) if report is None else graph_inventory(node)
            _render(counts, inventory, report)
        finally:
            node.destroy_node()
    return 0
