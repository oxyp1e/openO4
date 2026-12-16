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

from . import __version__

RISK_ACK = "I ACCEPT THE BRICK RISK"


def _todo(name: str) -> int:
    print(f"openo4 {name}: not yet implemented (scaffold).", file=sys.stderr)
    return 2


# --- command handlers (stubs; filled in phases 1-3) ---

def cmd_detect(args: argparse.Namespace) -> int:
    # Phase 1: enumerate DJI USB, open DUML, read identity, FAIL-CLOSED firmware gate.
    return _todo("detect")


def cmd_status(args: argparse.Namespace) -> int:
    # Phase 1: report whether persistence is installed + current adb/selinux/verity state.
    return _todo("status")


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
