# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compatibility path for adapters.observer.core."""
import sys

from adapters.observer import core as _implementation

sys.modules[__name__] = _implementation
