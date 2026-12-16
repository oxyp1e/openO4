"""`install` — the one command that modifies the running unit.

Order is the safety design:

  1. gate            refuse unless the unit is the tested surface
  2. check backup    a valid stock vendor image, right size, right structure
  3. build           produce the persistence image offline (build.py re-gates + verifies)
  4. dry-run         default: print the plan and change NOTHING
  5. --yes + --ack   require the typed risk acknowledgement to proceed
  6. write+verify    setrw -> write -> setro -> readback hash-compare (ops.write_image_verified)
  7. reboot          only reached if the readback matched

Post-reboot confirmation is `openo4 status` (persistence shows INSTALLED and adbd
comes up on its own). install does not try to ride the reboot itself: the channel
drops, so chasing it adds failure modes without adding safety.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field

from . import build, duml, ops

RISK_ACK = "I ACCEPT THE BRICK RISK"


@dataclass
class InstallPlan:
    node: str
    size: int
    backup_path: str
    backup_sha256: str
    image_sha256: str
    changed_files: list[str] = field(default_factory=list)


@dataclass
class InstallResult:
    plan: InstallPlan
    dry_run: bool
    written_sha256: str | None = None
    rebooted: bool = False


def _validate_backup(transport: duml.Transport, backup_path: str, node: str) -> tuple[int, str]:
    if not os.path.isfile(backup_path):
        raise duml.TransportError(
            f"backup not found: {backup_path} — run `openo4 backup -o <file>` first"
        )
    psize = ops.partition_size(transport, node)
    bsize = os.path.getsize(backup_path)
    if bsize != psize:
        raise duml.TransportError(
            f"backup size {bsize} != {node} size {psize}; this backup is not for this partition"
        )
    try:
        build.structural_gate(backup_path)
    except build.BuildError as e:
        raise duml.TransportError(f"backup is not a valid stock vendor image: {e}") from e
    with open(backup_path, "rb") as f:
        return psize, ops.sha256(f.read())


def run_install(transport: duml.Transport, backup_path: str,
                dry_run: bool = True, ack: str | None = None) -> InstallResult:
    ident = ops.require_recognized(transport)
    node = ident.vendor_node

    size, backup_sha = _validate_backup(transport, backup_path, node)

    with tempfile.TemporaryDirectory() as td:
        modified = os.path.join(td, "vendor-persist.img")
        built = build.build_persistence_image(backup_path, modified)   # re-gates + tree-diff + e2fsck
        with open(modified, "rb") as f:
            data = f.read()

        plan = InstallPlan(
            node=node, size=size, backup_path=backup_path,
            backup_sha256=backup_sha, image_sha256=built.sha256,
            changed_files=built.changed_files,
        )

        if dry_run:
            return InstallResult(plan=plan, dry_run=True)

        if ack != RISK_ACK:
            raise duml.TransportError(
                f'refusing to write without acknowledgement — pass --ack "{RISK_ACK}"'
            )
        if len(data) != size:
            raise duml.TransportError(f"built image size {len(data)} != partition size {size}")

        written = ops.write_image_verified(transport, node, data)

        # Verified on the partition; activate it. The reboot drops the channel, so a
        # transport error here is the reboot taking effect, not a failure.
        try:
            transport.run("setprop sys.powerctl reboot; reboot", timeout=8.0)
        except duml.TransportError:
            pass
        return InstallResult(plan=plan, dry_run=False, written_sha256=written, rebooted=True)
