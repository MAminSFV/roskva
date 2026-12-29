# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compatibility path for adapters.observer.__main__."""
import sys

from adapters.observer import __main__ as _implementation

if __name__ == "__main__":
    sys.exit(_implementation.main())

sys.modules[__name__] = _implementation
