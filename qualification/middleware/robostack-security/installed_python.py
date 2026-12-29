# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Verify automatic selection and ordinary rollback using an unchanged packaged wheel."""
import json
import os
from pathlib import Path
import subprocess
import sys

from check_ros_userland import check_callbacks, unpack
from ros_userland import capture

root=Path('/core')
out=Path('/results/python')
out.mkdir()
actual=json.loads(subprocess.check_output([sys.executable,str(root/'launch/roskva.py'),'profile']))
matches=[p.name for p in sorted((root/'launch/profiles').glob('*.json')) if json.loads(p.read_bytes())==actual]
if len(matches)!=1 or actual['rmw']!=os.environ['RMW_IMPLEMENTATION']:
    raise RuntimeError(f'unexpected archive fingerprint resolution {matches}')
result={'profile':actual,'packaged_match':matches[0],'cases':{}}
for name,mode in [('ordinary','stock'),('automatic','automatic'),('rollback','stock')]:
    path=out/name
    capture('callback',root,None,path,launch=mode,scope_prefix='sec')
    spans,_,_,_=unpack(path,'sec-callback')
    w=json.loads((path/'wheel-witness.json').read_bytes())
    cmd=json.loads((path/'command.json').read_bytes())
    if w['reply']!=42 or 71 not in w['observed_feedback'] or '--profile' in cmd or ('--strict' in cmd)!=(mode=='automatic'):
        raise RuntimeError('incorrect application or automatic-selector witness')
    if mode=='automatic':
        result['cases'][name]=check_callbacks(path,'sec-callback')['callback_histograms_and_spans']
    elif spans:
        raise RuntimeError('ordinary wheel produced callback spans')
    else:
        result['cases'][name]={}
(out/'score.json').write_text(json.dumps(result,indent=2)+'\n')
