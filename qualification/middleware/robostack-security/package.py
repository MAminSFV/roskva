# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Issue one scoped Cyclone companion from an unchanged sealed provider and matching native evidence."""
from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import sys
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

ROOT=Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT/'native'))
from launch_profile import issue
from package_profile import LINUX_COMPANION_FILES


def parse(path):
    return json.loads(path.read_bytes())


def main():
    ap=ArgumentParser(description=__doc__)
    for name in ('parent','trial','out','receipt'):
        ap.add_argument('--'+name,type=Path,required=True)
    args=ap.parse_args()
    if args.out.exists() or args.receipt.exists():
        ap.error('choose fresh archive and receipt paths')
    trial=args.trial
    cases=[trial/f'{executor}-threaded-{delivery}.json' for executor in ('single','multi') for delivery in ('intra','rmw')]
    profile=issue(cases)
    doc=trial/'experimental/profile.json'
    activation=parse(trial/'activation.json')
    if (profile!=parse(doc) or profile['runtime']['rmw']!='rmw_cyclonedds_cpp' or profile['schema']!=2 or
        activation['runtime_profile']!=profile['runtime'] or activation['outer_timing']['verdict']!='pass' or
        not activation['loaded_provider_verified'] or not parse(trial/'rollback.json')['provider_absent']):
        raise ValueError('inconsistent activation evidence')
    handlers=trial/'handlers'
    if not handlers.is_dir():
        handlers=trial/'handlers-corrected'  # separately executed first native timer/service trials
    for handler in ('single-threaded','multi-threaded'):
        record=parse(handlers/f'{handler}.json')
        if (record['verdict']!='pass' or record['outer_timing']['verdict']!='pass' or
            parse(handlers/f'{handler}.manifest.json')['hashes_before']['profile']!=sha256(doc.read_bytes()).hexdigest()):
            raise ValueError('timer/service evidence mismatch')
    inputs={line.split()[0] for line in (trial/'inputs.sha256').read_text().splitlines()}
    parent=sha256(args.parent.read_bytes()).hexdigest()
    if parent not in inputs:
        raise ValueError('provider archive differs from source of evidence')
    with ZipFile(args.parent) as archive:
        members={n:archive.read(n) for n in LINUX_COMPANION_FILES}
    if (sha256(members['lib/librclcpp.so']).hexdigest()!=profile['runtime']['provider'] or
        members['launch_profile.py']!=(trial/'experimental/launch_profile.py').read_bytes()):
        raise ValueError('provider binary or launcher differs from native run')
    members.update({'profile.json':doc.read_bytes(),'README.md':Path(__file__).with_name('COMPANION.md').read_bytes()})
    members.update({'evidence/'+p.name:p.read_bytes() for p in cases})
    args.out.parent.mkdir(parents=True,exist_ok=True)
    with ZipFile(args.out,'x') as package:
        for name,body in sorted(members.items()):
            entry=ZipInfo(name); entry.create_system=3; entry.external_attr=0o100644<<16
            package.writestr(entry,body,compress_type=ZIP_DEFLATED)
    with ZipFile(args.out) as package:
        if package.testzip() or {n:package.read(n) for n in package.namelist()}!=members:
            raise ValueError('sealed archive verification failed')
    args.receipt.write_text(json.dumps({'parent_sha256':parent,'archive_sha256':sha256(args.out.read_bytes()).hexdigest(),
        'members':{n:sha256(b).hexdigest() for n,b in sorted(members.items())}},indent=2)+'\n')

if __name__=='__main__':
    main()
