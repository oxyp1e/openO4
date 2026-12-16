"""Offline tests for `openo4.install` — the only command that writes the unit.

Order is the safety design: gate -> validate backup -> build -> (dry-run stops
here) -> require the typed ack -> write+verify -> reboot. `build.structural_gate`
and `build.build_persistence_image` need debugfs, so both are monkeypatched; the
in-memory transport (see `_fakes.py`) stands in for the device.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest import mock

from openo4 import build, duml, install, ops
from tests._fakes import BlockFakeTransport, VENDOR_NODE

PART_SIZE = 4096


def fake_build(built_blob: bytes, changed=("+bin/usb_adb_boot.sh",
                                          "~etc/init/init.e3t.usb.rc")):
    """Stand in for build.build_persistence_image: write a known blob, return a
    BuildResult — no debugfs, no device."""
    def _impl(stock_img, out_img):
        with open(out_img, "wb") as f:
            f.write(built_blob)
        return build.BuildResult(out_path=out_img, sha256=ops.sha256(built_blob),
                                 changed_files=list(changed))
    return _impl


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.backup = os.path.join(self.tmp, "vendor.img")
        self._write_backup(b"\x00" * PART_SIZE)
        # Offline guard: no test may reach the real debugfs/e2fsck subprocess.
        # A regression that forgets to patch build.* should fail loudly here.
        guard = mock.patch.object(build.subprocess, "run",
                                  side_effect=AssertionError("debugfs/subprocess hit in an offline test"))
        guard.start()
        self.addCleanup(guard.stop)

    def _write_backup(self, data: bytes):
        with open(self.backup, "wb") as f:
            f.write(data)

    def _transport(self, **kw):
        return BlockFakeTransport(block=b"\x00" * PART_SIZE, **kw)

    # --- gate + backup validation --------------------------------------------
    def test_refuses_an_unrecognized_unit(self):
        t = self._transport(answers={"ro.product.device": "e3t_za999"})
        with self.assertRaises(ops.Refused):
            install.run_install(t, self.backup, dry_run=True)
        self.assertEqual(t.write_calls, [])

    def test_refuses_a_missing_backup(self):
        t = self._transport()
        with self.assertRaises(duml.TransportError) as cm:
            install.run_install(t, os.path.join(self.tmp, "nope.img"), dry_run=True)
        self.assertIn("backup not found", str(cm.exception))

    def test_refuses_a_backup_of_the_wrong_size(self):
        self._write_backup(b"\x00" * (PART_SIZE - 1))
        t = self._transport()
        with self.assertRaises(duml.TransportError) as cm:
            install.run_install(t, self.backup, dry_run=True)
        self.assertIn("not for this partition", str(cm.exception))

    def test_refuses_a_backup_that_fails_the_structural_gate(self):
        t = self._transport()
        with mock.patch.object(build, "structural_gate",
                               side_effect=build.BuildError("missing anchors")):
            with self.assertRaises(duml.TransportError) as cm:
                install.run_install(t, self.backup, dry_run=True)
        self.assertIn("not a valid stock vendor image", str(cm.exception))

    # --- dry run --------------------------------------------------------------
    def test_dry_run_returns_a_plan_and_writes_nothing(self):
        t = self._transport()
        built = b"\x5a" * PART_SIZE
        with mock.patch.object(build, "structural_gate", return_value=None), \
             mock.patch.object(build, "build_persistence_image", fake_build(built)):
            result = install.run_install(t, self.backup, dry_run=True)

        self.assertTrue(result.dry_run)
        self.assertIsNone(result.written_sha256)
        self.assertFalse(result.rebooted)
        self.assertEqual(result.plan.node, VENDOR_NODE)
        self.assertEqual(result.plan.size, PART_SIZE)
        self.assertEqual(result.plan.image_sha256, ops.sha256(built))
        self.assertIn("+bin/usb_adb_boot.sh", result.plan.changed_files)
        # Nothing was written: no setrw, no partition write.
        self.assertEqual(t.write_calls, [])
        self.assertFalse(any("--setrw" in c for c in t.commands))

    # --- real write -----------------------------------------------------------
    def test_a_wrong_or_missing_ack_raises_and_writes_nothing(self):
        built = b"\x5a" * PART_SIZE
        for ack in (None, "nope", install.RISK_ACK.lower()):
            with self.subTest(ack=ack):
                t = self._transport()
                with mock.patch.object(build, "structural_gate", return_value=None), \
                     mock.patch.object(build, "build_persistence_image", fake_build(built)):
                    with self.assertRaises(duml.TransportError) as cm:
                        install.run_install(t, self.backup, dry_run=False, ack=ack)
                self.assertIn("acknowledgement", str(cm.exception))
                self.assertEqual(t.write_calls, [])
                self.assertFalse(any("--setrw" in c for c in t.commands))

    def test_rejects_a_built_image_of_the_wrong_size(self):
        t = self._transport()
        built = b"\x5a" * (PART_SIZE + 8)    # build produced the wrong length
        with mock.patch.object(build, "structural_gate", return_value=None), \
             mock.patch.object(build, "build_persistence_image", fake_build(built)):
            with self.assertRaises(duml.TransportError) as cm:
                install.run_install(t, self.backup, dry_run=False, ack=install.RISK_ACK)
        self.assertIn("built image size", str(cm.exception))
        self.assertEqual(t.write_calls, [])

    def test_with_the_ack_it_writes_verifies_and_reboots(self):
        t = self._transport()
        t.raise_on = "reboot"               # the reboot drops the channel
        built = b"\x5a" * PART_SIZE
        with mock.patch.object(build, "structural_gate", return_value=None), \
             mock.patch.object(build, "build_persistence_image", fake_build(built)), \
             mock.patch.object(ops, "write_image_verified",
                               wraps=ops.write_image_verified) as wiv:
            result = install.run_install(t, self.backup, dry_run=False,
                                         ack=install.RISK_ACK)

        wiv.assert_called_once_with(t, VENDOR_NODE, built)
        self.assertFalse(result.dry_run)
        self.assertTrue(result.rebooted)
        self.assertEqual(result.written_sha256, ops.sha256(built))
        self.assertEqual(t.write_calls, [(VENDOR_NODE, built)])
        self.assertEqual(bytes(t.block), built)
        self.assertTrue(t.ro, "install must leave the device read-only after writing")
        # The verifying readback must precede the reboot, and the reboot must fire.
        self.assertLess(t.events.index("read_partition"),
                        next(i for i, e in enumerate(t.events) if "reboot" in e),
                        "the post-write verify must happen before the reboot")

    def test_a_failed_verify_does_not_reboot(self):
        # The brick-prevention property: the reboot (install.py step 7) is only
        # reached if the readback matched. Two ways the write can fail to verify.
        built = b"\x5a" * PART_SIZE
        for label, setup in (("readback mismatch", lambda t: setattr(t, "corrupt_write", True)),
                             ("write raises", lambda t: setattr(t, "fail_write",
                                                                duml.TransportError("stream broke")))):
            with self.subTest(case=label):
                t = self._transport()
                t.raise_on = "reboot"       # ensure a reboot WOULD be detectable
                setup(t)
                with mock.patch.object(build, "structural_gate", return_value=None), \
                     mock.patch.object(build, "build_persistence_image", fake_build(built)):
                    with self.assertRaises(duml.TransportError):
                        install.run_install(t, self.backup, dry_run=False,
                                            ack=install.RISK_ACK)
                self.assertFalse(any("reboot" in c for c in t.commands),
                                 "a failed verify must never reach the reboot")
                self.assertTrue(t.ro, "a failed verify must leave the device read-only")


if __name__ == "__main__":
    unittest.main()
