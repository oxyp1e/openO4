"""openO4 CLI — recovery-first.

Command surface (implemented in phases; see docs/method.md):

  detect              identify unit + firmware; FAIL-CLOSED gate (read-only)
  status              current persistence state (read-only)
  shell [-- CMD]      DUML uid-0 shell / one-shot command (the access primitive)
  backup  -o FILE     dump + verify stock vendor.img  (MANDATORY before install)
  restore FILE        roll back vendor from a verified stock image
  build   -o FILE     produce the persistence image offline (no device write)
  install             backup-check -> write -> readback-verify -> reboot -> confirm

Safety contract (see SAFETY.md):
  * Anything that writes refuses on an unrecognized unit/firmware.
  * `install` refuses without a verified backup, defaults to --dry-run, and
    requires --yes plus a typed risk acknowledgement.
  * Writes are read back and hash-compared before any reboot.
"""

from __future__ import annotations

import argparse
import sys

from . import __version__, device, duml

RISK_ACK = "I ACCEPT THE BRICK RISK"


def _todo(name: str) -> int:
    print(f"openo4 {name}: not yet implemented (scaffold).", file=sys.stderr)
    return 2


# --- command handlers (stubs; filled in phases 1-3) ---

def cmd_detect(args: argparse.Namespace) -> int:
    """Identify the unit and print a fail-closed verdict. Read-only."""
    transport = _open()
    if transport is None:
        return 1
    try:
        ident = device.read_identity(transport)
    finally:
        transport.close()

    print(f"unit      : {ident.usb_product} (usb), serial {device.mask_serial(ident.usb_serial)}")
    print(f"product   : {ident.product}")
    print(f"firmware  : {ident.firmware}   (tested: {', '.join(sorted(device.TESTED_FIRMWARE))})")
    print(f"slot      : {ident.slot}   system={ident.system_source} {ident.system_fs}"
          f"{',' + ','.join(sorted(ident.system_options)) if ident.system_options else ''}")
    print(f"            vendor={ident.vendor_source} {ident.vendor_fs}"
          f"{',' + ','.join(sorted(ident.vendor_options)) if ident.vendor_options else ''}")
    print(f"dm-verity : veritymode={ident.veritymode} verity={ident.verity} "
          f"(from /proc/cmdline; no live table query on this firmware)")

    reasons = device.gate(ident)
    if reasons:
        print("\nREFUSED — this unit is outside the tested surface:", file=sys.stderr)
        for why in reasons:
            print(f"  - {why}", file=sys.stderr)
        print("Writes stay refused. Read-only commands still work.", file=sys.stderr)
        return 3

    print("\nRECOGNIZED — identity, layout and mounts match COMPAT.md. Writes are gated, not yet safe.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Report persistence + adb/selinux/verity state. Read-only."""
    transport = _open()
    if transport is None:
        return 1
    try:
        ident = device.read_identity(transport)
        state = device.read_state(transport, ident)
    finally:
        transport.close()

    print(f"shell     : {state.inspector}")
    print(f"persistence: {'INSTALLED' if state.persistence_installed else 'not installed'}"
          f"   (script {'yes' if state.script_present else 'no'},"
          f" init stanza {'yes' if state.stanza_present else 'no'})")
    print(f"usb config: {state.usb_config or '(unset)'}")
    print(f"adb root  : {state.adb_root or '(unset)'}   tcp port: {state.adb_tcp_port or '(unset)'}")
    print(f"selinux   : {_selinux_word(state.selinux)}")
    print(f"vendor    : {ident.vendor_node or '(unknown slot)'} ro flag "
          f"{state.vendor_ro_flag or '(unreadable)'}")
    print(f"dm-verity : veritymode={ident.veritymode or '(unset)'} verity={ident.verity or '(unset)'}")

    pending = [why for why in device.gate(ident)]
    print(f"gate      : {'recognized' if not pending else 'REFUSED (' + str(len(pending)) + ' reason(s))'}")
    return 0 if not pending else 3


def _selinux_word(raw: str) -> str:
    if raw in {"1", "Enforcing"}:
        return "enforcing"
    if raw in {"0", "Permissive"}:
        return "PERMISSIVE"
    return f"unknown ({raw or 'no answer'})"


def _open() -> "duml.Transport | None":
    """Open the transport, turning the usual failures into one actionable line."""
    try:
        return duml.open_transport()
    except duml.TransportError as e:
        print(f"openo4: cannot reach the unit: {e}", file=sys.stderr)
        return None


def cmd_shell(args: argparse.Namespace) -> int:
    # Phase 1: DUML RCE shell (interactive or one-shot --).
    return _todo("shell")


def cmd_backup(args: argparse.Namespace) -> int:
    # Phase 2: dump mmcblk0p<active vendor> -> FILE, verify size+hash. Refuse to overwrite.
    return _todo("backup")


def cmd_restore(args: argparse.Namespace) -> int:
    # Phase 2: setrw -> dd FILE -> setro -> readback-verify. The bulletproof rollback.
    return _todo("restore")


def cmd_build(args: argparse.Namespace) -> int:
    # Phase 3: debugfs-modify a copy of the stock vendor image (offline). Tree-diff verified.
    return _todo("build")


def cmd_install(args: argparse.Namespace) -> int:
    # Phase 3: gate -> require backup -> build -> (dry-run shows plan) -> write -> readback-verify
    #          -> reboot only on match -> confirm across boot. Requires --yes + typed RISK_ACK.
    return _todo("install")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="openo4", description="Recovery-first persistent root ADB for a DJI O4 Lite (ZA530) you own. See SAFETY.md.")
    p.add_argument("--version", action="version", version=f"openo4 {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("detect", help="identify unit + firmware (read-only, fail-closed gate)").set_defaults(func=cmd_detect)
    sub.add_parser("status", help="current persistence / adb / selinux / verity state (read-only)").set_defaults(func=cmd_status)

    s = sub.add_parser("shell", help="DUML uid-0 shell or one-shot command")
    s.add_argument("command", nargs="*", help="command to run (omit for interactive)")
    s.set_defaults(func=cmd_shell)

    s = sub.add_parser("backup", help="dump + verify stock vendor.img (MANDATORY before install)")
    s.add_argument("-o", "--out", required=True, help="output image path")
    s.set_defaults(func=cmd_backup)

    s = sub.add_parser("restore", help="roll back vendor from a verified stock image")
    s.add_argument("image", help="stock vendor.img produced by `backup`")
    s.set_defaults(func=cmd_restore)

    s = sub.add_parser("build", help="produce the persistence image offline (no device write)")
    s.add_argument("--stock", required=True, help="stock vendor.img to base the modification on")
    s.add_argument("-o", "--out", required=True, help="output (modified) image path")
    s.set_defaults(func=cmd_build)

    s = sub.add_parser("install", help="write persistence (gated; dry-run by default)")
    s.add_argument("--backup", required=True, help="verified stock vendor.img (from `backup`)")
    s.add_argument("--dry-run", action="store_true", default=True, help="show the plan, change nothing (default)")
    s.add_argument("--yes", dest="dry_run", action="store_false", help="actually write (requires typed risk ack)")
    s.add_argument("--ack", default=None, help=f'risk acknowledgement; must equal: "{RISK_ACK}"')
    s.set_defaults(func=cmd_install)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\naborted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
