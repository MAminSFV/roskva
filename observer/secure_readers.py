# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Compatibility path for adapters.observer.secure_readers."""
import sys

from adapters.observer import secure_readers as _implementation

sys.modules[__name__] = _implementation
