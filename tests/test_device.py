"""Offline tests for the read-only identity/state probing behind `detect` and `status`.

No device, no USB, no network: the transport is a stub that answers the exact
commands `device.py` issues, and raises if a probe ever tries to read or write a
partition — those commands must stay read-only by construction, not by promise.
"""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from openo4 import cli, device

CMDLINE = (
    "console=ttyMSM0,115200n8 androidboot.slot_suffix=2 androidboot.veritymode=enforcing "
    "androidboot.verity=1 production_sn=O4-BENCHUNIT"
)
MOUNTS = (
    "/dev/block/dm-0 /system ext4 ro,seclabel,relatime 0 0\n"
    "/dev/block/mmcblk0p18 /vendor ext4 ro,seclabel,relatime 0 0\n"
    "tmpfs /dev tmpfs rw,seclabel,nosuid 0 0\n"
)


class FakeTransport:
    """Answers by command fragment; anything unlisted returns empty output."""

    def __init__(self, answers: dict[str, str] | None = None,
                 product: str = "O4-BENCHUNIT", serial: str = "123456789ABCDEF"):
        self.answers = {
            "cat /proc/cmdline": CMDLINE,
            "cat /proc/mounts": MOUNTS,
            "ro.product.device": "e3t_za530",
            "dji.prop.external_version": "01.00.04.00",
            "sys.usb.config": "rndis,mass_storage,bulk,acm,adb",
            "service.adb.root": "1",
            "service.adb.tcp.port": "5555",
            "getenforce": "Enforcing",
            "/ro": "1",
            "getprop": "",
        }
        self.answers.update(answers or {})
        self.product = product
        self.serial = serial
        self.commands: list[str] = []
        self.last_rc = 0
        self.closed = False

    def usb_product(self) -> str:
        return self.product

    def usb_serial(self) -> str:
        return self.serial

    def run(self, cmd: str, timeout: float = 30.0) -> str:
        self.commands.append(cmd)
        for fragment, answer in self.answers.items():
            if fragment in cmd:
                return answer
        return ""

    def read_partition(self, node: str, size: int) -> bytes:
        raise AssertionError(f"read-only command must not read partitions ({node})")

    def write_partition(self, node: str, data: bytes) -> None:
        raise AssertionError(f"read-only command must not write partitions ({node})")

    def close(self) -> None:
        self.closed = True


def bench_identity(**overrides) -> device.Identity:
    ident = device.read_identity(FakeTransport())
    for key, value in overrides.items():
        setattr(ident, key, value)
    return ident


class ParsingTests(unittest.TestCase):
    def test_cmdline_map_splits_on_first_equals_only(self):
        parsed = device.cmdline_map("a=1 b=x=y novalue c=")
        self.assertEqual(parsed, {"a": "1", "b": "x=y", "c": ""})

    def test_mounts_map_keeps_only_the_mounts_we_reason_about(self):
        mounts = device.mounts_map(MOUNTS)
        self.assertEqual(set(mounts), {"/system", "/vendor"})
        source, fstype, options = mounts["/vendor"]
        self.assertEqual((source, fstype), ("/dev/block/mmcblk0p18", "ext4"))
        self.assertIn("ro", options)

    def test_vendor_node_follows_the_active_slot(self):
        self.assertEqual(device.VENDOR_NODE_BY_SLOT["1"], "/dev/block/mmcblk0p17")
        self.assertEqual(bench_identity(slot="1").vendor_node, "/dev/block/mmcblk0p17")
        self.assertEqual(bench_identity(slot="9").vendor_node, "")


class GateTests(unittest.TestCase):
    def test_bench_unit_passes(self):
        self.assertEqual(device.gate(bench_identity()), [])

    def test_refuses_a_different_product(self):
        why = device.gate(bench_identity(product="e3t_za531"))
        self.assertEqual(len(why), 1)
        self.assertIn("product", why[0])

    def test_refuses_an_untested_firmware(self):
        why = device.gate(bench_identity(firmware="01.00.0500"))
        self.assertEqual(len(why), 1)
        self.assertIn("firmware", why[0])

    def test_refuses_when_vendor_comes_from_the_other_slot(self):
        why = device.gate(bench_identity(slot="1"))   # slot 1 but mounted from p18
        self.assertEqual(len(why), 1)
        self.assertIn("slot 1", why[0])

    def test_refuses_when_system_is_not_device_mapper_backed(self):
        why = device.gate(bench_identity(system_source="/dev/block/mmcblk0p15"))
        self.assertEqual(len(why), 1)
        self.assertIn("device-mapper", why[0])

    def test_refuses_when_system_is_not_read_only(self):
        why = device.gate(bench_identity(system_options={"rw", "seclabel"}))
        self.assertEqual(len(why), 1)
        self.assertIn("read-only", why[0])

    def test_refuses_when_verity_is_not_enforcing(self):
        why = device.gate(bench_identity(veritymode="warning", verity="0"))
        self.assertEqual(len(why), 2)

    def test_reports_every_reason_at_once(self):
        why = device.gate(bench_identity(product="x", firmware="y", slot="3"))
        self.assertEqual(len(why), 3)


class StateTests(unittest.TestCase):
    def test_detects_persistence_from_both_halves(self):
        t = FakeTransport({"grep -c": "1", "[ -f /vendor/bin/usb_adb_boot.sh ]": "1"})
        state = device.read_state(t, bench_identity())
        self.assertTrue(state.persistence_installed)

    def test_a_script_without_the_init_stanza_is_not_installed(self):
        t = FakeTransport({"grep -c": "0", "[ -f /vendor/bin/usb_adb_boot.sh ]": "1"})
        state = device.read_state(t, bench_identity())
        self.assertFalse(state.stanza_present)
        self.assertFalse(state.persistence_installed)

    def test_reports_the_vendor_ro_flag_for_the_active_slot(self):
        t = FakeTransport()
        state = device.read_state(t, bench_identity())
        self.assertEqual(state.vendor_ro_flag, "1")
        self.assertTrue(any("/sys/block/mmcblk0/mmcblk0p18/ro" in c for c in t.commands))

    def test_selinux_falls_back_when_getenforce_is_denied(self):
        t = FakeTransport({"getenforce": ""})
        state = device.read_state(t, bench_identity())
        self.assertEqual(cli._selinux_word(state.selinux), "unknown (no answer)")


class CliTests(unittest.TestCase):
    def _run(self, argv, transport):
        with mock.patch.object(cli.duml, "open_transport", return_value=transport):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_detect_recognises_the_bench_unit(self):
        t = FakeTransport()
        code, out, err = self._run(["detect"], t)
        self.assertEqual(code, 0)
        self.assertIn("RECOGNIZED", out)
        self.assertIn("e3t_za530", out)
        self.assertIn("01.00.04.00", out)
        self.assertEqual(err, "")
        self.assertTrue(t.closed, "the transport must be closed on every path")

    def test_detect_refuses_an_unknown_firmware_without_writing(self):
        t = FakeTransport({"dji.prop.external_version": "09.99.99.99"})
        code, out, err = self._run(["detect"], t)
        self.assertEqual(code, 3)
        self.assertIn("REFUSED", err)
        self.assertIn("09.99.99.99", err)
        self.assertNotIn("RECOGNIZED", out)
        self.assertTrue(t.closed)

    def test_detect_reports_an_unreachable_unit_as_one_line(self):
        with mock.patch.object(cli.duml, "open_transport",
                               side_effect=cli.duml.TransportError("no DUML interface")):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["detect"])
        self.assertEqual(code, 1)
        self.assertIn("cannot reach the unit", err.getvalue())
        self.assertIn("no DUML interface", err.getvalue())

    def test_status_reports_installed_persistence(self):
        t = FakeTransport({"grep -c": "1", "[ -f /vendor/bin/usb_adb_boot.sh ]": "1"})
        code, out, _ = self._run(["status"], t)
        self.assertEqual(code, 0)
        self.assertIn("INSTALLED", out)
        self.assertIn("enforcing", out)
        self.assertIn("ro flag 1", out)

    def test_status_marks_a_permissive_unit_loudly(self):
        t = FakeTransport({"grep -c": "0", "getenforce": "Permissive"})
        code, out, _ = self._run(["status"], t)
        self.assertEqual(code, 0)
        self.assertIn("not installed", out)
        self.assertIn("PERMISSIVE", out)

    def test_status_exit_code_follows_the_gate(self):
        t = FakeTransport({"ro.product.device": "e3t_za999"})
        code, out, _ = self._run(["status"], t)
        self.assertEqual(code, 3)
        self.assertIn("REFUSED", out)

    def test_serial_is_masked(self):
        self.assertEqual(device.mask_serial("123456789ABCDEF"), "1234…EF")
        self.assertEqual(device.mask_serial(""), "(none)")


if __name__ == "__main__":
    unittest.main()
