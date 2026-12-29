# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run unchanged packaged Python wheel stock, under strict capture, and after rollback."""
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys

import rclpy
from rclpy.impl.implementation_singleton import rclpy_implementation
from std_msgs.msg import Int64
from check_ros_userland import check_callbacks, unpack
from ros_userland import capture


def main():
    out=Path('/results/python')
    out.mkdir()
    root=Path('/product')
    launch=[sys.executable,str(root/'launch/roskva.py')]
    with rclpy.init(args=[]):
        node=rclpy.create_node('enforcement_witness',start_parameter_services=False)
        try:
            allowed=node.create_subscription(Int64, '/wheel/ticks', lambda _:None, 10)
            try:
                node.create_subscription(Int64, '/wheel/private', lambda _:None, 10)
            except rclpy_implementation.RCLError:
                pass
            else:
                raise RuntimeError('direct stock node created a forbidden DDS reader')
            mapped={line.split()[-1] for line in Path('/proc/self/maps').read_text().splitlines() if 'libdds_security_' in line}
            if len(mapped)!=3:
                raise RuntimeError('Cyclone DDS plugins missing from the stock witness')
            (out/'enforce.json').write_text(json.dumps({'public_reader':allowed is not None, 'private_reader':'RCLError',
                                                       'plugins':sorted(mapped)},indent=2)+'\n')
        finally:
            node.destroy_node()
    refusal=subprocess.run([*launch,'run','--strict','/unreachable-sentinel.py'],capture_output=True)
    (out/'original-strict.log').write_bytes(refusal.stdout+refusal.stderr)
    if refusal.returncode !=78:
        raise RuntimeError('unexpected default packaged profile result')
    fp=out/'runtime-profile.json'
    fp.write_bytes(subprocess.check_output([*launch,'profile']))
    results={}
    for name,mode in [('ordinary','stock'),('explicit','explicit'),('rollback','stock')]:
        folder=out/name
        capture('callback',root,fp,folder,launch=mode,scope_prefix='sec')
        spans,_,_,_=unpack(folder,'sec-callback')
        witness=json.loads((folder/'wheel-witness.json').read_bytes())
        if witness['reply']!=42 or 71 not in witness['observed_feedback']:
            raise RuntimeError('unchanged wheel did not meet the functional witness')
        counts=Counter()
        ids=set()
        for span in spans:
            a=span['attributes']
            if (span['name']!='ros2.callback.invoke' or a['ros2.runtime']!='rclpy' or a['ros2.outcome']!='ok'
                   or not a['ros2.process.instance'].startswith(str(witness['wheel_pid'])+'-')):
                raise ValueError('incorrect callback provenance')
            counts[a['ros2.kind']]+=1
            ids.add(a['ros2.invocation'])
        if len(ids)!=len(spans) or (mode=='stock' and spans) or (mode=='explicit' and
                (counts['timer']<1 or counts['subscription']!=1 or counts['service']!=1)):
            raise RuntimeError(f'{name} callback count {counts}')
        if mode=='explicit':
            check_callbacks(folder,'sec-callback')
        results[name]={'counts':dict(counts),'invocations':len(ids),'witness':witness}
    (out/'score.json').write_text(json.dumps(results,indent=2)+'\n')

if __name__=='__main__':
    main()
