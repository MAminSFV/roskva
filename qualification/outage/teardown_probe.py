# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Linux-only test probe for process-specific SIGINT teardown. Never reads process environments or memory."""
import json
from pathlib import Path
import signal
import subprocess
import threading
import time


# Limit the number of procfs files and time spent gathering one read-only sample.
MAX_THREADS = 48
SCAN_NS = 100_000_000
FIELDS = {'State', 'SigPnd', 'ShdPnd', 'SigBlk', 'SigIgn', 'SigCgt', 'voluntary_ctxt_switches', 'nonvoluntary_ctxt_switches'}


def stats(task):
    # A thread name may contain spaces and ')'. Fields following the final ')' start at stat field 3.
    fields = (task/'stat').read_text().rsplit(')',1)[1].split()
    return {'state':fields[0], 'utime_ticks':int(fields[11]), 'stime_ticks':int(fields[12]), 'start_ticks':int(fields[19])}


def sample(pid, start_ticks):
    proc = Path('/proc')/str(pid)
    begin = time.monotonic_ns()
    row = {'monotonic_ns':begin, 'unix_ns':time.time_ns(), 'threads':[]}
    try:
        if stats(proc)['start_ticks'] != start_ticks:
            row['identity_changed'] = True
            return row
        tasks = sorted((proc/'task').iterdir(), key=lambda p:int(p.name))
        row['listed_threads'] = len(tasks)
        for task in tasks[:MAX_THREADS]:
            if time.monotonic_ns()-begin >= SCAN_NS:
                break
            try:
                status = dict(l.split(':',1) for l in (task/'status').read_text().splitlines() if ':' in l)
                row['threads'].append({'tid':int(task.name),'comm':(task/'comm').read_text().strip(),
                    'wchan':(task/'wchan').read_text().strip(), **stats(task),
                    **{k:v.strip() for k,v in status.items() if k in FIELDS}})
            except (FileNotFoundError,ProcessLookupError):
                continue
    except OSError as error:
        row['procfs_error'] = error.errno
    finally:
        row['read_elapsed_ns'] = time.monotonic_ns()-begin
    return row


def stop_and_record(name, child, out):
    proc = Path('/proc')/str(child.pid)
    start_ticks = stats(proc)['start_ticks']
    samples = [sample(child.pid,start_ticks)]
    stop = threading.Event()
    def monitor():
        for offset in (0.2,1.0,4.0,5.90):
            if stop.wait(max(0, (sent+int(offset*1e9)-time.monotonic_ns())/1e9)):
                return
            samples.append(sample(child.pid,start_ticks))

    result = {'role':name,'pid':child.pid,'start_ticks':start_ticks,'signal':'SIGINT','deadline_ns':6_000_000_000,
              'samples':samples,'sampler_offsets_s':[0.2,1.0,4.0,5.90]}
    sent = time.monotonic_ns()
    result.update(send_begin_monotonic_ns=sent,send_unix_ns=time.time_ns())
    child.send_signal(signal.SIGINT)
    result['send_return_monotonic_ns'] = time.monotonic_ns()
    expiry = result['send_return_monotonic_ns']+result['deadline_ns']
    thread = threading.Thread(target=monitor,name='teardown-procfs',daemon=True)
    thread.start()
    try:
        code = child.wait(timeout=max(0,expiry-time.monotonic_ns())/1e9)
        result['forced'] = False
    except subprocess.TimeoutExpired:
        # The monitor samples independently. Never delay the SIGKILL to read procfs.
        result['deadline_expired_monotonic_ns'] = time.monotonic_ns()
        child.kill()
        result['kill_return_monotonic_ns'] = time.monotonic_ns()
        code = child.wait()
        result['forced'] = True
    finally:
        result['wait_observed_monotonic_ns'] = time.monotonic_ns()
        stop.set()
        thread.join(timeout=0.25)
    result['returncode'] = code
    (out/('teardown-'+name+'.json')).write_text(json.dumps(result,indent=2)+'\n')
    return not result['forced']
