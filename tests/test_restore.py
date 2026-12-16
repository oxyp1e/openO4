"""Offline tests for `openo4.restore` — write a known-good image back to the unit.

Refuse an unrecognized unit, refuse a size mismatch, refuse an image that fails
the structural gate, and otherwise write via `ops.write_image_verified` (which
brackets RO and reads back). `build.structural_gate` needs debugfs, so it is
monkeypatched to keep the test offline.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from openo4 import build, device, duml, ops, restore
from tests._fakes import BlockFakeTransport, VENDOR_NODE


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.img = os.path.join(self.tmp, "stock.img")
        # Offline guard: a regression that forgets to patch structural_gate must
        # fail loudly here rather than shelling out to the real debugfs.
        guard = mock.patch.object(build.subprocess, "run",
                                  side_effect=AssertionError("debugfs/subprocess hit in an offline test"))
        guard.start()
        self.addCleanup(guard.stop)

    def _write_image(self, data: bytes) -> str:
        with open(self.img, "wb") as f:
            f.write(data)
        return self.img

    def _write_meta(self, meta) -> None:
        """Write a sidecar `<image>.meta.json`. `meta` is a dict (JSON) or raw str."""
        with open(self.img + ".meta.json", "w") as f:
            f.write(meta if isinstance(meta, str) else json.dumps(meta))

    # The default bench unit: slot "2", USB product "O4-BENCHUNIT".
    MATCHING_META = {"slot": "2",
                     "usb_product_masked": device.mask_product("O4-BENCHUNIT")}

    def test_refuses_an_unrecognized_unit(self):
        t = BlockFakeTransport(block=b"\x00" * 1024,
                               answers={"dji.prop.external_version": "09.99.99.99"})
        self._write_image(b"\x00" * 1024)
        with self.assertRaises(ops.Refused):
            restore.run_restore(t, self.img)
        self.assertEqual(t.write_calls, [])

    def test_refuses_a_size_mismatch(self):
        t = BlockFakeTransport(block=b"\x00" * 1024)
        self._write_image(b"\x00" * 1000)      # 1000 != 1024
        with self.assertRaises(duml.TransportError) as cm:
            restore.run_restore(t, self.img)
        self.assertIn("refusing to write a mismatched image", str(cm.exception))
        self.assertEqual(t.write_calls, [])

    def test_refuses_an_image_that_fails_the_structural_gate(self):
        t = BlockFakeTransport(block=b"\x00" * 1024)
        self._write_image(b"\x00" * 1024)
        with mock.patch.object(build, "structural_gate",
                               side_effect=build.BuildError("missing anchors")):
            with self.assertRaises(duml.TransportError) as cm:
                restore.run_restore(t, self.img)
        self.assertIn("does not look like a vendor partition", str(cm.exception))
        self.assertEqual(t.write_calls, [])

    def test_writes_the_file_bytes_when_everything_checks_out(self):
        data = b"\x5a" * 2048
        t = BlockFakeTransport(block=b"\x00" * 2048)
        self._write_image(data)
        with mock.patch.object(build, "structural_gate", return_value=None) as gate:
            result = restore.run_restore(t, self.img)

        gate.assert_called_once_with(self.img)
        self.assertEqual(t.write_calls, [(VENDOR_NODE, data)])
        self.assertEqual(bytes(t.block), data)
        self.assertEqual(result.node, VENDOR_NODE)
        self.assertEqual(result.size, 2048)
        self.assertEqual(result.sha256, ops.sha256(data))
        self.assertTrue(t.ro, "restore must leave the device read-only")

    def test_refuses_a_missing_image(self):
        t = BlockFakeTransport(block=b"\x00" * 16)
        with self.assertRaises(duml.TransportError) as cm:
            restore.run_restore(t, os.path.join(self.tmp, "nope.img"))
        self.assertIn("image not found", str(cm.exception))

    # --- sidecar meta cross-check (refuse an image from another unit/slot) -----
    def test_refuses_an_image_whose_meta_slot_differs(self):
        data = b"\x5a" * 1024
        t = BlockFakeTransport(block=b"\x00" * 1024)
        self._write_image(data)
        self._write_meta({"slot": "1",
                          "usb_product_masked": self.MATCHING_META["usb_product_masked"]})
        with mock.patch.object(build, "structural_gate", return_value=None):
            with self.assertRaises(ops.Refused) as cm:
                restore.run_restore(t, self.img)
        self.assertTrue(any("slot" in r for r in cm.exception.reasons))
        self.assertEqual(t.write_calls, [])

    def test_refuses_an_image_whose_meta_usb_product_differs(self):
        data = b"\x5a" * 1024
        t = BlockFakeTransport(block=b"\x00" * 1024)
        self._write_image(data)
        self._write_meta({"slot": "2", "usb_product_masked": "O4-…ZZ"})
        with mock.patch.object(build, "structural_gate", return_value=None):
            with self.assertRaises(ops.Refused) as cm:
                restore.run_restore(t, self.img)
        self.assertTrue(any("USB product" in r for r in cm.exception.reasons))
        self.assertEqual(t.write_calls, [])

    def test_a_matching_meta_proceeds(self):
        data = b"\x5a" * 1024
        t = BlockFakeTransport(block=b"\x00" * 1024)
        self._write_image(data)
        self._write_meta(self.MATCHING_META)
        with mock.patch.object(build, "structural_gate", return_value=None):
            result = restore.run_restore(t, self.img)
        self.assertEqual(t.write_calls, [(VENDOR_NODE, data)])
        self.assertEqual(result.sha256, ops.sha256(data))

    def test_no_meta_file_proceeds(self):
        # Images predating the sidecar must still restore — absence is not an error.
        data = b"\x5a" * 1024
        t = BlockFakeTransport(block=b"\x00" * 1024)
        self._write_image(data)
        self.assertFalse(os.path.exists(self.img + ".meta.json"))
        with mock.patch.object(build, "structural_gate", return_value=None):
            result = restore.run_restore(t, self.img)
        self.assertEqual(t.write_calls, [(VENDOR_NODE, data)])
        self.assertEqual(result.sha256, ops.sha256(data))

    def test_a_malformed_meta_is_a_clear_error_not_a_crash(self):
        data = b"\x5a" * 1024
        t = BlockFakeTransport(block=b"\x00" * 1024)
        self._write_image(data)
        self._write_meta("{ this is not json")
        with mock.patch.object(build, "structural_gate", return_value=None):
            with self.assertRaises(duml.TransportError) as cm:
                restore.run_restore(t, self.img)
        self.assertIn("meta", str(cm.exception))
        self.assertEqual(t.write_calls, [])


if __name__ == "__main__":
    unittest.main()
