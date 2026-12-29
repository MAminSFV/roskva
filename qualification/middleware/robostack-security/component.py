# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Call the stock, previously built wheel in an ordinary Enforce-mode component container."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import rclpy
from rclpy.impl.implementation_singleton import rclpy_implementation
from rclpy.utilities import get_rmw_implementation_identifier
from composition_interfaces.srv import LoadNode, ListNodes
from std_msgs.msg import Int64
from std_srvs.srv import Trigger


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def until(node, check, desc):
    deadline = time.monotonic()+12
    while not check():
        if time.monotonic() >= deadline:
            raise TimeoutError(desc)
        rclpy.spin_once(node, timeout_sec=0.05)


def request(node, cls, name, req=None):
    client = node.create_client(cls, name)
    try:
        if not client.wait_for_service(timeout_sec=12):
            raise TimeoutError(name)
        future = client.call_async(req if req is not None else cls.Request())
        until(node, future.done, name)
        return future.result()
    finally:
        node.destroy_client(client)


def main():
    out = Path('/results')
    prefix = Path(sys.prefix)
    wheel = Path('/wheel/lib/libwheel_components.so')
    stock = prefix/'lib/rclcpp_components/component_container'
    files = [stock, wheel, prefix/'lib/librclcpp.so', prefix/'lib/librmw_cyclonedds_cpp.so', prefix/'lib/libddsc.so',
             *(prefix/'lib'/f'libdds_security_{part}.so' for part in ('ac','auth','crypto'))]
    result = {'before': {str(p.resolve()):digest(p) for p in files}, 'domain':os.environ['ROS_DOMAIN_ID'],
              'strategy':os.environ['ROS_SECURITY_STRATEGY'], 'rmw':get_rmw_implementation_identifier()}
    if (os.environ.get('ROS_SECURITY_ENABLE')!='true' or result['strategy']!='Enforce' or
        result['rmw']!='rmw_cyclonedds_cpp'):
        raise ValueError('required secure scoped runtime missing')
    with (out/'missing-enclave.log').open('x') as log:
        denied = subprocess.run([str(stock),'--ros-args','--enclave','/sealed/missing'], stdout=log, stderr=log, timeout=10)
    result['missing_enclave_exit'] = denied.returncode
    if denied.returncode == 0:
        raise RuntimeError('unprovisioned component manager did not fail closed')
    with (out/'container.log').open('x') as log:
        child = subprocess.Popen([str(stock),'--ros-args','--enclave','/sealed/server','-r','__node:=sealed_container'],
                                 stdout=log, stderr=log)
        try:
            with rclpy.init(args=['--ros-args','--enclave','/sealed/client']):
                node = rclpy.create_node('sealed_referee',start_parameter_services=False)
                try:
                    values = []
                    sub = node.create_subscription(Int64,'/wheel/ticks', lambda msg: values.append(msg.data),10)
                    try:
                        forbidden=node.create_subscription(Int64,'/wheel/private',lambda _: None,10)
                    except rclpy_implementation.RCLError as exc:
                        result['private_reader'] = type(exc).__name__
                    else:
                        node.destroy_subscription(forbidden)
                        raise RuntimeError('unenforced private reader')
                    req=LoadNode.Request();req.package_name='roskva_wheel_components';req.plugin_name='wheel::Source'
                    load=request(node,LoadNode,'/sealed_container/_container/load_node',req)
                    if not load.success:
                        raise RuntimeError(load.error_message)
                    result['component_id'] = load.unique_id
                    result['component_name'] = load.full_node_name
                    listed=request(node,ListNodes,'/sealed_container/_container/list_nodes')
                    if list(listed.unique_ids)!=[load.unique_id] or list(listed.full_node_names)!=[load.full_node_name]:
                        raise RuntimeError('stock component manager did not start exactly one wheel')
                    until(node,lambda:sub.get_publisher_count()==1,'wheel publisher did not match independent reader')
                    replies=[]
                    for sequence in (1,2,3):
                        reply=request(node,Trigger,'/wheel/step')
                        if not reply.success or reply.message!=str(sequence):
                            raise RuntimeError(f'wrong prebuilt application response: {reply}')
                        replies.append(reply.message)
                        until(node,lambda:len(values)>=sequence,'missing emitted wheel tick')
                    if values != [1,2,3]:
                        raise RuntimeError('incorrect wheel application values')
                    result.update(replies=replies,ticks=values)
                    maps=Path('/proc',str(child.pid),'maps').read_text().splitlines()
                    loaded={line.split()[-1] for line in maps if '/' in line}
                    if not set(result['before']).issubset(loaded):
                        raise RuntimeError('compiled component or one of the pinned DDS/ROS libraries was not mapped')
                    result['mapped']={p:digest(Path(p)) for p in sorted(set(result['before']) & loaded)}
                finally:
                    node.destroy_node()
        finally:
            if child.poll() is None:
                child.send_signal(signal.SIGINT)
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    child.kill();child.wait(timeout=5)
            result['container_exit']=child.returncode
            result['after']={str(p.resolve()):digest(p) for p in files}
            (out/'application.json').write_text(json.dumps(result,indent=2)+'\n')
    if child.returncode or result['after']!=result['before']:
        raise RuntimeError('stock application exit or file hash mismatch')

if __name__=='__main__':
    main()
