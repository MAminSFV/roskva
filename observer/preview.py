# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compatibility path for adapters.observer.preview."""
import sys

from adapters.observer import preview as _implementation

if __name__ == "__main__":
    try:
        sys.exit(_implementation.main(int(sys.argv[1])))
    except KeyboardInterrupt:
        sys.exit(130)
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"ROS discovery failed ({type(exc).__name__}). Run roskva doctor and check ROS permissions.",
              file=sys.stderr)
        sys.exit(1)

sys.modules[__name__] = _implementation
