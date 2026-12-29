# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Prepare and verify public, AI-assisted RC reviews. Only the maintainer can approve."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from qualification import MACHINES, encode, product, require
from versions import version

MAINTAINER = "MAminSFV"
ACTOR_ID = "39574137"
SCOPE = "Evaluation only. No physical hardware timing qualification or production guarantees."
SECTIONS = ("architecture", "security", "tests", "performance", "packaging", "documentation", "residual_risks")


def identity(revision):
    release = version()
    require("-rc." in release, "RC review requires a numbered Cargo release candidate")
    require(re.fullmatch("[0-9a-f]{40}", revision), "expected a full commit ID")
    return {"schema": 1, "version": release, "revision": revision, "scope": SCOPE}


def targets(products, revision):
    result = {}
    for arch in MACHINES:
        item, _, _ = product(products, arch, revision)
        result[arch] = {k: item[k] for k in ("agent_sha256", "packages")}
    return result


def draft(products, revision):
    return {**identity(revision), "targets": targets(products, revision),
            "ai_assisted_review": dict.fromkeys(SECTIONS, ""), "blockers": [], "recommendation": "NO-GO"}


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate review field")
    return result


def validate(data, revision, products=None):
    report = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    expected = identity(revision)
    require(set(report) == {*expected, "targets", "ai_assisted_review", "recommendation", "blockers"}
            and type(report["schema"]) is int and all(report[k] == v for k, v in expected.items()),
            "review must match the RC scope, revision and version")
    notes = report["ai_assisted_review"]
    require(isinstance(notes, dict) and set(notes) == set(SECTIONS)
            and all(isinstance(s, str) and s.strip() for s in notes.values()), "incomplete AI-assisted review")
    require(report["recommendation"] == "GO" and report["blockers"] == [], "release review is blocked")
    require(isinstance(report["targets"], dict) and set(report["targets"]) == set(MACHINES),
            "both architectures must be reviewed")
    for target in report["targets"].values():
        require(isinstance(target, dict) and set(target) == {"agent_sha256", "packages"}
                and isinstance(target["packages"], dict) and len(target["packages"]) == 3
                and all(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)
                        for value in (target["agent_sha256"], *target["packages"].values())),
                "expected agent, runtime, work kit and Debian SHA-256 digests")
    if products is not None:
        require(report["targets"] == targets(products, revision), "RC packages differ from reviewed artifacts")


def approval(revision, products=None):
    env = os.environ
    require(env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and env.get("GITHUB_REPOSITORY") == f"{MAINTAINER}/roskva"
            and env.get("GITHUB_ACTOR_ID") == ACTOR_ID
            and env.get("GITHUB_ACTOR") == env.get("GITHUB_TRIGGERING_ACTOR") == MAINTAINER,
            "only the project maintainer can dispatch or rerun RC publication")
    require(not env.get("TIMING_RECEIPT") and not env.get("TIMING_SIGNATURE"),
            "leave stable timing inputs empty for an RC")
    data = base64.b64decode(env.get("RC_REVIEW", ""), validate=True)
    digest = hashlib.sha256(data).hexdigest()
    require(data and env.get("RC_APPROVAL") == f"approve {digest}",
            "expected explicit maintainer approval of this review SHA-256")
    validate(data, revision, products)
    return data, {"maintainer": MAINTAINER, "actor_id": ACTOR_ID, "review_sha256": digest,
                  "revision": revision, "version": version(), "run_id": env["GITHUB_RUN_ID"]}


def verify(products, revision, output):
    data, record = approval(revision, products)
    (output / "rc-review.json").write_bytes(data)
    (output / "rc-approval.json").write_bytes(encode(record))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "check", "verify"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--products", type=Path, required=True)
        cmd.add_argument("--report" if name == "check" else "--output", type=Path, required=True)
    commands.add_parser("preflight", help="validate manual dispatch before native builds")
    args = parser.parse_args()
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if args.command == "prepare":
        require(not subprocess.check_output(["git", "status", "--porcelain"]), "use a clean review checkout")
        report = draft(args.products, revision)
        with args.output.open("xb") as stream:
            stream.write(encode(report))
        print("Draft only. Complete every review section and resolve blockers before recommending GO.")
    elif args.command == "check":
        data = args.report.read_bytes()
        validate(data, revision, args.products)
        print(f"Review SHA-256: {hashlib.sha256(data).hexdigest()}")
    elif args.command == "verify":
        verify(args.products, revision, args.output)
    elif "-rc." in version():
        approval(revision)
    else:
        require(not os.getenv("RC_REVIEW") and not os.getenv("RC_APPROVAL"), "stable releases reject RC inputs")
        require(os.getenv("TIMING_RECEIPT") and os.getenv("TIMING_SIGNATURE"), "stable releases require V5 evidence")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, TypeError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Release review failed: {error}") from error
