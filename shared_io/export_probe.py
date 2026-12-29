# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compatibility path for adapters.shared.export_probe."""
import sys

from adapters.shared import export_probe as _implementation

sys.modules[__name__] = _implementation
