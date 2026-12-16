"""`restore` — write a known-good vendor image back to the unit.

The bulletproof rollback. It refuses on an unrecognized unit, refuses an image
whose size does not match the partition, refuses an image that is not a valid
vendor filesystem (structural gate), and — through `ops.write_image_verified` —
reads the partition back and hash-compares before it reports success. It never
reboots; restoring stock takes effect on the next boot, which is the caller's to do.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from . import build, duml, ops


@dataclass
class RestoreResult:
    node: str
    size: int
    sha256: str
    reboot_to_apply: bool = True


def run_restore(transport: duml.Transport, image_path: str) -> RestoreResult:
    ident = ops.require_recognized(transport)
    node = ident.vendor_node

    if not os.path.isfile(image_path):
        raise duml.TransportError(f"image not found: {image_path}")
    with open(image_path, "rb") as f:
        data = f.read()

    size = ops.partition_size(transport, node)
    if len(data) != size:
        raise duml.TransportError(
            f"image size {len(data)} != {node} size {size}; refusing to write a mismatched image"
        )

    # The image must be a real vendor filesystem, not an arbitrary blob of the
    # right length. structural_gate dumps init.e3t.usb.rc and checks its anchors.
    try:
        build.structural_gate(image_path)
    except build.BuildError as e:
        raise duml.TransportError(f"image does not look like a vendor partition: {e}") from e

    # If a sidecar `<image>.meta.json` is present, refuse an image captured from a
    # different unit/slot. Absent meta is fine (older backups predate the sidecar).
    ops.check_meta_matches(image_path, ident)

    sha = ops.write_image_verified(transport, node, data)
    return RestoreResult(node=node, size=size, sha256=sha)
