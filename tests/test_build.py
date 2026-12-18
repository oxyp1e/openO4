"""Tests for `openo4.build` — the offline vendor-image builder.

Two layers, mirroring the repo's offline-first convention:

  * Unit tests that need no external tools (payload content, variant wiring,
    fail-closed validation of an unknown variant).
  * Real-image tests that build an ext4 fixture and run the actual
    debugfs/e2fsck pipeline. These are SKIPPED gracefully when e2fsprogs
    (mke2fs/debugfs/e2fsck) is not on PATH, so the suite still runs on a host
    without it (e.g. stock macOS); CI with e2fsprogs exercises them.

The focus is the "tgd" boot variant: it must change EXACTLY one vendor file
(`~etc/init/init.e3t.usb.rc`) and plant no usb_adb_boot.sh, while the legacy
"adb" variant keeps its exact two-file change set (regression).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from openo4 import build

# e2fsprogs tools the real-image build pipeline needs end to end.
_REQUIRED_TOOLS = ("mke2fs", "debugfs", "e2fsck")
_TOOLS_PRESENT = all(shutil.which(t) for t in _REQUIRED_TOOLS)
_SKIP_REASON = (
    "e2fsprogs not fully available (need "
    + ", ".join(_REQUIRED_TOOLS)
    + ") — skipping real-image build tests"
)

# A minimal stock init.e3t.usb.rc carrying the structural anchors the gate requires.
STOCK_RC = (
    "on init_usb2\n"
    "    write /sys/class/android_usb/android0/enable 0\n"
    "\n"
    "service setup_usb /vendor/bin/setup_usb\n"
    "    oneshot\n"
    "\n"
    "on property:sys.usb.config=rndis,mass_storage,bulk,acm,adb\n"
    "    start setup_usb\n"
)

TGD_EXEC = "/vendor/tinkerglass/current/bin/tgd boot"


def _make_vendor_fixture(path: str, rc_text: str | None = STOCK_RC) -> None:
    """Build a small ext4 image that looks like a stock /vendor: /bin and
    /etc/init exist, and (optionally) the stock rc is planted. With rc_text=None
    the image has no rc at all (used to prove the structural gate refuses it)."""
    subprocess.run(["mke2fs", "-F", "-q", "-t", "ext4", path, "8M"],
                   check=True, capture_output=True, text=True)
    lines = ["mkdir /bin", "mkdir /etc", "mkdir /etc/init"]
    with tempfile.TemporaryDirectory() as td:
        if rc_text is not None:
            rc = os.path.join(td, "rc")
            Path(rc).write_text(rc_text)
            lines.append(f"write {rc} /etc/init/init.e3t.usb.rc")
        lines.append("quit")
        subprocess.run(["debugfs", "-w", path], input="\n".join(lines) + "\n",
                       check=True, capture_output=True, text=True)


def _dump_rc(img: str) -> str:
    """Read /etc/init/init.e3t.usb.rc back out of an image via debugfs."""
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "rc")
        subprocess.run(["debugfs", "-R", f"dump /etc/init/init.e3t.usb.rc {out}", img],
                       check=True, capture_output=True, text=True)
        return Path(out).read_text(errors="replace")


# --- unit tests (no external tools) ------------------------------------------
class VariantWiringTests(unittest.TestCase):
    def test_variants_pin_the_expected_change_sets(self):
        self.assertEqual(build.VARIANTS["adb"]["expected_changes"],
                         {"+bin/usb_adb_boot.sh", "~etc/init/init.e3t.usb.rc"})
        self.assertEqual(build.VARIANTS["tgd"]["expected_changes"],
                         {"~etc/init/init.e3t.usb.rc"})
        self.assertTrue(build.VARIANTS["adb"]["write_script"])
        self.assertFalse(build.VARIANTS["tgd"]["write_script"])
        self.assertEqual(build.DEFAULT_VARIANT, "adb")

    def test_tgd_payload_stanza_content(self):
        text = (build.PAYLOAD_DIR / "init-stanza-tgd.rc").read_text()
        self.assertIn("service tinkerglass_boot " + TGD_EXEC, text)
        self.assertIn("seclabel u:r:dji_services:s0", text)
        self.assertIn("on property:init.svc.start_dji_system=stopped", text)
        self.assertIn("start tinkerglass_boot", text)
        # The tgd stanza must not EXEC openO4's own boot script (a header comment
        # may still mention it by name); it hands boot to tgd instead.
        self.assertNotIn("service usb_adb_boot", text)
        self.assertNotIn("/vendor/bin/usb_adb_boot.sh", text)

    def test_unknown_variant_is_fail_closed(self):
        # Rejected before any filesystem/tool work (no stock image needed).
        with self.assertRaises(build.BuildError) as cm:
            build.build_persistence_image("/nonexistent/stock.img", "/nonexistent/out.img",
                                          variant="bogus")
        self.assertIn("unknown boot variant", str(cm.exception))


# --- real-image tests (ext4 fixture + debugfs/e2fsck) ------------------------
@unittest.skipUnless(_TOOLS_PRESENT, _SKIP_REASON)
class RealImageBuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.stock = os.path.join(self.tmp, "vendor.img")
        self.out = os.path.join(self.tmp, "out.img")

    def test_tgd_changes_only_the_rc_and_plants_the_tgd_stanza(self):
        _make_vendor_fixture(self.stock)
        result = build.build_persistence_image(self.stock, self.out, variant="tgd")
        # (a) ONLY the rc changed — no usb_adb_boot.sh.
        self.assertEqual(result.changed_files, ["~etc/init/init.e3t.usb.rc"])
        self.assertNotIn("+bin/usb_adb_boot.sh", result.changed_files)
        # ... and the built rc now execs tinkerglass tgd.
        rc = _dump_rc(self.out)
        self.assertIn("service tinkerglass_boot " + TGD_EXEC, rc)
        self.assertIn(TGD_EXEC, rc)
        self.assertIn("start tinkerglass_boot", rc)
        # The original stock content is preserved (stanza is appended, not replacing).
        self.assertIn("service setup_usb", rc)

    def test_structural_gate_rejects_a_non_vendor_image(self):
        # (b) An ext4 image with no stock rc is not the expected vendor layout.
        plain = os.path.join(self.tmp, "plain.img")
        _make_vendor_fixture(plain, rc_text=None)
        with self.assertRaises(build.BuildError):
            build.structural_gate(plain)
        # The whole build also refuses, for either variant, without writing output.
        for variant in ("adb", "tgd"):
            with self.subTest(variant=variant):
                with self.assertRaises(build.BuildError):
                    build.build_persistence_image(plain, self.out, variant=variant)

    def test_adb_variant_still_produces_exactly_two_file_change_set(self):
        # (c) Regression: legacy variant is unchanged.
        _make_vendor_fixture(self.stock)
        result = build.build_persistence_image(self.stock, self.out, variant="adb")
        self.assertEqual(set(result.changed_files),
                         {"+bin/usb_adb_boot.sh", "~etc/init/init.e3t.usb.rc"})
        rc = _dump_rc(self.out)
        self.assertIn("service usb_adb_boot /vendor/bin/usb_adb_boot.sh", rc)
        self.assertNotIn("tinkerglass", rc)

    def test_default_variant_matches_explicit_adb(self):
        _make_vendor_fixture(self.stock)
        default = build.build_persistence_image(self.stock, self.out)
        out2 = os.path.join(self.tmp, "out2.img")
        _make_vendor_fixture(self.stock + ".2")
        explicit = build.build_persistence_image(self.stock + ".2", out2, variant="adb")
        self.assertEqual(set(default.changed_files), set(explicit.changed_files))


if __name__ == "__main__":
    unittest.main()
