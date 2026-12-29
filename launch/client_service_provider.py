# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Keep the original client_service_provider import bound to the active adapter."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from adapters.rclpy import client_service_provider as _provider
finally:
    sys.path.pop(0)

# Both import paths must see the same preflight checks.
sys.modules[__name__] = _provider
