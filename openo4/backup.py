"""`backup` — dump and verify the unit's stock vendor partition.

This is the rollback that every write depends on, so it is deliberately strict:
it refuses on an unrecognized unit, refuses to overwrite an existing file, reads
the whole partition, and writes a sidecar `.meta.json` recording the image's
provenance (node, slot, size, sha256, masked USB ids) for your reference.

Note: `restore`/`install` validate an image by its size and structure (a valid
vendor filesystem), not by reading this meta — so the sidecar is informational,
not a cross-unit safety check.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass

from . import device, duml, ops


@dataclass
class BackupResult:
    path: str
    meta_path: str
    node: str
    slot: str
    size: int
    sha256: str


def run_backup(transport: duml.Transport, out_path: str) -> BackupResult:
    ident = ops.require_recognized(transport)
    node = ident.vendor_node

    if os.path.exists(out_path):
        raise duml.TransportError(f"refusing to overwrite existing file: {out_path}")
    parent = os.path.dirname(os.path.abspath(out_path))
    if not os.path.isdir(parent):
        raise duml.TransportError(f"destination directory does not exist: {parent}")

    size = ops.partition_size(transport, node)
    data = transport.read_partition(node, size)
    if len(data) != size:
        raise duml.TransportError(f"short backup: read {len(data)} of {size} bytes from {node}")
    sha = ops.sha256(data)

    # Write image then meta; write to a temp name first so a crash can't leave a
    # truncated file that looks like a valid backup.
    tmp = out_path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, out_path)

    meta_path = out_path + ".meta.json"
    meta = {
        "tool": "openo4",
        "kind": "vendor-backup",
        "node": node,
        "slot": ident.slot,
        "size": size,
        "sha256": sha,
        "product": ident.product,
        "firmware": ident.firmware,
        # both USB ids are masked: iProduct embeds the production serial.
        "usb_product_masked": device.mask_product(ident.usb_product),
        "usb_serial_masked": device.mask_serial(ident.usb_serial),
        "captured_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with open(meta_path, "w") as f:
        json.dump(meta, f, indent=2)

    return BackupResult(out_path, meta_path, node, ident.slot, size, sha)
