# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise the installed observer and its native profile ABI without a ROS domain."""
import argparse
from contextlib import closing
from pathlib import Path
import sys
from types import SimpleNamespace


def check(root):
    sys.path.insert(0, str(root))
    from adapters.observer.profile import ProfileSession, library_path

    if library_path().resolve(strict=True).parent != root:
        raise RuntimeError("unexpected profile library outside the installation")
    profile = b"""version: 1
nodes: {include: [/driver]}
topics: {include: [/scan]}
logs: {enabled: true, min_severity: WARN, loggers: {include: [nav]}}
"""
    with closing(ProfileSession(profile)) as session:
        scan = ["std_msgs/msg/String"]
        snapshot = {"nodes": ["/driver", "/other"], "topics": {"/scan": scan, "/other": scan}}
        result = session.update(snapshot)
        rows = result["presence"]["nodes"]
        if (result["topics"] != {"/scan": scan} or session.min_severity != 30
                or [(n["name"], n["state"]) for n in rows] != [("/driver", "visible")]
                or session.update(None)["presence"]["nodes"][0]["state"] != "unknown"
                or not session.allows(SimpleNamespace(name="nav", level=30))
                or session.allows(SimpleNamespace(name="other", level=30))
                or session.allows(SimpleNamespace(name="nav", level=20))):
            raise RuntimeError("unexpected native profile decision")
    print("PASS: installed profile ABI, node presence, topic selection and log filtering")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="installed directory containing roskva-agent")
    check(parser.parse_args().root.resolve(strict=True))
