"""Prints each cane's activation code, for the packaging label.

  DEVICE_SECRET=<same secret as on Render> VISIONAV_DEVICES=<same value as on Render> python3 tools/print_codes.py

Keep DEVICE_SECRET private: anyone who has it can compute every cane's code.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from visionav_server import config as C  # noqa: E402
from visionav_server.accounts import derive_device_id  # noqa: E402

secret = (os.environ.get("DEVICE_SECRET") or "").strip()
if len(secret) < 16:
    sys.exit("Set DEVICE_SECRET (at least 16 random characters), the same value as on Render.")
devices, _ = C.parse_devices(os.environ.get("VISIONAV_DEVICES", ""))
for stick in sorted({d.stick for d in devices.values()}):
    print(f"{stick}\t{derive_device_id(secret, stick)}")
