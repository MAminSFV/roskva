# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Run four predeclared SIGTERM pairs with the same wheel and default strict launcher."""
import argparse
import inspect
import json
import os
import platform
from pathlib import Path
import signal
import subprocess
import sys
import time
from zipfile import ZipFile

from ros_userland import capture, exercise_callbacks, save, sha


ORDER = ('stock', 'automatic', 'automatic', 'stock', 'stock', 'automatic', 'automatic', 'stock')


def signal_sources(product):
    import rclpy
    import rclpy.signals
    from rclpy.context import Context
    symbols = (rclpy.init, rclpy.spin, rclpy.try_shutdown, Context.try_shutdown, rclpy.signals.install_signal_handlers)
    blocks = {}
    for obj in symbols:
        lines, position = inspect.getsourcelines(obj)
        path = Path(inspect.getsourcefile(obj))
        blocks[obj.__qualname__] = {'module': obj.__module__, 'module_sha256': sha(path),
                                    'starts_at': position, 'source': ''.join(lines)}
    if hasattr(rclpy, 'InitContextManager'):
        cls = rclpy.InitContextManager
        blocks['InitContextManager'] = {'source':inspect.getsource(cls)}
    for name in ('launch/roskva.py', 'launch/rclpy_provider.py','examples/wheel-controller/controller.py',
                 *(p.relative_to(product).as_posix() for p in sorted((product / "adapters").rglob("*.py")))):
        path = product/name
        blocks[name] = {'sha256':sha(path), 'signal_lines': [text for text in path.read_text().splitlines()
                         if any(word in text for word in ('SIGTERM', 'SIGINT', 'signal.signal(', 'signal.sigaction('))]}
    return blocks


def one_case(product, directory, mode):
    audit = []
    def observe(event, args):
        if event == 'os.kill':
            audit.append({'event':event, 'pid':args[0], 'signal':int(args[1]), 'monotonic_ns':time.monotonic_ns()})
        if event == 'subprocess.Popen':
            audit.append({'event':event, 'command':args[1], 'monotonic_ns':time.monotonic_ns()})
    sys.addaudithook(observe)
    try:
        if mode=='stock':
            directory.mkdir()
            exercise_callbacks(product, None, dict(os.environ), directory, launch=mode, termination=signal.SIGTERM)
        else:
            capture('callback', product, None, directory, launch=mode, termination=signal.SIGTERM)
        result = json.loads((directory/'shutdown.json').read_bytes())
        witness = json.loads((directory/'wheel-witness.json').read_bytes())
        sends = [a for a in audit if a['event'] == 'os.kill' and a['pid'] == witness['wheel_pid']]
        starts = [a for a in audit if a['event'] == 'subprocess.Popen' and
                  str(product/'examples/wheel-controller/controller.py') in a['command']]
        assert len(starts) == len(sends) == 1 and sends[0]['signal'] == int(signal.SIGTERM)
        assert '--profile' not in starts[0]['command'] and ('--strict' in starts[0]['command']) == (mode=='automatic')
        assert result['sent_to_running_process'] and not result['forced']
        assert witness['reply'] == 42 and witness['published_tick'] == 71 and 71 in witness['observed_feedback']
        text=(directory/'wheel.log').read_text()
        answer={'functional':'pass','shutdown':result, 'workload':witness, 'wheel_process_launches':len(starts),
                'external_signals':sends, 'rcl_wait_set_error':'RCLError: failed to initialize wait set' in text,
                'reported_failure_site':'rclpy/_rclpy WaitSet in Executor._wait_for_ready_callbacks' if
                'wait_set = _rclpy.WaitSet(' in text else None}
    except Exception as exc:
        answer={'functional':'fail','error':f'{type(exc).__name__}: {exc}'}
    finally:
        save(directory/'harness-process-audit.json',audit)
    save(directory/'result.json', answer)
    return int(answer['functional']!='pass')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive',type=Path)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--product',type=Path)
    parser.add_argument('--mode',choices=['stock','automatic'])
    parser.add_argument('--execution', choices=('native','emulated'), default='emulated')
    args=parser.parse_args()
    out=args.out.resolve()
    if args.mode:
        return one_case(args.product.resolve(strict=True), out, args.mode)
    out.mkdir(parents=True,exist_ok=False)
    product=out/'product'
    with ZipFile(args.archive) as archive:
        archive.extractall(product)
        manifest=json.loads(archive.read('manifest.json'))
    assert all(sha(product/name)==value for name,value in manifest['sha256'].items())
    (product/'roskva-agent').chmod(0o755)
    save(out/'plan.json',{'case_order':ORDER,'pairs':4,'utc_before_cases_ns':time.time_ns(),'image_arch':platform.machine(),'execution':args.execution,
         'candidate_sha256':sha(args.archive),'members_verified':len(manifest['sha256']),
         'driver_sha256':sha(Path(__file__)),'wheel_runner_sha256':sha(Path(__file__).with_name('ros_userland.py')),
         'protocol':'Alternating AB/BA pairs. Fresh harness process and ROS domain per case. Each wheel receives one tick, answers 19 + 23, echoes 71, then receives one external SIGTERM. Capture every exit. No retries.'})
    save(out/'installed-source.json',signal_sources(product))
    result={}
    for i, mode in enumerate(ORDER):
        name=f'{i+1:02}-{mode}'
        env=dict(os.environ, ROS_DOMAIN_ID=str(110+i))
        command=[sys.executable,str(Path(__file__).resolve()),'--product',str(product),'--mode',mode,'--out',str(out/name)]
        with (out/(name+'.log')).open('xb') as log:
            child=subprocess.run(command,env=env,stdout=log,stderr=log)
        result[name]={'domain':110+i,'functional_prover_exit':child.returncode,'report':name+'/result.json'}
        print(name,child.returncode,flush=True)
    save(out/'matrix.json',result)
    return int(any(row['functional_prover_exit']!=0 for row in result.values()))


if __name__=='__main__':
    raise SystemExit(main())
