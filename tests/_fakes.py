"""Shared offline fakes for the orchestration-layer tests.

No device, no USB, no network, no debugfs. `BlockFakeTransport` answers the exact
read-only commands `device.read_identity()`/`gate()` issue so a bench unit reads as
RECOGNIZED by default, and models an in-memory block device so `ops`/`backup`/
`restore`/`install` can be driven end to end without touching real hardware.

Every `run()` is recorded in `.commands` (in order) so tests can assert ordering,
e.g. that `blockdev --setrw` is issued before a write and `--setro` after it.
"""

from __future__ import annotations

from openo4 import duml

# A bench unit that passes device.gate(): product e3t_za530, firmware 01.00.04.00,
# slot 2, /system on dm-0 (ext4,ro), /vendor on mmcblk0p18 (ext4,ro), verity
# enforcing/1.
CMDLINE = (
    "console=ttyMSM0,115200n8 androidboot.slot_suffix=2 "
    "androidboot.veritymode=enforcing androidboot.verity=1 "
    "production_sn=O4-BENCHUNIT"
)
MOUNTS = (
    "/dev/block/dm-0 /system ext4 ro,seclabel,relatime 0 0\n"
    "/dev/block/mmcblk0p18 /vendor ext4 ro,seclabel,relatime 0 0\n"
    "tmpfs /dev tmpfs rw,seclabel,nosuid 0 0\n"
)
VENDOR_NODE = "/dev/block/mmcblk0p18"   # slot 2


class BlockFakeTransport(duml.Transport):
    """A recognized bench unit with an in-memory vendor partition.

    Flip identity by passing `answers={...}` (overrides the default command
    replies) to trigger the fail-closed gate. The block device is a bytearray;
    `blockdev --getsize64/--setrw/--setro/--getro` are modelled so the
    setrw->write->setro->readback bracket in `ops.write_image_verified` runs.
    """

    def __init__(self, block: bytes = b"", answers: dict[str, str] | None = None,
                 product: str = "O4-BENCHUNIT", serial: str = "123456789ABCDEF"):
        self.answers = {
            "cat /proc/cmdline": CMDLINE,
            "cat /proc/mounts": MOUNTS,
            "ro.product.device": "e3t_za530",
            "dji.prop.external_version": "01.00.04.00",
            "sys.usb.config": "rndis,mass_storage,bulk,acm,adb",
            "service.adb.root": "1",
            "service.adb.tcp.port": "5555",
            "getenforce": "Enforcing",
            "/ro": "1",
            "getprop": "",
        }
        self.answers.update(answers or {})
        self.product = product
        self.serial = serial

        # In-memory block device.
        self.block = bytearray(block)
        self.ro = True                      # verity-enforcing units start RO

        # Test instrumentation / hooks.
        self.commands: list[str] = []
        self.events: list[str] = []         # run cmds + "write_partition"/"read_partition", in order
        self.write_calls: list[tuple[str, bytes]] = []
        self.read_calls: list[tuple[str, int]] = []
        self.ro_at_write: bool | None = None    # self.ro observed inside write_partition
        self.fail_write: Exception | None = None  # if set, write_partition raises it
        self.corrupt_write = False          # if set, readback won't match the write
        self.setrw_wedged = False           # if set, `blockdev --setrw` silently does not take
        self.short_read: int | None = None  # if set, read_partition returns this many bytes
        self.raise_on: str | None = None    # run() raises TransportError on this fragment
        self.closed = False

    # --- identity hop ---------------------------------------------------------
    def usb_product(self) -> str:
        return self.product

    def usb_serial(self) -> str:
        return self.serial

    # --- shell ----------------------------------------------------------------
    def run(self, cmd: str, timeout: float = 30.0) -> str:
        self.commands.append(cmd)
        self.events.append(cmd)
        if self.raise_on is not None and self.raise_on in cmd:
            raise duml.TransportError(f"channel dropped on: {cmd}")
        # Dynamic block-device state (checked before static fragment answers).
        if "blockdev --getsize64" in cmd:
            return str(len(self.block))
        if "blockdev --setrw" in cmd:
            if not self.setrw_wedged:
                self.ro = False
            return ""
        if "blockdev --setro" in cmd:
            self.ro = True
            return ""
        if "blockdev --getro" in cmd:
            return "1" if self.ro else "0"
        for fragment, answer in self.answers.items():
            if fragment in cmd:
                return answer
        return ""

    # --- block device ---------------------------------------------------------
    def read_partition(self, node: str, size: int) -> bytes:
        self.read_calls.append((node, size))
        self.events.append("read_partition")
        if self.short_read is not None:
            return bytes(self.block[:self.short_read])
        return bytes(self.block[:size])

    def write_partition(self, node: str, data: bytes) -> None:
        self.ro_at_write = self.ro
        self.write_calls.append((node, bytes(data)))
        self.events.append("write_partition")
        # A raw write to a read-only block device would fail on the unit; enforce
        # that by construction so a "verified write" cannot silently bypass the
        # setrw/setro bracket (mirrors the read-only guard in test_device.py).
        if self.ro:
            raise AssertionError(
                f"refusing to write {node}: block device is read-only (missing setrw)")
        if self.fail_write is not None:
            raise self.fail_write
        self.block = bytearray(data)
        if self.corrupt_write:
            # Flip a byte so the post-write readback hash will not match.
            self.block[0] ^= 0xFF

    def close(self) -> None:
        self.closed = True
