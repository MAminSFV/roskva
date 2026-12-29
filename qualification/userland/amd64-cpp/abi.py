# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Capture public headers, symbols and ELF headers before running the unchanged binary."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

root = Path(sys.argv[1]).resolve()
evidence = root / (sys.argv[3] if len(sys.argv) > 3 else "evidence")
evidence.mkdir(exist_ok=True)
stock = root / "project/.pixi/envs/default"
private = root / "work" / (sys.argv[2] if len(sys.argv) > 2 else "private")
def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()
def output(*args):
    return subprocess.check_output(list(map(str, args)), text=True)
def symbols(path):
    result = {}
    for row in output("nm", "-D", "--defined-only", "--format=posix", path).splitlines():
        name, kind, *_ = row.split()
        result[name] = kind
    return result
def headers(prefix):
    base = prefix / "include/rclcpp"
    return {str(p.relative_to(base)): digest(p) for p in base.rglob("*") if p.is_file()}
def details(name, path):
    txt = output("readelf", "--wide", "--file-header", "--dynamic", "--notes", "--string-dump=.comment", path)
    (evidence / (name + ".elf.txt")).write_text(txt)
    return {"sha256": digest(path), "soname_needed_rpath": [line.strip() for line in txt.splitlines()
                if any(field in line for field in ("(NEEDED)", "(SONAME)", "(RPATH)", "(RUNPATH)"))]}
stock_lib = stock / "lib/librclcpp.so"
private_lib = private / "lib/librclcpp.so"
old, new = symbols(stock_lib), symbols(private_lib)
h1, h2 = headers(stock), headers(private)
def data_sizes(path):
    result = {}
    for row in output("nm", "-D", "--defined-only", "--print-size", "--format=posix", path).splitlines():
        fields = row.split()
        if len(fields) == 4 and fields[1] in ("D","B","R","V","u","G","S"):
            result[fields[0]] = (fields[1], int(fields[3], 16))
    return result
old_data, new_data = data_sizes(stock_lib), data_sizes(private_lib)
missing = sorted(set(old) - set(new))
result = {"stock": details("stock-rclcpp", stock_lib), "private": details("private-rclcpp", private_lib),
          "stock_container": details("stock-container", stock / "lib/rclcpp_components/component_container"),
          "stock_fixture": details("stock-wheel", root / "work/wheel/lib/libwheel_components.so"),
          "type_or_binding_changes": {k: [v, new.get(k)] for k,v in old.items() if new.get(k) != v},
          "public_data_symbols_checked": len(old_data),
          "public_data_type_or_size_changes": {k:[v,new_data.get(k)] for k,v in old_data.items() if new_data.get(k) != v},
          "stock_export_count": len(old), "private_export_count": len(new),
          "missing_stock_exports": {key: old[key] for key in missing},
          "added_private_exports": {key: new[key] for key in sorted(set(new)-set(old))},
          "matching_public_header_count": sum(h1[name] == h2.get(name) for name in h1),
          "missing_stock_headers": sorted(set(h1)-set(h2)),
          "changed_stock_headers": sorted(name for name in h1.keys() & h2.keys() if h1[name] != h2[name]),
          "added_headers": sorted(set(h2)-set(h1)),
          "provider_sha256_on_build": digest(private_lib)}
for name, syms in (("stock", old), ("private", new)):
    (evidence / (name + ".symbols.txt")).write_text("".join(f"{kind} {symbol}\n" for symbol, kind in sorted(syms.items())))
(evidence / "abi.json").write_text(json.dumps(result, indent=2) + "\n")
differences = ("missing_stock_exports", "added_private_exports", "type_or_binding_changes",
               "public_data_type_or_size_changes", "missing_stock_headers", "changed_stock_headers", "added_headers")
if not old or not old_data or not h1 or any(result[key] for key in differences):
    raise SystemExit("The candidate differs from the stock ABI; inspect abi.json")
