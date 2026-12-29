# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Exercise dyld selection and rollback using two owned, disposable ad-hoc-signed apps."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import select
import subprocess
import sys
import tempfile

LIB = "libroskva_dyld_control.dylib"
IDENT = "org.roskva.verification.dyld"
HERE = Path(__file__).resolve().parent


def sha(path):
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def invoke(cmd):
    child = subprocess.run(cmd, text=True, capture_output=True, timeout=20)
    return {"argv": list(map(str, cmd)), "exit": child.returncode, "stdout": child.stdout, "stderr": child.stderr}


def checked(cmd, results):
    trial = invoke(cmd)
    results.append(trial)
    if trial["exit"]:
        raise RuntimeError(trial)
    return trial


def signature(path, ident):
    tool = "/usr/bin/codesign"
    data = {}
    for k, args in {
        "integrity": ["--verify", "--strict", "--all-architectures"],
        "identity": ["--display", "--verbose=4"],
        "entitlements": ["--display", "--entitlements", "-", "--xml"],
        "requirement": ["--display", "-r-"],
        "positive_identifier": ["--verify", "--strict", "-R", f'=identifier "{ident}"'],
        "negative_identifier": ["--verify", "--strict", "-R", f'=identifier "{ident}.different"'],
        "negative_certificate": ["--verify", "--strict", "-R", f'=identifier "{ident}" and anchor apple generic'],
    }.items():
        data[k] = invoke([tool, *args, path])
    return data


def observe(app, private_dir, directory):
    env = {key: value for key, value in os.environ.items() if not key.startswith("DYLD_")}
    if private_dir:
        env["DYLD_LIBRARY_PATH"] = str(private_dir)
    result = {"executable": str(app), "requested_library_path": env.get("DYLD_LIBRARY_PATH")}
    with subprocess.Popen([str(app)], cwd=directory, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as child:
        try:
            if not select.select([child.stdout], [], [], 8)[0]:
                raise TimeoutError("the owned dyld fixture produced no loader observation")
            line = child.stdout.readline().rstrip("\n")
            result["stdout"] = line
            if line:
                pid, marker, mapped, retained = line.split("\t")
                if int(pid) != child.pid:
                    raise ValueError("observed PID differs from the started executable")
                result.update(pid=child.pid, marker=marker, dyld_image=mapped, env_visible=retained == "1")
                # Bind the observed dyld image to an independently inspected live mapping.
                # Keep only the test's private files from this child's lsof output.
                lsof = invoke(["/usr/sbin/lsof", "-nP", "-a", "-p", str(child.pid), "-d", "txt", "-Fn"])
                result["lsof"] = {"argv": lsof["argv"], "exit": lsof["exit"], "stderr": lsof["stderr"],
                                  "private_files": sorted({line[1:] for line in lsof["stdout"].splitlines()
                                                           if line.startswith("n" + str(directory) + "/")})}
                child.stdin.write("\n")
                child.stdin.flush()
            more, err = child.communicate(timeout=5)
            result.update(exit=child.returncode, stderr=err, trailing_stdout=more)
        except Exception as exc:
            child.kill()
            more, err = child.communicate()
            result.update(exit=child.returncode, stderr=err, trailing_stdout=more, observer_error=repr(exc))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if platform.system() != "Darwin":
        parser.error("run on a native macOS host")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    errors, build, trials, checks = [], [], {}, {}
    with tempfile.TemporaryDirectory(prefix="roskva-dyld-") as temp:
        work = Path(temp).resolve()
        stock, private = (work / "stock", work / "private")
        stock.mkdir()
        private.mkdir()
        apps = {kind: work / kind for kind in ("ordinary", "hardened")}
        libs = {kind: path / LIB for kind, path in (("stock", stock), ("private", private))}
        all_files = {**apps, **libs}
        try:
            save(out / "manifest.json", {"host": platform.platform(), "architecture": platform.machine(),
                 "command": [sys.executable, *sys.argv], "temporary_directory": str(work),
                 "tools": [invoke(["/usr/bin/clang", "--version"]), invoke(["/usr/bin/sw_vers"])],
                 "source_sha256": {p.name: sha(p) for p in (Path(__file__), HERE / "wheel.c", HERE / "marker.c")},
                 "launch_order": ["stock", "scoped-private", "rollback"], "ident_prefix": IDENT,
                 "preconditions": "Owned disposable Mach-O files. Ad-hoc signatures. No entitlements supplied."})
            for name, lib in libs.items():
                checked(["/usr/bin/clang", "-Wall", "-Wextra", "-Werror", "-dynamiclib", f'-DMARKER="{name}"',
                         HERE / "marker.c", "-Wl,-install_name,@rpath/" + LIB, "-o", lib], build)
            for name, app in apps.items():
                checked(["/usr/bin/clang", "-Wall", "-Wextra", "-Werror", HERE / "wheel.c", libs["stock"],
                         "-Wl,-rpath,@executable_path/stock", "-o", app], build)
            for name, path in all_files.items():
                flags = ["--options", "runtime"] if name == "hardened" else []
                checked(["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", "--identifier",
                         IDENT + "." + name, *flags, path], build)
                checked(["/usr/bin/otool", "-L", path], build)
            before = {name: sha(path) for name, path in all_files.items()}
            save(out / "sha256-before.json", before)
            signatures = {name: signature(path, IDENT + "." + name) for name, path in all_files.items()}
            save(out / "signatures.json", signatures)
            for name, sig in signatures.items():
                checks[name + "_signature"] = (
                    all(s["exit"] == 0 for key, s in sig.items() if not key.startswith("negative_"))
                    and all(sig[k]["exit"] != 0 and "failed to satisfy" in sig[k]["stderr"].lower()
                            for k in ("negative_identifier", "negative_certificate"))
                    and "Signature=adhoc" in sig["identity"]["stderr"]
                    and not sig["entitlements"]["stdout"].strip())
                if name in apps:
                    checks[name + "_runtime_flag"] = ("runtime" in sig["identity"]["stderr"].split("flags=", 1)[-1]
                                                        .split("\n", 1)[0]) == (name == "hardened")
            for name, app in apps.items():
                for condition in ("stock", "scoped-private", "rollback"):
                    trial = observe(app, private if condition == "scoped-private" else None, work)
                    trials[name + "-" + condition] = trial
                    if trial.get("marker") in libs:
                        expected = str(libs[trial["marker"]])
                        checks[name + "-" + condition + "_mapping"] = (
                            trial["exit"] == 0 and trial["dyld_image"] == expected
                            and trial["lsof"]["exit"] == 0 and expected in trial["lsof"]["private_files"]
                            and str(app) in trial["lsof"]["private_files"]
                            and sum(path.endswith("/" + LIB) for path in trial["lsof"]["private_files"]) == 1)
                    else:
                        checks[name + "-" + condition + "_reported_loader_failure"] = (
                            trial.get("exit", 0) != 0 and "observer_error" not in trial and bool(trial.get("stderr")))
            ordinary = [trials["ordinary-" + condition].get("marker") for condition in ("stock", "scoped-private", "rollback")]
            checks["ordinary_activation_rollback"] = ordinary == ["stock", "private", "stock"]
            hard = [trials["hardened-" + condition] for condition in ("stock", "scoped-private", "rollback")]
            # Hardened runtime policy is the subject of the experiment. Record
            # the native result even when the loader rejects every fixture library.
            checks["hardened_rollback"] = (hard[0]["exit"], hard[0].get("marker")) == (hard[2]["exit"], hard[2].get("marker"))
            after = {name: sha(path) for name, path in all_files.items()}
            save(out / "sha256-after.json", after)
            checks["unchanged"] = before == after
        except Exception as exc:
            errors.append(repr(exc))
        finally:
            save(out / "build.json", build)
            save(out / "launches.json", trials)
    save(out / "result.json", {"checks": checks, "errors": errors, "pass": all(checks.values()) and not errors})
    print(json.dumps({"checks": checks, "errors": errors}))
    return int(bool(errors) or not all(checks.values()))


if __name__ == "__main__":
    raise SystemExit(main())
