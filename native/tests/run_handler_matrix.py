# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise stock and packaged handler timing separately on both installed ROS executors."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("agent", "stock-runtime", "bundle", "out"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--first-domain", type=int, default=81, help="first of four reserved ROS domains")
    parser.add_argument("--check-schedule", action="store_true")
    args = parser.parse_args()
    if not 0 <= args.first_domain <= 226:
        parser.error("reserve four consecutive ROS domains for this matrix")
    args.out.mkdir(parents=True, exist_ok=False)
    bundle = args.bundle.resolve(strict=True)
    # Keep the ordinary loader filename even when the runtime is a versioned symlink.
    stock = args.stock_runtime.absolute()
    driver = Path(__file__).with_name("qualify_handlers.py")
    common = [sys.executable, str(driver), "--agent", str(args.agent.resolve(strict=True)),
              "--stock-runtime", str(stock), "--provider", str(bundle / "lib" / stock.name)]
    cases = {}
    for index, (mode, executor) in enumerate((m, e) for m in ("stock", "traced")
                                            for e in ("single-threaded", "multi-threaded")):
        name = f"{mode}-{executor}"
        output = args.out / (name + ".json")
        cmd = [*common, "--executor", executor, "--output", str(output)]
        cmd += ["--ordinary"] if mode == "stock" else ["--bundle", str(bundle)]
        if args.check_schedule:
            cmd.append("--check-schedule")
        env = dict(os.environ, ROS_DOMAIN_ID=str(args.first_domain + index))
        with (args.out / (name + ".log")).open("w") as log:
            trial = subprocess.run(cmd, env=env, stdout=log, stderr=subprocess.STDOUT)
        cases[name] = {"returncode": trial.returncode, "report": output.name,
                       "domain": args.first_domain + index}
        print(name, "pass" if trial.returncode == 0 else "fail", flush=True)
    (args.out / "matrix.json").write_text(json.dumps(cases, indent=2) + "\n")
    return int(any(case["returncode"] != 0 for case in cases.values()))


if __name__ == "__main__":
    raise SystemExit(main())
