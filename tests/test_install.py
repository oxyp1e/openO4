"""Offline tests for `openo4.install` — the only command that writes the unit.

Order is the safety design: gate -> validate backup -> build -> (dry-run stops
here) -> require the typed ack -> write+verify -> reboot. `build.structural_gate`
and `build.build_persistence_image` need debugfs, so both are monkeypatched; the
in-memory transport (see `_fakes.py`) stands in for the device.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from openo4 import build, device, duml, install, ops
from tests._fakes import BlockFakeTransport, VENDOR_NODE

PART_SIZE = 4096


def fake_build(built_blob: bytes, changed=("+bin/usb_adb_boot.sh",
                                          "~etc/init/init.e3t.usb.rc")):
    """Stand in for build.build_persistence_image: write a known blob, return a
    BuildResult — no debugfs, no device. Accepts the `variant` kwarg that
    run_install threads through so the install-layer tests stay device-free."""
    def _impl(stock_img, out_img, variant=build.DEFAULT_VARIANT):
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

    def _write_meta(self, meta) -> None:
        """Write a sidecar `<backup>.meta.json`. `meta` is a dict (JSON) or raw str."""
        with open(self.backup + ".meta.json", "w") as f:
            f.write(meta if isinstance(meta, str) else json.dumps(meta))

    # The default bench unit: slot "2", USB product "O4-BENCHUNIT".
    MATCHING_META = {"slot": "2",
                     "usb_product_masked": device.mask_product("O4-BENCHUNIT")}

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
        # The structural gate now runs exactly once, inside build_persistence_image
        # (it is no longer duplicated in _validate_backup). Patching build.structural_gate
        # to raise proves the build step still gates the stock it builds from, and that a
        # gate failure refuses the install without writing anything.
        t = self._transport()
        with mock.patch.object(build, "structural_gate",
                               side_effect=build.BuildError("missing anchors")):
            with self.assertRaises(build.BuildError) as cm:
                install.run_install(t, self.backup, dry_run=True)
        self.assertIn("missing anchors", str(cm.exception))
        self.assertEqual(t.write_calls, [])

    # --- sidecar meta cross-check (refuse a backup from another unit/slot) -----
    def _build_patches(self, built: bytes):
        return (mock.patch.object(build, "structural_gate", return_value=None),
                mock.patch.object(build, "build_persistence_image", fake_build(built)))

    def test_refuses_a_backup_whose_meta_slot_differs(self):
        self._write_meta({"slot": "1", "usb_product_masked": self.MATCHING_META["usb_product_masked"]})
        t = self._transport()
        with self.assertRaises(ops.Refused) as cm:
            install.run_install(t, self.backup, dry_run=True)
        self.assertTrue(any("slot" in r for r in cm.exception.reasons))
        self.assertEqual(t.write_calls, [])

    def test_refuses_a_backup_whose_meta_usb_product_differs(self):
        self._write_meta({"slot": "2", "usb_product_masked": "O4-…ZZ"})
        t = self._transport()
        with self.assertRaises(ops.Refused) as cm:
            install.run_install(t, self.backup, dry_run=True)
        self.assertTrue(any("USB product" in r for r in cm.exception.reasons))
        self.assertEqual(t.write_calls, [])

    def test_a_matching_meta_proceeds(self):
        self._write_meta(self.MATCHING_META)
        t = self._transport()
        built = b"\x5a" * PART_SIZE
        g, b = self._build_patches(built)
        with g, b:
            result = install.run_install(t, self.backup, dry_run=True)
        self.assertTrue(result.dry_run)
        self.assertEqual(result.plan.image_sha256, ops.sha256(built))

    def test_no_meta_file_proceeds(self):
        # Backups predating the sidecar must still install — absence is not an error.
        self.assertFalse(os.path.exists(self.backup + ".meta.json"))
        t = self._transport()
        built = b"\x5a" * PART_SIZE
        g, b = self._build_patches(built)
        with g, b:
            result = install.run_install(t, self.backup, dry_run=True)
        self.assertTrue(result.dry_run)

    def test_a_malformed_meta_is_a_clear_error_not_a_crash(self):
        self._write_meta("{ this is not json")
        t = self._transport()
        with self.assertRaises(duml.TransportError) as cm:
            install.run_install(t, self.backup, dry_run=True)
        self.assertIn("meta", str(cm.exception))
        self.assertEqual(t.write_calls, [])

    # --- boot variant threading ----------------------------------------------
    def test_variant_defaults_to_adb_and_is_passed_to_build(self):
        t = self._transport()
        built = b"\x5a" * PART_SIZE
        with mock.patch.object(build, "structural_gate", return_value=None), \
             mock.patch.object(build, "build_persistence_image",
                               side_effect=fake_build(built)) as bpi:
            install.run_install(t, self.backup, dry_run=True)
        self.assertEqual(bpi.call_args.kwargs.get("variant"), "adb")

    def test_tgd_variant_is_threaded_through_and_reports_one_file_change(self):
        # The install layer must pass variant="tgd" to the offline builder and
        # surface the builder's (1-file) change set unchanged.
        t = self._transport()
        built = b"\x5a" * PART_SIZE
        tgd_build = fake_build(built, changed=("~etc/init/init.e3t.usb.rc",))
        with mock.patch.object(build, "structural_gate", return_value=None), \
             mock.patch.object(build, "build_persistence_image",
                               side_effect=tgd_build) as bpi:
            result = install.run_install(t, self.backup, dry_run=True, variant="tgd")
        self.assertEqual(bpi.call_args.kwargs.get("variant"), "tgd")
        self.assertEqual(result.plan.changed_files, ["~etc/init/init.e3t.usb.rc"])
        self.assertNotIn("+bin/usb_adb_boot.sh", result.plan.changed_files)
        self.assertEqual(t.write_calls, [])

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

    # --- reboot liveness (distinguish "already dead" from "reboot sent") -------
    def test_a_dead_channel_before_reboot_fails_loudly_not_a_fake_reboot(self):
        # The write + verify succeed, but the channel is already dead at the liveness
        # probe. install must raise there — NOT swallow it and claim rebooted=True.
        t = self._transport()
        t.raise_on = "true"                 # the pre-reboot liveness probe fails
        built = b"\x5a" * PART_SIZE
        g, b = self._build_patches(built)
        with g, b:
            with self.assertRaises(duml.TransportError):
                install.run_install(t, self.backup, dry_run=False, ack=install.RISK_ACK)
        # The write itself landed and the device was left read-only ...
        self.assertEqual(bytes(t.block), built)
        self.assertTrue(t.ro, "a dead-channel probe must still leave the device read-only")
        # ... but the reboot line was never issued and no reboot is claimed.
        self.assertFalse(any("reboot" in c for c in t.commands),
                         "a dead channel must not be reported as a reboot")

    def test_a_reboot_that_drops_the_channel_is_still_success(self):
        # Only the reboot line drops the channel (the probe succeeds). That remains a
        # genuine reboot -> rebooted=True, and the probe ran before the reboot line.
        t = self._transport()
        t.raise_on = "reboot"               # only the reboot line drops the channel
        built = b"\x5a" * PART_SIZE
        g, b = self._build_patches(built)
        with g, b:
            result = install.run_install(t, self.backup, dry_run=False, ack=install.RISK_ACK)
        self.assertTrue(result.rebooted)
        self.assertIn("true", t.commands, "the liveness probe must run before the reboot")
        self.assertLess(t.commands.index("true"),
                        next(i for i, c in enumerate(t.commands) if "reboot" in c),
                        "the liveness probe must precede the reboot line")


if __name__ == "__main__":
    unittest.main()
