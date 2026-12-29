# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Assemble an experimental bundle from the exact exercised files and strict four-case evidence."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
from zipfile import ZipFile, ZIP_DEFLATED


def digest(data):
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parent", type=Path, required=True)
    parser.add_argument("--trial", type=Path, required=True, help="directory from cyclone_cpp.sh")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    if args.receipt.exists() or args.out.exists():
        parser.error("choose new artifact and receipt paths")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "native"))
    from launch_profile import issue
    from package_profile import LINUX_COMPANION_FILES
    cases = [args.trial / f"{e}-threaded-{d}.json" for e in ("single", "multi") for d in ("intra", "rmw")]
    profile = issue(cases)
    tested = (args.trial / "experimental/profile.json").read_bytes()
    activation = json.loads((args.trial / "experimental-launch.json").read_bytes())
    ordinary = json.loads((args.trial / "ordinary.json").read_bytes())
    if (json.loads(tested) != profile or profile["runtime"]["rmw"] != "rmw_cyclonedds_cpp"
            or activation["runtime_profile"] != profile["runtime"] or activation["outer_timing"]["verdict"] != "pass"
            or not activation["loaded_provider_verified"] or not ordinary["stock_mapping_verified"]
            or not ordinary["provider_absent"]):
        raise ValueError("qualification, activation or stock rollback evidence mismatch")
    inputs = {path: sha for sha, path in
              (line.split(maxsplit=1) for line in (args.trial / "inputs.sha256").read_text().splitlines())}
    parent_digest = digest(args.parent.read_bytes())
    if [sha for path, sha in inputs.items() if Path(path).name == args.parent.name] != [parent_digest]:
        raise ValueError("baseline archive differs from the exercised archive")
    with ZipFile(args.parent) as parent:
        files = {name: parent.read(name) for name in LINUX_COMPANION_FILES}
    if ([sha for path, sha in inputs.items() if path.endswith("/bundle/launch_profile.py")] !=
            [digest(files["launch_profile.py"])]
            or digest(files["lib/librclcpp.so"]) != profile["runtime"]["provider"]):
        raise ValueError("runtime differs from its execution witness")
    files["profile.json"] = tested
    files["README.md"] = Path(__file__).with_name("CYCLONE-COMPANION.md").read_bytes()
    for case in cases:
        files["evidence/" + case.name] = case.read_bytes()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(args.out, "x", compression=ZIP_DEFLATED) as package:
        for name, data in sorted(files.items()):
            package.writestr(name, data)
    with ZipFile(args.out) as packaged:
        assert packaged.testzip() is None
        assert files == {name: packaged.read(name) for name in packaged.namelist()}
    args.receipt.write_text(json.dumps({"archive": args.out.name, "sha256": digest(args.out.read_bytes()),
        "source_archive_sha256": parent_digest, "members": {k:digest(v) for k,v in sorted(files.items())},
        "activation_evidence": "experimental-launch.json", "rollback_evidence": "ordinary.json"}, indent=2) + "\n")


if __name__ == "__main__":
    main()
