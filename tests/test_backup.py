"""Offline tests for `openo4.backup` — dump + verify the stock vendor partition.

Strict by design: refuse an unrecognized unit, refuse to clobber an existing
file, read the whole partition (a short read is fatal), and write a sidecar
`.meta.json` whose USB ids are masked. No device, no debugfs.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

from openo4 import backup, device, duml, ops
from tests._fakes import BlockFakeTransport, VENDOR_NODE

SERIAL = "123456789ABCDEF"
PRODUCT = "O4-BENCHUNIT"


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.out = os.path.join(self.tmp, "vendor.img")

    def _transport(self, **kw):
        return BlockFakeTransport(block=b"\xcd" * 2048, serial=SERIAL,
                                  product=PRODUCT, **kw)

    def test_refuses_an_unrecognized_unit(self):
        t = self._transport(answers={"ro.product.device": "e3t_za999"})
        with self.assertRaises(ops.Refused):
            backup.run_backup(t, self.out)
        self.assertFalse(os.path.exists(self.out))

    def test_refuses_to_overwrite_an_existing_file(self):
        with open(self.out, "wb") as f:
            f.write(b"existing")
        t = self._transport()
        with self.assertRaises(duml.TransportError) as cm:
            backup.run_backup(t, self.out)
        self.assertIn("overwrite", str(cm.exception))
        with open(self.out, "rb") as f:
            self.assertEqual(f.read(), b"existing")             # untouched

    def test_writes_image_and_masked_meta(self):
        t = self._transport()
        result = backup.run_backup(t, self.out)

        with open(self.out, "rb") as f:
            self.assertEqual(f.read(), b"\xcd" * 2048)
        self.assertEqual(result.node, VENDOR_NODE)
        self.assertEqual(result.size, 2048)
        self.assertEqual(result.sha256, ops.sha256(b"\xcd" * 2048))

        with open(result.meta_path) as f:
            meta_text = f.read()
        meta = json.loads(meta_text)
        self.assertEqual(meta["usb_serial_masked"], device.mask_serial(SERIAL))
        self.assertEqual(meta["usb_product_masked"], device.mask_product(PRODUCT))
        # The full id must never be written to the sidecar.
        self.assertNotIn(SERIAL, meta_text)
        self.assertNotIn(PRODUCT, meta_text)
        self.assertEqual(meta["slot"], "2")
        self.assertEqual(meta["sha256"], result.sha256)

    def test_a_short_read_is_fatal(self):
        t = self._transport()
        t.short_read = 2047                 # one byte shy of the partition size
        with self.assertRaises(duml.TransportError) as cm:
            backup.run_backup(t, self.out)
        self.assertIn("short backup", str(cm.exception))
        # The partial read must not be promoted to a real backup file.
        self.assertFalse(os.path.exists(self.out))


if __name__ == "__main__":
    unittest.main()
