# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Re-evaluate the secure callback witnesses and decoded OTLP after transfer from the target."""
from argparse import ArgumentParser
import base64
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys
from zipfile import ZipFile

ROOT=Path(__file__).resolve().parents[3]
sys.path[:0]=[str(ROOT/'native/tests'),str(ROOT/'native'),str(ROOT/'verification')]
from check_ros_userland import check_callbacks, unpack
from dispatch_timing import compare as check_subscriptions
from evidence import Evidence
from handler_timing import compare as check_handlers
from launch_profile import issue


def read(path):
    return json.loads(path.read_bytes())


def verify(trial):
    cases=[trial/f'{e}-threaded-{d}.json' for e in ('single','multi') for d in ('intra','rmw')]
    profile=issue(cases)
    assert profile==read(trial/'experimental/profile.json')
    assert read(trial/'ordinary.json')['provider_absent'] and read(trial/'rollback.json')['stock_mapping_verified']
    assert read(trial/'activation.json')['runtime_profile']==profile['runtime']
    assert (trial/'original-strict.exit').read_text().strip()=='78'
    result={'profile':profile['runtime'],'pressure_or_timing_gate':'separate V5 campaign', 'subscriptions':{}, 'handlers':{}}
    for path in cases+[trial/'activation.json']:
        report=read(path)
        manifest=read(path.with_suffix('.manifest.json'))
        assert 'Found security directory' in path.with_suffix('.log').read_text()
        clock=check_subscriptions(report['witness'],report['spans'],report['delivery'],manifest['timing_limits'])
        assert clock['verdict']=='pass' and report['histogram_count']==6 and report['unchanged_hashes_verified']
        result['subscriptions'][path.stem]={'dispatches':len(report['spans']),'outer_timing':clock['verdict']}
    handlers=trial/'handlers'
    if not handlers.is_dir():
        handlers=trial/'handlers-corrected'
    for executor in ('single-threaded','multi-threaded'):
        path=handlers/f'{executor}.json'
        record=read(path)
        m=read(path.with_suffix('.manifest.json'))
        wire=path.with_suffix('.ndjson')
        assert sha256(wire.read_bytes()).hexdigest()==record['wire_sha256']
        ev=Evidence(entity=None)
        for line in wire.read_bytes().splitlines():
            packet=json.loads(line)
            if packet['path']=='/v1/traces':
                ev.ingest(base64.b64decode(packet['protobuf_base64'],validate=True))
        spans=sorted(ev.snapshot(),key=lambda s:s['start'])
        assert spans==sorted(record['spans'],key=lambda s:s['start'])
        clock=check_handlers(record['witness'],spans,m['limits'])
        counts=dict(Counter(s['ros2.kind'] for s in spans))
        assert clock['verdict']=='pass' and counts==record['histogram_counts_by_kind']
        assert record['unchanged_hashes_verified'] and record['mapped_files_verified']
        result['handlers'][path.stem]={'counts':counts,'timing':{k:len(v['dispatches']) for k,v in clock['kinds'].items()}}
    python=trial/'python'
    for stock in ('ordinary','rollback'):
        assert not unpack(python/stock,'sec-callback')[0]
    counts=check_callbacks(python/'explicit','sec-callback')['callback_histograms_and_spans']
    assert counts==read(python/'score.json')['explicit']['counts']
    result['python']={'counts':counts,'ordinary_spans':0,'rollback_spans':0}
    return result


def verify_installed(folder, core, cyclone, fast):
    receipts={}
    inputs={line.split()[0] for line in (folder/'inputs.sha256').read_text().splitlines()}
    for archive,label in ((core,'core'),(cyclone,'cyclone'),(fast,'fast')):
        fingerprint=sha256(archive.read_bytes()).hexdigest()
        assert fingerprint in inputs
        with ZipFile(archive) as bundle:
            members={n:sha256(bundle.read(n)).hexdigest() for n in bundle.namelist()}
        assert members==read(folder/(label+' members.json'))
        receipts[label]={'archive_sha256':fingerprint,'verified_members':len(members)}
    for label,rmw in (('cyclone','rmw_cyclonedds_cpp'),('fast','rmw_fastrtps_cpp')):
        path=folder/label
        assert (path/'exit.txt').read_text().strip()=='0'
        python=path/'python'
        selector=read(python/'score.json')
        assert selector['profile']['rmw']==rmw
        with ZipFile(core) as archive:
            assert json.loads(archive.read('launch/profiles/'+selector['packaged_match']))==selector['profile']
        for name in ('ordinary','automatic','rollback'):
            app=read(python/name/'wheel-witness.json')
            command=read(python/name/'command.json')
            assert app['reply']==42 and 71 in app['observed_feedback'] and '--profile' not in command
            if name=='automatic':
                assert '--strict' in command
                counts=check_callbacks(python/name,'sec-callback')['callback_histograms_and_spans']
                assert counts==selector['cases'][name]
            else:
                assert '--strict' not in command and not unpack(python/name,'sec-callback')[0]
        native=read(path/'strict.json')
        manifest=read(path/'strict.manifest.json')
        secure='Found security directory' in (path/'strict.log').read_text()
        assert secure==(label=='cyclone') and native['loaded_provider_verified'] and native['unchanged_hashes_verified']
        with ZipFile(cyclone if label=='cyclone' else fast) as package:
            assert json.loads(package.read('profile.json'))['runtime']==native['runtime_profile']
        clock=check_subscriptions(native['witness'],native['spans'],native['delivery'],manifest['timing_limits'])
        assert clock['verdict']=='pass' and native['histogram_count']==6
        rollback=read(path/'rollback.json')
        assert rollback['provider_absent'] and rollback['stock_mapping_verified']
        receipts[label].update(rmw=rmw,security_enforced=secure,python_selector=selector['packaged_match'],
                               python_counts=counts,python_stock_spans=0,python_rollback_spans=0,
                               native_dispatches=6,native_outer_timing=clock['verdict'],native_stock_rollback=True)
    return receipts

if __name__=='__main__':
    if not __debug__:
        raise RuntimeError('enable assertions for qualification')
    parser=ArgumentParser(description=__doc__)
    parser.add_argument('trial',type=Path)
    parser.add_argument('--archives',type=Path,nargs=3,metavar=('CORE','CYCLONE_CPP','FAST_CPP'),
                        help='audit fresh installed receipts instead of pre-issue qualification')
    parser.add_argument('--out',type=Path,required=True)
    a=parser.parse_args()
    r=verify_installed(a.trial,*a.archives) if a.archives else verify(a.trial)
    with a.out.open('x') as file:
        json.dump(r,file,indent=2);file.write('\n')
