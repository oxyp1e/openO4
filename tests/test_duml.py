"""Offline tests for the DUML transport.

No device, no USB, no network: the DUML hop is replaced by a stub and the shell
socket by an emulator that answers the way the unit does (including the toybox
`dd` slice semantics). What is covered is everything that can be wrong on the
host side: framing, the marker protocol, chunked reads, raw writes, and the
injection guard.
"""

from __future__ import annotations

import base64
import os
import re
import socket
import unittest
from unittest import mock

from openo4 import duml

NODE = "/dev/block/mmcblk0p18"


class FakeDuml:
    def __init__(self, product: str = "e3t_za530", serial: str = "SN0000"):
        self.product = product
        self.serial = serial
        self.shells: list[str] = []

    def send_shell(self, cmd: str, wait_ms: int = 2000):
        self.shells.append(cmd)
        return []

    def open(self) -> None:
        pass

    def close(self) -> None:
        pass


class DeviceEmulator:
    """Answers like the unit's shell: output first, then the rc marker."""

    def __init__(self, data: bytes = b"", rc: int = 0):
        self.data = data
        self.rc = rc
        self.proc_tcp = ""
        self.commands: list[str] = []

    def respond(self, script: bytes) -> bytes:
        text = script.decode()
        marker = re.search(r"__O4_([0-9a-f]+)__", text)
        if not marker:
            # A bare command line (e.g. the fire-and-forget teardown) gets no
            # synthesized reply; the real shell just runs it.
            self.commands.append(text.strip())
            return b""
        cmd = text.split("\n__o4rc=$?\n")[0]
        self.commands.append(cmd)
        out = self._dispatch(cmd)
        return out.encode() + f"__O4_{marker.group(1)}__:{self.rc}\n".encode()

    def _dispatch(self, cmd: str) -> str:
        if cmd.startswith("cat /proc/net/tcp"):
            return self.proc_tcp
        m = re.search(r"dd if=(\S+) bs=512 skip=(\d+) count=(\d+)", cmd)
        if m:
            skip, count = int(m.group(2)), int(m.group(3))
            return base64.b64encode(self.data[skip * 512:skip * 512 + count * 512]).decode() + "\n"
        if cmd.startswith("cat /tmp/.o4write"):
            return f"{self.rc}\n"
        if cmd.strip() == "id":
            return "uid=0(root) gid=0(root) context=u:r:dji_services:s0\n"
        return ""


class FakeShellSocket:
    def __init__(self, respond):
        self.respond = respond
        self.pending = b""
        self.sent: list[bytes] = []
        self.closed = False

    def settimeout(self, _t):
        pass

    def sendall(self, data: bytes):
        self.sent.append(data)
        self.pending += self.respond(data)

    def recv(self, n: int):
        if self.closed:
            return b""
        if not self.pending:
            raise socket.timeout()
        out, self.pending = self.pending[:n], self.pending[n:]
        return out

    def close(self):
        self.closed = True

    def shutdown(self, _how):
        pass


class FakeDataSocket:
    def __init__(self):
        self.received = bytearray()
        self.closed = False

    def sendall(self, data):
        self.received += data

    def shutdown(self, _how):
        pass

    def close(self):
        self.closed = True


def make_transport(emu: DeviceEmulator, **kwargs):
    t = duml.RndisDumlTransport(FakeDuml(), **kwargs)
    t._sock = FakeShellSocket(emu.respond)
    return t


class FramingTests(unittest.TestCase):
    def test_crc_seeds(self):
        self.assertEqual(duml._crc8(b""), 0x77)
        self.assertEqual(duml._crc16(b""), 0x3692)

    def test_packet_roundtrip(self):
        payload = bytes([0x01, 0x02, 0x00, 0x02]) + b"id" + b"\x00"
        pkt = duml._packet(duml.DUML_CS, duml.DUML_CID, payload)
        frames, rest = duml._split_frames(pkt)
        self.assertEqual(rest, b"")
        self.assertEqual(len(frames), 1)
        body = duml._body(frames[0])
        self.assertIsNotNone(body)
        self.assertEqual(body[-len(payload):], payload)
        self.assertEqual(body[0], duml.DUML_SENDER)
        self.assertEqual(body[1], duml.DUML_DST)

    def test_split_frames_skips_noise(self):
        pkt = duml._packet(duml.DUML_CS, duml.DUML_CID, b"\x00\x01")
        # noise must not contain 0x55: a stray 0x55 is indistinguishable from a
        # frame start and the parser correctly waits for more bytes.
        frames, rest = duml._split_frames(b"\x00\x11\x22\x33" + pkt)
        self.assertEqual(rest, b"")
        self.assertEqual(frames, [pkt])

    def test_split_frames_keeps_partial_tail(self):
        pkt = duml._packet(duml.DUML_CS, duml.DUML_CID, b"\x00\x01")
        frames, rest = duml._split_frames(pkt[:-3])
        self.assertEqual(frames, [])
        self.assertEqual(rest, pkt[:-3])

    def test_parse_config(self):
        # config(9) + interface(9, num=2, class=0xff) + two endpoints
        cfg = bytes([9, 2, 0, 0, 0, 0, 0, 0, 0])
        iface = bytes([9, 4, 2, 0, 2, 0xFF, 0, 0, 0])
        ep1 = bytes([7, 5, 0x04, 2, 0, 0, 0])
        ep2 = bytes([7, 5, 0x85, 2, 0, 0, 0])
        parsed = duml._parse_config(cfg + iface + ep1 + ep2)
        self.assertEqual(len(parsed), 1)
        inum, cls, eps = parsed[0]
        self.assertEqual((inum, cls), (2, 0xFF))
        self.assertEqual([a for a, _ in eps], [0x04, 0x85])


class RunTests(unittest.TestCase):
    def test_returns_stdout_and_rc(self):
        t = make_transport(DeviceEmulator())
        self.assertEqual(t.run("id"), "uid=0(root) gid=0(root) context=u:r:dji_services:s0")
        self.assertEqual(t.last_rc, 0)

    def test_nonzero_rc_does_not_raise(self):
        t = make_transport(DeviceEmulator(rc=1))
        self.assertEqual(t.run("false"), "")
        self.assertEqual(t.last_rc, 1)

    def test_empty_command_rejected(self):
        t = make_transport(DeviceEmulator())
        with self.assertRaises(duml.TransportError):
            t.run("   ")

    def test_timeout_raises(self):
        t = make_transport(DeviceEmulator())
        t._sock.respond = lambda _b: b""   # device never answers
        with self.assertRaises(duml.TransportError):
            t.run("sleep 1000", timeout=0.2)

    def test_closed_channel_raises(self):
        t = make_transport(DeviceEmulator())
        t._sock.closed = True
        with self.assertRaises(duml.TransportError):
            t.run("id", timeout=1.0)


class ReadTests(unittest.TestCase):
    def test_reads_whole_partition_in_chunks(self):
        data = bytes(range(256)) * 40          # 10240 bytes
        emu = DeviceEmulator(data=data)
        t = make_transport(emu)
        with mock.patch.dict(os.environ, {"O4_READ_CHUNK": "4096"}):
            self.assertEqual(t.read_partition(NODE, len(data)), data)
        self.assertEqual(len(emu.commands), 3)  # 4096 + 4096 + 2048

    def test_short_read_raises(self):
        emu = DeviceEmulator(data=b"\x00" * 1024)
        t = make_transport(emu)
        with self.assertRaises(duml.TransportError):
            t.read_partition(NODE, 4096)

    def test_rejects_implausible_node(self):
        t = make_transport(DeviceEmulator())
        for bad in ("/dev/block/mmcblk0p18; rm -rf /", "relative/path", "/dev/block/$(id)"):
            with self.assertRaises(duml.TransportError):
                t.read_partition(bad, 512)


class WriteTests(unittest.TestCase):
    def _write(self, data: bytes, rc: int = 0):
        emu = DeviceEmulator(rc=rc)
        t = make_transport(emu)
        sock = FakeDataSocket()
        t._open_data_socket = lambda deadline, port=None: sock
        t.write_partition(NODE, data)
        return emu, sock

    def test_streams_raw_bytes_to_dd(self):
        data = b"\x5a" * (3 * 1024 * 1024 + 7)
        emu, sock = self._write(data)
        self.assertEqual(bytes(sock.received), data)
        self.assertTrue(sock.closed)

        spawn = next(c for c in emu.commands if "nc -l -p" in c)
        self.assertIn(f"dd of={NODE}", spawn)
        self.assertIn("bs=1048576", spawn)      # toybox: no bs=1M suffix
        self.assertNotIn("conv=", spawn)        # toybox dd rejects conv=
        self.assertTrue(spawn.rstrip().endswith("&"))

    def test_dd_failure_raises(self):
        with self.assertRaises(duml.TransportError):
            self._write(b"\x00" * 512, rc=1)

    def test_empty_payload_rejected(self):
        t = make_transport(DeviceEmulator())
        with self.assertRaises(duml.TransportError):
            t.write_partition(NODE, b"")


class PortTests(unittest.TestCase):
    """The unit is asked which ports it holds; nothing is assumed."""

    PROC_TCP = (
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt\n"
        "   0: 00000000:2710 00000000:0000 0A 00000000:00000000 00:00000000 0\n"
        "   1: 0100007F:1388 00000000:0000 0A 00000000:00000000 00:00000000 0\n"
    )

    def test_parses_proc_net_tcp(self):
        emu = DeviceEmulator()
        emu.proc_tcp = self.PROC_TCP
        t = make_transport(emu)
        self.assertEqual(t._device_ports_in_use(), {0x2710, 0x1388})

    def test_data_port_skips_ports_the_unit_holds(self):
        emu = DeviceEmulator()
        emu.proc_tcp = self.PROC_TCP        # 10000 (0x2710) is taken
        t = make_transport(emu)
        t.control_port = 10005
        self.assertEqual(t._pick_data_port(), 10001)

    def test_data_port_never_reuses_the_control_port(self):
        t = make_transport(DeviceEmulator())
        t.control_port = 10000
        self.assertEqual(t._pick_data_port(), 10001)

    def test_exhausted_range_is_an_error(self):
        emu = DeviceEmulator()
        emu.proc_tcp = "\n".join(
            f"   0: 00000000:{port:04X} 00000000:0000 0A 0" for port in range(10000, 10008)
        )
        t = make_transport(emu)
        with self.assertRaises(duml.TransportError):
            t._pick_data_port()

    def test_attaches_to_an_existing_listener(self):
        t = make_transport(DeviceEmulator())
        t._sock = None                   # this test drives connection setup itself
        t._net_ready = True
        live = FakeDataSocket()   # anything with close()
        t._try_connect = lambda port, timeout: live if port == duml.LEGACY_ATTACH_PORT else None
        t._probe = lambda: True
        spawned = []
        t._spawn_control_listener = lambda port: spawned.append(port)

        t._ensure_control()

        self.assertIs(t._sock, live)
        self.assertEqual(t.control_port, duml.LEGACY_ATTACH_PORT)
        self.assertEqual(spawned, [])   # attaching never starts a second listener

    def test_ignores_a_non_shell_listener_and_spawns(self):
        t = make_transport(DeviceEmulator())
        t._sock = None                   # this test drives connection setup itself
        t._net_ready = True
        live = FakeDataSocket()   # anything with close()
        t._try_connect = lambda port, timeout: live if port == duml.LEGACY_ATTACH_PORT else None
        probes = iter([False, True])     # 4444 answers but is not our shell
        t._probe = lambda: next(probes)
        spawned = []
        t._spawn_control_listener = lambda port: spawned.append(port)
        t._wait_for_port = lambda port, deadline: live

        t._ensure_control()

        self.assertEqual(spawned, [duml.PORT_BASE])
        self.assertEqual(t.control_port, duml.PORT_BASE)
        self.assertIs(t._sock, live)

    def test_raises_when_no_port_works(self):
        t = make_transport(DeviceEmulator())
        t._sock = None                   # this test drives connection setup itself
        t._net_ready = True
        t._try_connect = lambda port, timeout: None
        t._spawn_control_listener = lambda port: None
        t._wait_for_port = lambda port, deadline: None
        with self.assertRaises(duml.TransportError):
            t._ensure_control()


class TeardownTests(unittest.TestCase):
    """A listener we started must not outlive the process that started it."""

    def test_close_stops_a_listener_it_spawned(self):
        t = make_transport(DeviceEmulator())
        t._owns_listener = True
        t.control_port = 10000
        sock = t._sock
        t.close()
        self.assertEqual(len(sock.sent), 1)
        line = sock.sent[0].decode()
        self.assertIn("pkill -f 'nc -l -p 10000'", line)
        self.assertTrue(sock.closed)

    def test_teardown_targets_the_tag_that_spawning_created(self):
        """Whatever close() kills must be what spawn created.

        Killing the `nc` alone leaves the `while true` loop, which respawns it one
        second later — a listener that outlives the run it belonged to. So the
        spawner writes a tag into the loop's argv and close() kills that first.
        """
        t = make_transport(DeviceEmulator())
        t._spawn_control_listener(10007)
        spawned = t.duml.shells[-1]
        tag = f"{duml.CONTROL_TAG}10007"
        self.assertIn(tag, spawned)
        self.assertIn("-e /system/bin/sh", spawned)

        t._owns_listener = True
        t.control_port = 10007
        sock = t._sock
        t.close()
        killed = sock.sent[0].decode()
        self.assertIn(f"pkill -f '{tag}'", killed)
        self.assertLess(killed.index(tag), killed.index("nc -l -p 10007"),
                        "the loop must be killed before its child, or the child returns")

    def test_close_leaves_an_attached_listener_alone(self):
        t = make_transport(DeviceEmulator())
        t._owns_listener = False
        t.control_port = 4444
        sock = t._sock
        t.close()
        self.assertEqual(sock.sent, [])   # not ours to kill
        self.assertTrue(sock.closed)

    def test_write_drops_a_lingering_data_listener(self):
        emu = DeviceEmulator()
        t = make_transport(emu)
        t._open_data_socket = lambda deadline, port=None: FakeDataSocket()
        t.write_partition(NODE, b"\x00" * 512)
        cleanup = emu.commands[-1]
        self.assertIn("pkill -f 'nc -l -p", cleanup)
        self.assertIn("rm -f /tmp/.o4write.", cleanup)


class IdentityTests(unittest.TestCase):
    def test_identity_comes_from_usb_hop(self):
        d = FakeDuml(product="e3t_za530", serial="SN0000")
        t = duml.RndisDumlTransport(d)
        self.assertEqual(t.usb_product(), "e3t_za530")
        self.assertEqual(t.usb_serial(), "SN0000")


class OpenTransportGateTests(unittest.TestCase):
    def test_refuses_non_root_shell(self):
        emu = DeviceEmulator()
        emu._dispatch = lambda cmd: "uid=2000(shell)\n" if cmd.strip() == "id" else ""
        t = make_transport(emu)
        with mock.patch.object(duml, "DumlUsb") as fake_cls, \
             mock.patch.object(duml, "RndisDumlTransport", return_value=t):
            fake_cls.return_value = FakeDuml()
            with self.assertRaises(duml.TransportError):
                duml.open_transport()


if __name__ == "__main__":
    unittest.main()
