"""Offline tests for the block-device orchestration helpers in `openo4.ops`.

The safety-critical contract: a sanctioned write brackets the raw write with
`blockdev --setrw`/`--setro`, always restores read-only (even on failure), and
reads the partition back and hash-compares before reporting success. No device,
no USB, no debugfs — the transport is an in-memory fake (see `_fakes.py`).
"""

from __future__ import annotations

import unittest
from unittest import mock

from openo4 import duml, ops
from tests._fakes import BlockFakeTransport, VENDOR_NODE


class WriteImageVerifiedTests(unittest.TestCase):
    def test_brackets_the_write_setrw_before_setro_and_restores_ro(self):
        data = b"\xab" * 4096
        t = BlockFakeTransport(block=b"\x00" * 4096)
        sha = ops.write_image_verified(t, VENDOR_NODE, data)

        self.assertEqual(sha, ops.sha256(data))
        self.assertEqual(bytes(t.block), data)              # the write landed
        self.assertEqual(t.write_calls, [(VENDOR_NODE, data)])
        self.assertFalse(t.ro_at_write, "the write must happen while the device is RW")
        self.assertTrue(t.ro, "the device must be left read-only after the write")

        # One interleaved event stream proves the full order in a single list:
        # setrw -> write -> setro -> readback.
        def first(tag):
            return next(i for i, e in enumerate(t.events) if tag in e)
        self.assertLess(first("--setrw"), first("write_partition"))
        self.assertLess(first("write_partition"), first("--setro"))
        self.assertLess(first("--setro"), first("read_partition"))
        self.assertEqual(t.read_calls, [(VENDOR_NODE, len(data))])

    def test_a_setrw_that_does_not_take_aborts_before_writing(self):
        t = BlockFakeTransport(block=b"\x00" * 512)
        t.setrw_wedged = True               # --setrw is issued but the flag stays RO
        with self.assertRaises(duml.TransportError) as cm:
            ops.write_image_verified(t, VENDOR_NODE, b"\x11" * 512)
        self.assertIn("did not take", str(cm.exception))
        self.assertEqual(t.write_calls, [], "must not write when the device is still RO")

    def test_restores_setro_even_when_the_write_raises(self):
        t = BlockFakeTransport(block=b"\x00" * 512)
        t.fail_write = duml.TransportError("stream broke mid-write")
        with self.assertRaises(duml.TransportError):
            ops.write_image_verified(t, VENDOR_NODE, b"\x11" * 512)
        self.assertTrue(t.ro, "a failed write must still leave the device read-only")
        self.assertTrue(any("--setro" in c for c in t.commands))

    def test_readback_mismatch_raises_transport_error(self):
        t = BlockFakeTransport(block=b"\x00" * 1024)
        t.corrupt_write = True              # readback will differ from what we wrote
        with self.assertRaises(duml.TransportError) as cm:
            ops.write_image_verified(t, VENDOR_NODE, b"\x22" * 1024)
        self.assertIn("VERIFY FAILED", str(cm.exception))
        self.assertTrue(t.ro, "a verify failure must leave the device read-only")

    def test_setro_failure_after_a_good_write_is_surfaced_not_swallowed(self):
        # The write lands, but restoring the RO flag fails. The device is left
        # WRITABLE, so the function must raise — not silently return "verified".
        data = b"\x33" * 512
        t = BlockFakeTransport(block=b"\x00" * 512)
        t.raise_on = "blockdev --setro"     # restoring read-only fails
        with self.assertRaises(duml.TransportError) as cm:
            ops.write_image_verified(t, VENDOR_NODE, data)
        self.assertIn("WRITABLE", str(cm.exception))
        self.assertEqual(bytes(t.block), data, "the write itself landed")
        self.assertEqual(t.read_calls, [],
                         "must not report a verified readback when RO could not be restored")


class RequireRecognizedTests(unittest.TestCase):
    def test_returns_identity_for_a_recognized_unit(self):
        t = BlockFakeTransport()
        ident = ops.require_recognized(t)
        self.assertEqual(ident.product, "e3t_za530")
        self.assertEqual(ident.firmware, "01.00.04.00")
        self.assertEqual(ident.vendor_node, VENDOR_NODE)

    def test_refuses_when_the_gate_fails_and_carries_reasons(self):
        t = BlockFakeTransport(answers={"dji.prop.external_version": "09.99.99.99"})
        with self.assertRaises(ops.Refused) as cm:
            ops.require_recognized(t)
        self.assertTrue(cm.exception.reasons)
        self.assertTrue(any("firmware" in r for r in cm.exception.reasons))

    def test_refuses_when_the_vendor_node_cannot_be_resolved(self):
        # Gate-passing identity but an unresolvable slot: exercise the dedicated
        # fail-closed branch for a missing vendor node (patch the gate to []).
        from unittest import mock
        cmdline = BlockFakeTransport().answers["cat /proc/cmdline"].replace(
            "androidboot.slot_suffix=2", "androidboot.slot_suffix=9")
        t = BlockFakeTransport(answers={"cat /proc/cmdline": cmdline})
        with mock.patch.object(ops.device, "gate", return_value=[]):
            with self.assertRaises(ops.Refused) as cm:
                ops.require_recognized(t)
        self.assertTrue(any("vendor node" in r for r in cm.exception.reasons))


class PartitionSizeTests(unittest.TestCase):
    def test_reads_the_size_from_blockdev(self):
        t = BlockFakeTransport(block=b"\x00" * 7777)
        self.assertEqual(ops.partition_size(t, VENDOR_NODE), 7777)

    def test_rejects_non_numeric_size(self):
        t = BlockFakeTransport()
        t.run = lambda cmd, timeout=15.0: "not-a-number"
        with self.assertRaises(duml.TransportError):
            ops.partition_size(t, VENDOR_NODE)

    def test_rejects_non_positive_size(self):
        t = BlockFakeTransport(block=b"")   # getsize64 -> 0
        with self.assertRaises(duml.TransportError):
            ops.partition_size(t, VENDOR_NODE)


if __name__ == "__main__":
    unittest.main()
