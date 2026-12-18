"""Offline builder for the modified vendor image.

Takes a stock `vendor.img` (dumped from the user's own unit by `backup`) and
produces a modified copy. Two boot variants are supported, selected by `variant`:

  * "adb" (default, legacy): adds, additively, exactly two files —
      - /vendor/bin/usb_adb_boot.sh      (label system_file, mode 0755, root:root)
      - /vendor/etc/init/init.e3t.usb.rc (existing file + appended init stanza)
    The appended stanza runs openO4's own boot script.

  * "tgd": changes exactly ONE file —
      - /vendor/etc/init/init.e3t.usb.rc (existing file + appended init stanza)
    The appended stanza execs tinkerglass `tgd boot` instead. No script file is
    planted; tinkerglass owns that path through its own payload tree.

Everything here is pure, offline filesystem work via `debugfs` (no mount, no root,
no device contact). It refuses (fail-closed) if the stock image does not have the
structure it expects, and it verifies that ONLY the intended file(s) changed —
the exact change set depends on the variant and is enforced fail-closed.

Image root maps to /vendor, so in-image paths are /bin/... and /etc/init/...
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

# In-image paths (image root == /vendor)
SCRIPT_PATH = "/bin/usb_adb_boot.sh"
RC_PATH = "/etc/init/init.e3t.usb.rc"

# Exact SELinux labels (stored with a trailing NUL byte on disk)
SCRIPT_LABEL = "u:object_r:system_file:s0"
RC_LABEL = "u:object_r:vendor_configs_file:s0"

# Structural anchors the stock rc MUST contain, or we refuse to build (fail-closed).
RC_REQUIRED_ANCHORS = (
    "on property:sys.usb.config=rndis,mass_storage,bulk,acm,adb",
    "service setup_usb",
    "on init_usb2",
)

PAYLOAD_DIR = Path(__file__).resolve().parent / "payload"

# Boot variants. "adb" is the legacy behaviour (plant openO4's own script + stanza);
# "tgd" appends a stanza that execs tinkerglass `tgd boot` and plants no script.
# Each variant pins the EXACT change set its build must produce vs the stock image,
# which `_verify_changed` enforces fail-closed.
DEFAULT_VARIANT = "adb"
VARIANTS = {
    "adb": {
        "stanza": "init-stanza.rc",
        "expected_changes": {"+bin/usb_adb_boot.sh", "~etc/init/init.e3t.usb.rc"},
        "write_script": True,
    },
    "tgd": {
        "stanza": "init-stanza-tgd.rc",
        "expected_changes": {"~etc/init/init.e3t.usb.rc"},
        "write_script": False,
    },
}


class BuildError(RuntimeError):
    pass


@dataclass
class BuildResult:
    out_path: str
    sha256: str
    changed_files: list[str]


def _debugfs(img: str, command: str, writable: bool = False, cwd: str | None = None) -> str:
    args = ["debugfs"]
    if writable:
        args.append("-w")
    args += ["-R", command, img]
    try:
        p = subprocess.run(args, capture_output=True, text=True, cwd=cwd, timeout=120)
    except FileNotFoundError as e:
        raise BuildError("debugfs not found — install e2fsprogs") from e
    if p.returncode != 0:
        raise BuildError(f"debugfs {command!r} failed: {p.stderr.strip() or p.returncode}")
    return p.stdout


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _label_file(tmp: Path, name: str, label: str) -> Path:
    # SELinux xattr value is stored NUL-terminated on disk.
    p = tmp / name
    p.write_bytes(label.encode() + b"\x00")
    return p


def structural_gate(stock_img: str) -> None:
    """Refuse (fail-closed) unless the stock image has the expected vendor layout."""
    with tempfile.TemporaryDirectory() as td:
        rc = Path(td) / "rc.orig"
        _debugfs(stock_img, f"dump {RC_PATH} {rc}")
        if not rc.exists() or rc.stat().st_size == 0:
            raise BuildError(f"{RC_PATH} missing/empty in stock image — unexpected firmware; refusing")
        text = rc.read_text(errors="replace")
        missing = [a for a in RC_REQUIRED_ANCHORS if a not in text]
        if missing:
            raise BuildError(
                "stock init.e3t.usb.rc is missing expected anchors "
                f"{missing!r} — unexpected firmware layout; refusing to build"
            )


def _verify_changed(stock_img: str, out_img: str, expected: set[str]) -> list[str]:
    """Tree-diff out_img against stock and assert the change set is EXACTLY `expected`.

    Fail-closed: any deviation (an extra, missing, or differently-changed file)
    raises BuildError. The `expected` set is pinned per boot variant by the caller,
    so this stays variant-aware without weakening the guarantee.
    """
    with tempfile.TemporaryDirectory() as td:
        a, b = Path(td) / "a", Path(td) / "b"
        a.mkdir(); b.mkdir()
        _debugfs(stock_img, f"rdump / {a}")
        _debugfs(out_img, f"rdump / {b}")
        changed: list[str] = []
        for root, _dirs, files in os.walk(b):
            for fn in files:
                rel = os.path.relpath(os.path.join(root, fn), b)
                pa = a / rel
                pb = b / rel
                if not pa.exists():
                    changed.append("+" + rel)
                elif pa.read_bytes() != pb.read_bytes():
                    changed.append("~" + rel)
        for root, _dirs, files in os.walk(a):
            for fn in files:
                rel = os.path.relpath(os.path.join(root, fn), a)
                if not (b / rel).exists():
                    changed.append("-" + rel)
        if set(changed) != expected:
            raise BuildError(f"unexpected changes vs stock: {sorted(changed)} (expected {sorted(expected)})")
        return sorted(changed)


def build_persistence_image(stock_img: str, out_img: str,
                            variant: str = DEFAULT_VARIANT) -> BuildResult:
    if variant not in VARIANTS:
        raise BuildError(f"unknown boot variant {variant!r} (expected one of {sorted(VARIANTS)})")
    spec = VARIANTS[variant]
    if not Path(stock_img).is_file():
        raise BuildError(f"stock image not found: {stock_img}")
    structural_gate(stock_img)

    shutil.copyfile(stock_img, out_img)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        stanza = (PAYLOAD_DIR / spec["stanza"]).read_text()
        lbl_rc = _label_file(tmp, "lbl_rc", RC_LABEL)

        # Dump the real rc and append the variant's stanza.
        rc_new = tmp / "rc.new"
        _debugfs(out_img, f"dump {RC_PATH} {rc_new}")
        with open(rc_new, "a") as f:
            f.write("\n" + stanza.rstrip() + "\n")

        # The timestamp zeroing (inode a/m/c/crtime, superblock write-time) makes the
        # build byte-reproducible: same stock image -> same persistence image, so it
        # can be verified by hash.
        def _zero_times(path: str) -> str:
            return "".join(f"sif {path} {field} 0\n" for field in ("atime", "mtime", "ctime", "crtime"))

        # Optional script write (only the "adb" variant plants usb_adb_boot.sh).
        script_block = ""
        if spec["write_script"]:
            script_src = PAYLOAD_DIR / "usb_adb_boot.sh"
            lbl_script = _label_file(tmp, "lbl_script", SCRIPT_LABEL)
            script_block = """\
write {script_src} {sp}
sif {sp} mode 0100755
sif {sp} uid 0
sif {sp} gid 0
ea_set -f {lbl_script} {sp} security.selinux
{zero_script}""".format(script_src=script_src, sp=SCRIPT_PATH, lbl_script=lbl_script,
                        zero_script=_zero_times(SCRIPT_PATH))

        # Apply all edits in one writable debugfs session.
        script = """\
{script_block}rm {rp}
write {rc_new} {rp}
sif {rp} mode 0100644
sif {rp} uid 0
sif {rp} gid 0
ea_set -f {lbl_rc} {rp} security.selinux
{zero_rc}ssv wtime 0
quit
""".format(script_block=script_block, rp=RC_PATH, rc_new=rc_new, lbl_rc=lbl_rc,
           zero_rc=_zero_times(RC_PATH))
        p = subprocess.run(["debugfs", "-w", out_img], input=script,
                           text=True, capture_output=True, timeout=120)
        if p.returncode != 0:
            raise BuildError(f"debugfs edit session failed: {p.stderr.strip() or p.returncode}")

    # Validate filesystem + confirm the variant's exact minimal change set.
    fsck = subprocess.run(["e2fsck", "-fn", out_img], capture_output=True, text=True, timeout=120)
    if fsck.returncode not in (0,):  # 0 = clean; anything else means we don't ship it
        raise BuildError(f"e2fsck not clean on built image (rc={fsck.returncode}):\n{fsck.stdout}")
    changed = _verify_changed(stock_img, out_img, spec["expected_changes"])

    return BuildResult(out_path=out_img, sha256=_sha256(out_img), changed_files=changed)
