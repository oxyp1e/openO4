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

from . import __version__, backup, build, device, duml, install, ops, restore

RISK_ACK = install.RISK_ACK


# --- command handlers ---

def cmd_detect(args: argparse.Namespace) -> int:
    """Identify the unit and print a fail-closed verdict. Read-only."""
    transport = _open()
    if transport is None:
        return 1
    try:
        ident = device.read_identity(transport)
    finally:
        transport.close()

    print(f"unit      : {device.mask_product(ident.usb_product)} (usb), serial {device.mask_serial(ident.usb_serial)}")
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


def _device_op(fn) -> int:
    """Open the transport, run fn(transport), map the standard failures to exit codes."""
    transport = _open()
    if transport is None:
        return 1
    try:
        fn(transport)
        return 0
    except ops.Refused as e:
        print("\nREFUSED — this unit is outside the tested surface:", file=sys.stderr)
        for why in e.reasons:
            print(f"  - {why}", file=sys.stderr)
        return 3
    except build.BuildError as e:
        print(f"openo4: {e}", file=sys.stderr)
        return 1
    except duml.TransportError as e:
        print(f"openo4: {e}", file=sys.stderr)
        return 1
    finally:
        transport.close()


def cmd_shell(args: argparse.Namespace) -> int:
    """uid-0 shell over DUML: one-shot (`shell -- id`) or interactive."""
    def go(t: duml.Transport) -> None:
        if args.command:
            out = t.run(" ".join(args.command), timeout=120.0)
            if out:
                print(out)
            return
        print("openo4 shell (uid-0, DUML). 'exit' or Ctrl-D to quit.")
        while True:
            try:
                line = input("o4# ")
            except EOFError:
                print()
                return
            if line.strip() in {"exit", "quit"}:
                return
            if not line.strip():
                continue
            out = t.run(line, timeout=120.0)
            if out:
                print(out)
    return _device_op(go)


def cmd_backup(args: argparse.Namespace) -> int:
    def go(t: duml.Transport) -> None:
        print("reading the whole vendor partition over the shell — this takes a while...")
        r = backup.run_backup(t, args.out)
        print(f"  node   : {r.node} (slot {r.slot})")
        print(f"  size   : {r.size} bytes")
        print(f"  sha256 : {r.sha256}")
        print(f"  saved  : {r.path}")
        print(f"  meta   : {r.meta_path}")
        print("\nKeep this image — it is your rollback (`openo4 restore <file>`).")
    return _device_op(go)


def cmd_restore(args: argparse.Namespace) -> int:
    def go(t: duml.Transport) -> None:
        print(f"restoring {args.image}: setrw -> write -> setro -> readback-verify ...")
        r = restore.run_restore(t, args.image)
        print(f"  node   : {r.node}")
        print(f"  sha256 : {r.sha256}  (readback-verified)")
        print("\nRestore verified on the partition. Reboot the unit to boot it.")
    return _device_op(go)


def cmd_build(args: argparse.Namespace) -> int:
    """Offline: produce the persistence image from a stock vendor.img. No device."""
    try:
        r = build.build_persistence_image(args.stock, args.out, variant=args.boot)
    except build.BuildError as e:
        print(f"openo4 build: {e}", file=sys.stderr)
        return 1
    print(f"built persistence image from {args.stock}")
    print(f"  out     : {r.out_path}")
    print(f"  sha256  : {r.sha256}")
    print(f"  changed : {', '.join(r.changed_files)}")
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    def go(t: duml.Transport) -> None:
        r = install.run_install(t, args.backup, dry_run=args.dry_run, ack=args.ack, variant=args.boot)
        p = r.plan
        print("plan:")
        print(f"  partition  : {p.node} ({p.size} bytes)")
        print(f"  backup     : {p.backup_path}  sha {p.backup_sha256}")
        print(f"  persistence: sha {p.image_sha256}")
        print(f"  changes    : {', '.join(p.changed_files)}")
        if r.dry_run:
            print("\nDRY RUN — nothing was written.")
            print(f'  to install: openo4 install --backup {p.backup_path} --yes --ack "{RISK_ACK}"')
            print("  WARNING: no recovery from a full boot brick. See SAFETY.md.")
        else:
            print(f"\nWRITTEN + readback-verified: sha {r.written_sha256}")
            print("Reboot triggered. After the unit is back (~60-90s): `openo4 status` to confirm.")
    return _device_op(go)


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
    s.add_argument("--boot", choices=sorted(build.VARIANTS), default=build.DEFAULT_VARIANT,
                   help="boot variant: 'adb' (openO4 script + stanza, default) or 'tgd' (tinkerglass tgd boot stanza only)")
    s.set_defaults(func=cmd_build)

    s = sub.add_parser("install", help="write persistence (gated; dry-run by default)")
    s.add_argument("--backup", required=True, help="verified stock vendor.img (from `backup`)")
    s.add_argument("--dry-run", action="store_true", default=True, help="show the plan, change nothing (default)")
    s.add_argument("--yes", dest="dry_run", action="store_false", help="actually write (requires typed risk ack)")
    s.add_argument("--ack", default=None, help=f'risk acknowledgement; must equal: "{RISK_ACK}"')
    s.add_argument("--boot", choices=sorted(build.VARIANTS), default=build.DEFAULT_VARIANT,
                   help="boot variant: 'adb' (openO4 script + stanza, default) or 'tgd' (tinkerglass tgd boot stanza only)")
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
