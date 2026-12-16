"""Block-device orchestration on top of the Transport primitives.

Recovery-first: the safe-write helper here ALWAYS reads the partition back and
hash-compares it before returning, and never leaves the block device writable.
`write_partition()` itself does no gating (see duml.py) — this module is where
the `setrw`/`setro` bracket, the size check, and the read-back verification live.
"""

from __future__ import annotations

import hashlib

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
