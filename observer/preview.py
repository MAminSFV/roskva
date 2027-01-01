# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compatibility path for adapters.observer.preview."""
import sys

from adapters.observer import preview as _implementation

if __name__ == "__main__":
    from pathlib import Path
    from roskva_cli.profiles import ProfileError, list_inventory, prepare_report

    try:
        report = None
        if len(sys.argv) > 2:
            report = list_inventory if sys.argv[2] == "--list" else prepare_report(Path(sys.argv[2]))
        sys.exit(_implementation.main(int(sys.argv[1]), report))
    except KeyboardInterrupt:
        sys.exit(130)
    except ProfileError as exc:
        print(f"roskva: {exc}", file=sys.stderr)
        sys.exit(1)
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"ROS discovery failed ({type(exc).__name__}). Run roskva doctor and check ROS permissions.",
              file=sys.stderr)
        sys.exit(1)

sys.modules[__name__] = _implementation
