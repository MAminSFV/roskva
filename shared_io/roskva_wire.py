# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compatibility path for adapters.shared.roskva_wire."""
import sys

from adapters.shared import roskva_wire as _implementation

sys.modules[__name__] = _implementation
