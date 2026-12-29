# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Read release ZIP ELF prerequisites and compare the binary identity to prior QEMU replay."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile


def inspect(archive, emulated, readelf, out):
    with zipfile.ZipFile(archive) as release:
        binary = release.read('roskva-agent')
        manifest = json.loads(release.read('manifest.json'))
    digest = hashlib.sha256(binary).hexdigest()
    assert digest == manifest['sha256']['roskva-agent']
    with tempfile.NamedTemporaryFile() as file:
        file.write(binary)
        file.flush()
        report = subprocess.check_output(
            [readelf,'-W','-h','-l','-d','-V','-A',file.name],text=True)
    needed = re.findall(r'\(NEEDED\).*Shared library: \[([^]]+)\]',report)
    versions = sorted(set(re.findall(r'Name: GLIBC_(\d+(?:\.\d+)+)',report)),
                      key=lambda v:tuple(map(int,v.split('.'))))
    interpreter = re.search(r'Requesting program interpreter: ([^\]]+)',report).group(1)
    target = manifest['rust_target']
    assert needed and versions
    original = json.loads(emulated.read_text())
    result = dict(target=target,scope='static ELF prerequisites, backed by prior emulated replay',
                  archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(), agent_sha256=digest,
                  interpreter=interpreter, needed=needed, glibc_symbol_versions=versions,
                  max_glibc_symbol_version=versions[-1], prior_emulated_sysroot=original['sysroot'],
                  matches_emulated_replay_binary=original['agent_sha256']==digest,
                  emulated_receipt=emulated.name,
                  emulated_receipt_sha256=hashlib.sha256(emulated.read_bytes()).hexdigest())
    (out/(target+'.txt')).write_text(report)
    (out/(target+'.json')).write_text(json.dumps(result,indent=2)+'\n')
    assert result['matches_emulated_replay_binary']
    print(target, interpreter, 'GLIBC_'+versions[-1], 'matches prior QEMU binary')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dist',type=Path,required=True)
    parser.add_argument('--emulated',type=Path,required=True)
    parser.add_argument('--readelf',default='readelf')
    parser.add_argument('--out',type=Path,required=True)
    options=parser.parse_args()
    options.out.mkdir(parents=True,exist_ok=False)
    for arch,prior in [('x86_64','amd64'),('armv7hf','armv7')]:
        inspect(options.dist/('roskva-linux-'+arch+'.zip'),options.emulated/(prior+'.json'),
                options.readelf,options.out)
