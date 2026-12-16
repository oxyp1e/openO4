"""Block-device orchestration on top of the Transport primitives.

Recovery-first: the safe-write helper here ALWAYS reads the partition back and
hash-compares it before returning, and never leaves the block device writable.
`write_partition()` itself does no gating (see duml.py) — this module is where
the `setrw`/`setro` bracket, the size check, and the read-back verification live.
"""

from __future__ import annotations

import hashlib
import json
import os

from . import device, duml


class Refused(Exception):
    """A write-eligible command refused because the unit is outside COMPAT.md."""

    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def require_recognized(transport: duml.Transport) -> device.Identity:
    """Read identity and fail-closed if the unit is not the tested surface."""
    ident = device.read_identity(transport)
    reasons = device.gate(ident)
    if reasons:
        raise Refused(reasons)
    if not ident.vendor_node:
        raise Refused([f"could not resolve the vendor node for slot {ident.slot!r}"])
    return ident


def check_meta_matches(image_path: str, ident: device.Identity) -> None:
    """Refuse an image whose sidecar meta says it came from a DIFFERENT unit or slot.

    `backup` writes `<image>.meta.json` recording the capture's provenance. If that
    sidecar is present we cross-check it against the unit we are about to write, so a
    backup taken from one unit/slot cannot be pushed to another by mistake.

    The meta is optional: a missing sidecar is NOT an error (return silently). When it
    is present we check only the keys that are present, and compare on the identity
    axes that actually distinguish units — the active `slot`, and the MASKED USB
    product (iProduct embeds the production serial, so the masked form is the stable,
    non-leaky per-unit id). We deliberately do NOT gate on `product` (every unit of
    this model shares `e3t_za530`) nor on any raw/un-masked serial.

    Raises `Refused` on a genuine unit/slot mismatch, and `duml.TransportError` on a
    sidecar that exists but cannot be read as JSON (so a corrupt meta is a clear error,
    not a bare crash).
    """
    meta_path = image_path + ".meta.json"
    if not os.path.exists(meta_path):
        return  # meta is optional; absence is not an error.
    try:
        with open(meta_path) as f:
            meta = json.load(f)
    except (OSError, ValueError) as e:
        raise duml.TransportError(
            f"backup sidecar meta is unreadable: {meta_path}: {e}"
        ) from e
    if not isinstance(meta, dict):
        raise duml.TransportError(
            f"backup sidecar meta is not a JSON object: {meta_path}"
        )

    reasons: list[str] = []
    if "slot" in meta and meta["slot"] != ident.slot:
        reasons.append(
            f"backup was captured from slot {meta['slot']!r}, but this unit's active "
            f"slot is {ident.slot!r} — refusing to write a backup from another slot"
        )
    meta_product = meta.get("usb_product_masked")
    if meta_product is not None:
        unit_product = device.mask_product(ident.usb_product)
        if meta_product != unit_product:
            reasons.append(
                f"backup was captured from USB product {meta_product!r}, but this unit "
                f"is {unit_product!r} — refusing to write a backup from another unit"
            )
    if reasons:
        raise Refused(reasons)


def partition_size(transport: duml.Transport, node: str) -> int:
    out = transport.run(f"blockdev --getsize64 {node}", timeout=15.0).strip()
    try:
        size = int(out.split()[0])
    except (ValueError, IndexError) as e:
        raise duml.TransportError(f"could not read size of {node}: {out!r}") from e
    if size <= 0:
        raise duml.TransportError(f"implausible size for {node}: {size}")
    return size


def _set_block_ro(transport: duml.Transport, node: str, ro: bool) -> None:
    flag = "--setro" if ro else "--setrw"
    transport.run(f"blockdev {flag} {node}", timeout=15.0)
    got = transport.run(f"blockdev --getro {node}", timeout=15.0).strip()
    want = "1" if ro else "0"
    if got != want:
        raise duml.TransportError(f"blockdev {flag} {node} did not take (getro={got!r})")


def readback_sha(transport: duml.Transport, node: str, size: int) -> str:
    return sha256(transport.read_partition(node, size))


def write_image_verified(transport: duml.Transport, node: str, data: bytes) -> str:
    """The only sanctioned partition write: setrw -> write -> setro -> readback hash check.

    Caller must have confirmed `len(data) == partition_size(node)` first. On a verify
    mismatch this raises and leaves the device read-only; the partition must then be
    treated as suspect — restore a known-good image and do NOT reboot.
    Returns the verified sha256 on success.
    """
    want = sha256(data)
    _set_block_ro(transport, node, False)          # setrw
    ro_restored = False
    try:
        transport.write_partition(node, data)
    finally:
        # Best-effort restore RO even if the write raised. If the write raised, that
        # exception propagates out of this `finally` and the check below is skipped;
        # if the write succeeded but RO could not be restored, surface it rather than
        # silently returning "verified" with the device left writable.
        try:
            _set_block_ro(transport, node, True)
            ro_restored = True
        except duml.TransportError:
            ro_restored = False
    if not ro_restored:
        raise duml.TransportError(
            f"wrote {node} but could not restore its read-only flag — the device is left WRITABLE. "
            f"Run `blockdev --setro {node}`, re-verify, and do not reboot until it is read-only."
        )
    got = readback_sha(transport, node, len(data))
    if got != want:
        raise duml.TransportError(
            f"POST-WRITE VERIFY FAILED on {node}: wrote {want}, read back {got}. "
            "The partition is in an unknown state. Restore a known-good image "
            "(openo4 restore <stock.img>) and do NOT reboot until it verifies."
        )
    return want
