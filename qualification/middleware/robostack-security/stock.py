# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Record stock RoboStack binaries and installed DDS security dependencies by content."""
import hashlib
import json
from pathlib import Path
import platform
import sys

import rclpy
from rclpy.impl.implementation_singleton import rclpy_implementation


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


prefix = Path(sys.prefix)
lib = prefix / 'lib'
files = [Path(sys.executable), Path(rclpy_implementation.__file__), lib / 'librcl.so',
         lib / 'librmw_cyclonedds_cpp.so', lib / 'libddsc.so', lib / 'libcrypto.so.3',
         lib / 'libdds_security_ac.so', lib / 'libdds_security_auth.so', lib / 'libdds_security_crypto.so',
         lib / 'librmw_fastrtps_cpp.so', lib / 'librmw_fastrtps_shared_cpp.so', lib / 'libfastdds.so']
print(json.dumps({'python': sys.version, 'architecture': platform.machine(), 'os': platform.freedesktop_os_release(),
                  'files': {str(path.resolve(strict=True)):digest(path) for path in files}}, indent=2))
