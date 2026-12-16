#!/usr/bin/env python3
"""Read-only transport smoke test.

Proves, in one shot and with **zero writes**:

  * USB discovery + DUML handshake                 (`DumlUsb.open`)
  * listener attach-or-spawn, then a `run()` round trip as uid 0
  * a bounded raw partition read (`read_partition`)

It never calls `write_partition()`. No `setprop`, no `dd of=`, no reboot, no
blockdev mode change. Run it on the Linux host the unit is attached to, and only
when the project's own guard (`tools/check-verity-ro`) is clear.

    python3 tools/smoke_transport.py
    python3 tools/smoke_transport.py --expect-image /path/to/vendor.img

With `--expect-image` the same byte range is read from a local image and the two
digests are compared, which is the check that proves the channel returns the
partition's real contents rather than something plausible.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openo4 import duml  # noqa: E402


def _mask(serial: str) -> str:
    """iSerial is sensitive; show enough to identify, not enough to leak."""
    if not serial:
        return "(none)"
    return f"{serial[:4]}…{serial[-2:]}" if len(serial) > 8 else "…"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="read-only openO4 transport smoke test")
    ap.add_argument("--node", default="/dev/block/mmcblk0p18", help="block device to read")
    ap.add_argument("--bytes", type=int, default=4096, help="how many bytes to read")
    ap.add_argument("--expect-image", default=None, help="local image to compare the same range against")
    args = ap.parse_args(argv)

    transport = duml.open_transport()
    try:
        print(f"unit     : product={transport.usb_product()!r} serial={_mask(transport.usb_serial())}")

        ident = transport.run("id").strip()
        print(f"shell    : {ident}")
        if "uid=0" not in ident:
            print("FAIL: shell is not uid 0", file=sys.stderr)
            return 1

        port = getattr(transport, "control_port", None)
        print(f"control  : port {port}")

        head = transport.read_partition(args.node, args.bytes)
        digest = hashlib.sha256(head).hexdigest()
        print(f"read     : {args.node} first {len(head)} bytes sha256={digest}")

        if args.expect_image:
            with open(args.expect_image, "rb") as f:
                want = f.read(args.bytes)
            want_digest = hashlib.sha256(want).hexdigest()
            verdict = "MATCH" if want_digest == digest else "MISMATCH"
            print(f"expected : {args.expect_image} sha256={want_digest} -> {verdict}")
            if want_digest != digest:
                print("FAIL: partition contents do not match the reference image", file=sys.stderr)
                return 1

        print("OK — DUML shell and raw partition read verified; nothing was written.")
        return 0
    finally:
        transport.close()


if __name__ == "__main__":
    sys.exit(main())
