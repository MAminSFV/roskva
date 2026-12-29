# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check enforcement and loaded plugins for the exact live observer enclave before export."""
import hashlib
import json
from pathlib import Path
import rclpy
from rclpy.impl.implementation_singleton import rclpy_implementation
from std_msgs.msg import Int64

with rclpy.init(args=['--ros-args','--enclave','/live/observer']):
    node=rclpy.create_node('dds_referee',start_parameter_services=False)
    try:
        permitted=node.create_subscription(Int64,'/secure_wheel/ticks',lambda msg:None,10)
        try:
            node.create_subscription(Int64,'/access/private',lambda msg:None,10)
        except rclpy_implementation.RCLError:
            pass
        else:
            raise RuntimeError('denied DDS reader was created')
        paths={line.split()[-1] for line in Path('/proc/self/maps').read_text().splitlines() if 'libdds_security_' in line}
        assert len(paths)==3
        print(json.dumps({'enclave':'/live/observer','permitted':permitted is not None,'denied':'RCLError',
                          'domain':node.context.get_domain_id(),'plugins':{p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in sorted(paths)}}))
    finally:
        node.destroy_node()
