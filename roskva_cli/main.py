# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Check ROS compatibility, observe a domain or instrument a workload."""
import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys

from .dashboard import dashboard
from .diagnostics import doctor
from .environment import AGENT, LAUNCH, ROOT, preview_env, producer_env
from .export import test_export
from .guide import serve_docs
from .launch import run_launch, supervise
from .profiles import live_snapshot, validate


def main(args):
    if args and args[0] == "observe":
        if "--help" in args or "-h" in args:
            print("roskva observe [--local] [--config FILE] [observer options]\n"
                  "  --config   use a live YAML profile instead of --topic, logs off unless enabled\n"
                  "  --local    send to the local dashboard stack and ignore exporter settings", flush=True)
            return subprocess.call([sys.executable, "-m", "observer", "--help"], cwd=ROOT)
        parser = argparse.ArgumentParser(prog="roskva observe", allow_abbrev=False, add_help=False)
        parser.add_argument("--config", action="append", type=Path)
        parser.add_argument("--local", action="store_true")
        opts, options = parser.parse_known_args(args[1:])
        if "--profile-stdin" in options:
            parser.error("use --config FILE to load a profile")
        if opts.config:
            if len(opts.config) != 1 or any(arg.partition("=")[0] == "--topic" for arg in options):
                parser.error("use one --config FILE without --topic")
            snapshot = live_snapshot(opts.config[0], no_logs="--no-logs" in options)
            return supervise(options, local=opts.local, profile=snapshot)
        return supervise(options, local=opts.local)
    if args and args[0] == "run":
        if "--" in args:
            index = args.index("--")
            if args[index + 1:index + 3] == ["ros2", "launch"]:
                return run_launch(args[1:index], args[index + 3:])
        os.execve(sys.executable, [sys.executable, str(LAUNCH), *args], producer_env(os.environ))
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "First run: roskva doctor, then roskva preview. "
        "Run roskva docs for the local web guide or roskva guide for terminal help."))
    parser.add_argument("--version", action="store_true", help="print the agent version")
    sub = parser.add_subparsers(dest="command")
    docs = sub.add_parser("docs", help="serve the offline web guide on loopback")
    docs.add_argument("--port", type=int, default=8765, help="local port (default 8765, 0 for a free port)")
    sub.add_parser("guide", help="read the bundled getting started guide")
    check = sub.add_parser("doctor", help="check the agent and ROS environment")
    check.add_argument("--nav2", action="store_true", help="also require the pilot dependencies")
    check.add_argument("--strict", action="store_true", help="require a matching rclpy callback profile")
    check.add_argument("--launch", action="store_true", help="require ROS launch prefix support")
    check.add_argument("--companion", type=Path, help="check an unpacked Linux rclcpp companion")
    config = sub.add_parser("config", help="check an observation profile offline")
    validate_cmd = config.add_subparsers(required=True).add_parser("validate", help="validate profile YAML")
    validate_cmd.add_argument("file", type=Path, metavar="FILE")
    preview = sub.add_parser("preview", allow_abbrev=False,
                             help="show local discovery and selection with no OTLP export")
    group = preview.add_mutually_exclusive_group()
    group.add_argument("--config", action="append", type=Path, metavar="FILE",
                       help="preview one YAML observation profile against the discovered graph")
    group.add_argument("--list", action="store_true", help="list visible node names and topic publishers")
    preview.add_argument("--seconds", type=int, default=3, metavar="N",
                         help="allow 1–60 seconds for ROS discovery (default 3)")
    stack = sub.add_parser("dashboard", help="manage and verify the local Grafana stack")
    stack.add_argument("action", choices=["up", "check", "stop", "down"],
                       help="start and verify, check delivery, stop, or remove the stack and its data")
    probe = sub.add_parser("test-export", help="send synthetic signals to your configured OTLP/HTTP collector")
    probe.add_argument("--metrics-only", action="store_true", help="send only synthetic graph metrics")
    sub.add_parser("observe", help="export graph metrics and /rosout logs (use --no-logs to omit logs)")
    sub.add_parser("run", help="trace one Python node or start observation with -- ros2 launch ...")
    nav = sub.add_parser("nav2", help="run a local Nav2 planner pilot against the Grafana stack")
    nav.add_argument("--domain", type=int, default=91, help="unused test ROS domain (default 91)")
    nav.add_argument("--grafana", default="http://127.0.0.1:3000")
    opts = parser.parse_args(args)
    if opts.version:
        return subprocess.call([AGENT, "--version"])
    if not opts.command:
        parser.print_help()
        return 0
    if opts.command == "docs":
        if not 0 <= opts.port <= 65535:
            parser.error("choose a local port from 0 to 65535")
        return serve_docs(opts.port)
    if opts.command == "guide":
        print((ROOT / "GETTING_STARTED.md").read_text(encoding="utf-8"), end="")
        return 0
    if opts.command == "dashboard":
        return dashboard(opts.action)
    if opts.command == "test-export":
        return test_export(opts.metrics_only)
    if opts.command == "config":
        return validate(opts.file)
    if opts.command == "preview":
        if not 1 <= opts.seconds <= 60:
            parser.error("choose a discovery window of 1 to 60 seconds")
        if opts.config and len(opts.config) != 1:
            parser.error("choose only one --config FILE")
        command = [sys.executable, "-m", "observer.preview", str(opts.seconds)]
        if opts.config:
            command.append(str(opts.config[0].absolute()))
        elif opts.list:
            command.append("--list")
        return subprocess.call(command, cwd=ROOT, env=preview_env(os.environ))
    if opts.command == "doctor":
        return doctor(opts.nav2, opts.strict, opts.launch, opts.companion)
    if not 0 <= opts.domain <= 230:
        parser.error("choose a test domain in 0..230")
    if doctor(True):
        return 1
    return supervise(["--topic", "/plan=nav_msgs/msg/Path", "--interval", "0.5"], opts)


def entrypoint():
    def interrupted(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    try:
        return main(sys.argv[1:])
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"roskva: {error}", file=sys.stderr)
        return 1
