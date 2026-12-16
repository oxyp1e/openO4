"""Read-only interrogation of the unit: identity, fail-closed gate, persistence state.

Everything here is a `Transport.run()` query — no writes, no `dd of=`, no `setprop`,
no reboot. The two CLI commands (`detect`, `status`) are thin printers on top of
this module so later phases can reuse the same reading instead of re-deriving it.

The queries mirror what the O4 project's own guard (`tools/check-verity-ro`)
established against this hardware, so the fields and their expected values are
measured, not guessed. The one deliberate difference: that guard asks `dmsetup`
for the current dm-verity table, and this firmware has no `dmsetup` — so dm-verity
is reported from `/proc/cmdline` and the `/system` device-mapper source, and the
absence of a live table query is *stated* rather than papered over.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import duml

# --- what a write is allowed to touch (see COMPAT.md) -------------------------

PRODUCT = "e3t_za530"
TESTED_FIRMWARE = {"01.00.04.00"}          # v01.00.0400 on the bench unit
VENDOR_NODE_BY_SLOT = {"1": "/dev/block/mmcblk0p17", "2": "/dev/block/mmcblk0p18"}

# Payload the persistence image installs (see build.py), used to answer "is it installed".
PAYLOAD_SCRIPT = "/vendor/bin/usb_adb_boot.sh"
PAYLOAD_RC = "/vendor/etc/init/init.e3t.usb.rc"
PAYLOAD_STANZA_MARK = "usb_adb_boot"


# --- parsing (pure, so it can be tested without a device) --------------------

def cmdline_map(text: str) -> dict[str, str]:
    out = {}
    for token in text.split():
        if "=" in token:
            key, value = token.split("=", 1)
            out[key] = value
    return out


def mounts_map(text: str) -> dict[str, tuple[str, str, set[str]]]:
    """`/proc/mounts` lines for the mounts openO4 reasons about: source, fstype, options."""
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[1] in {"/system", "/vendor"}:
            out[parts[1]] = (parts[0], parts[2], set(parts[3].split(",")))
    return out


@dataclass
class Identity:
    """What the unit says it is. Read once; the gate reads nothing else."""

    usb_product: str = ""
    usb_serial: str = ""
    product: str = ""
    firmware: str = ""
    production_sn: str = ""
    slot: str = ""
    veritymode: str = ""
    verity: str = ""
    system_source: str = ""
    system_fs: str = ""
    system_options: set[str] = field(default_factory=set)
    vendor_source: str = ""
    vendor_fs: str = ""
    vendor_options: set[str] = field(default_factory=set)
    cmdline: dict[str, str] = field(default_factory=dict)

    @property
    def vendor_node(self) -> str:
        return VENDOR_NODE_BY_SLOT.get(self.slot, "")


def read_identity(transport: duml.Transport) -> Identity:
    cmdline = cmdline_map(transport.run("cat /proc/cmdline", timeout=15.0))
    mounts = mounts_map(transport.run("cat /proc/mounts", timeout=15.0))
    system_source, system_fs, system_options = mounts.get("/system", ("", "", set()))
    vendor_source, vendor_fs, vendor_options = mounts.get("/vendor", ("", "", set()))

    return Identity(
        usb_product=transport.usb_product(),
        usb_serial=transport.usb_serial(),
        product=transport.run("getprop ro.product.device", timeout=15.0).strip(),
        firmware=transport.run("getprop dji.prop.external_version", timeout=15.0).strip(),
        production_sn=cmdline.get("production_sn", ""),
        slot=cmdline.get("androidboot.slot_suffix", ""),
        veritymode=cmdline.get("androidboot.veritymode", ""),
        verity=cmdline.get("androidboot.verity", ""),
        system_source=system_source,
        system_fs=system_fs,
        system_options=system_options,
        vendor_source=vendor_source,
        vendor_fs=vendor_fs,
        vendor_options=vendor_options,
        cmdline=cmdline,
    )


def gate(ident: Identity) -> list[str]:
    """Return the reasons a write must be refused; empty means "recognized".

    Deliberately blunt: every branch here is a reason to refuse, never a warning
    to wave through. `COMPAT.md` is the contract — one unit, one firmware.
    """
    why: list[str] = []
    if ident.product != PRODUCT:
        why.append(f"product is {ident.product!r}, expected {PRODUCT!r}")
    if ident.firmware not in TESTED_FIRMWARE:
        why.append(f"firmware is {ident.firmware!r}, expected one of "
                   f"{sorted(TESTED_FIRMWARE)}")
    if ident.slot not in VENDOR_NODE_BY_SLOT:
        why.append(f"active slot is {ident.slot!r}, expected '1' or '2'")
    elif ident.vendor_source != ident.vendor_node:
        why.append(f"/vendor is mounted from {ident.vendor_source!r}, expected "
                   f"{ident.vendor_node!r} for slot {ident.slot}")
    if not ident.system_source.startswith("/dev/block/dm-"):
        why.append(f"/system source is {ident.system_source!r}, expected a "
                   f"device-mapper node (/dev/block/dm-N)")
    if ident.system_fs != "ext4" or "ro" not in ident.system_options:
        why.append("/system is not ext4 mounted read-only")
    if ident.vendor_fs != "ext4" or "ro" not in ident.vendor_options:
        why.append("/vendor is not ext4 mounted read-only")
    if ident.veritymode != "enforcing":
        why.append(f"androidboot.veritymode is {ident.veritymode!r}, expected 'enforcing'")
    if ident.verity != "1":
        why.append(f"androidboot.verity is {ident.verity!r}, expected '1'")
    return why


@dataclass
class State:
    """Is persistence installed, and what does the running system look like?"""

    script_present: bool = False
    stanza_present: bool = False
    usb_config: str = ""
    adb_root: str = ""
    adb_tcp_port: str = ""
    selinux: str = ""
    vendor_ro_flag: str = ""
    inspector: str = ""

    @property
    def persistence_installed(self) -> bool:
        return self.script_present and self.stanza_present


def read_state(transport: duml.Transport, ident: Identity) -> State:
    def present(path: str, grep: str | None = None) -> bool:
        if grep:
            query = f"grep -c '{grep}' {path} 2>/dev/null || echo 0"
        else:
            query = f"[ -f {path} ] && echo 1 || echo 0"
        return transport.run(query, timeout=15.0).strip() not in {"", "0"}

    # `getenforce` is denied to some domains; the sysfs node answers anyway.
    selinux = transport.run(
        "getenforce 2>/dev/null || cat /sys/fs/selinux/enforce 2>/dev/null", timeout=15.0
    ).strip()

    vendor_ro = ""
    if ident.vendor_node:
        name = ident.vendor_node.rsplit("/", 1)[-1]
        vendor_ro = transport.run(
            f"cat /sys/block/mmcblk0/{name}/ro 2>/dev/null", timeout=15.0
        ).strip()

    return State(
        script_present=present(PAYLOAD_SCRIPT),
        stanza_present=present(PAYLOAD_RC, PAYLOAD_STANZA_MARK),
        usb_config=transport.run("getprop sys.usb.config", timeout=15.0).strip(),
        adb_root=transport.run("getprop service.adb.root", timeout=15.0).strip(),
        adb_tcp_port=transport.run("getprop service.adb.tcp.port", timeout=15.0).strip(),
        selinux=selinux,
        vendor_ro_flag=vendor_ro,
        inspector=transport.run("id", timeout=15.0).strip(),
    )


def mask_serial(serial: str) -> str:
    """A hardware id; show enough to compare, not enough to leak."""
    if not serial:
        return "(none)"
    return f"{serial[:4]}…{serial[-2:]}" if len(serial) > 8 else "…"


def mask_product(product: str) -> str:
    """iProduct embeds the production serial on this hardware (``O4-<serial>``);
    keep the model prefix, mask the serial tail."""
    if not product:
        return "(none)"
    head, sep, tail = product.partition("-")
    if sep and len(tail) > 4:
        return f"{head}-…{tail[-2:]}"
    return mask_serial(product)
