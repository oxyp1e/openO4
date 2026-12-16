"""DUML transport — concrete implementation for the ZA530 air unit.

The `Transport` contract below is what the rest of openO4 is written against.
This module supplies the implementation, so nothing else in the package needs to
know how the channel works.

Channel model
-------------
Two hops, both opened from one USB session:

  1. **DUML hop** (pyusb; bulk out `0x04`, bulk in `0x85`). Runs a single shell
     string as uid 0. Hard limit: 255 bytes of command, and the reply path is
     hex-encoded acks — fine for firing a command, useless for a 64 MiB image.
     Used only to (re)spawn the listener below.
  2. **Data hop** (TCP over the unit's RNDIS interface, `192.168.42.2`). The DUML
     hop starts `busybox nc -l -p <port> -e /system/bin/sh`, giving a persistent
     uid-0 shell. Every command and all partition I/O happens here.

Which port: 4444 if a listener is already there (attach-only — see
docs/transport.md "Ports"), otherwise the first free port in 10000-10007, where
"free" is checked against the unit's own /proc/net/tcp and the surviving socket
is probe-tested before it is trusted.

`run()` is a request/response protocol on that shell: send the command, then a
`printf` of a per-call random marker carrying `$?`, and read until the marker
comes back. The shell is shared and persistent, so each call uses a fresh nonce.

Partition I/O
-------------
`write_partition()` streams raw bytes into a one-shot `busybox nc | dd of=<node>`
listener — binary never touches the shell line discipline. A sentinel file on
the device reports `dd`'s exit status, so a failed write is an exception rather
than a silent short write.

`read_partition()` runs `dd if=<node> | base64` in bounded chunks over the shell
and decodes host-side. ASCII-only on the wire, bounded memory, and the returned
byte count is validated against `size`.

Both are *primitives*. This module does no gating: the caller owns
`blockdev --setrw/--setro`, the read-back verification, and the fail-closed
refusal on unrecognized units (see SAFETY.md). In particular `write_partition()`
writes whatever it is given to whatever node it is given.

Device quirks baked in here (each one cost a session to find):
  * toybox `dd` rejects `conv=` and the `bs=1M` suffix — use `bs=1048576`.
  * binary through `nc -e sh` loses data on this build — hence the raw channel.
  * a pre-existing root listener on the control port is normal; attaching to it
    is preferred over spawning a competing one.
"""

from __future__ import annotations

import abc
import base64
import os
import re
import secrets
import socket
import subprocess
import sys
import time

__all__ = [
    "TransportError",
    "Transport",
    "DumlUsb",
    "RndisDumlTransport",
    "open_transport",
]

# --- device / wire constants (verified against the bench unit) ----------------

DJI_VID = 0x2CA3
DEFAULT_UNIT_IP = "192.168.42.2"
HOST_CIDR = "192.168.42.1/24"

# Port plan — see docs/transport.md "Ports".
#   4444 is attach-only: spawn_o4 and older sessions leave a listener there, and
#        a stale one is normal, so we reuse it rather than compete.
#   Anything we start ourselves comes from a small range below the kernel's
#        ephemeral range (32768-60999) and well away from the ports this unit is
#        known to hold (5037 adbd smartsocket, 5555 adb tcp).
#   Every port is verified free on the device via /proc/net/tcp before use, and
#   a spawned listener is probe-tested before it is trusted.
LEGACY_ATTACH_PORT = 4444
PORT_BASE = 10000
PORT_COUNT = 8

DUML_OUT_EP = 0x04
DUML_IN_EP = 0x85
DUML_SENDER = 0x0A
DUML_DST = 0x1D          # dji_blackbox log-export handler
DUML_SEQ = 0x9000
DUML_ACK = 0x40
DUML_CS = 0x19
DUML_CID = 0x31
DUML_PREFIX = "foo"      # satisfies the handler's dedup strncmp
DUML_MAX_CMD = 0xFF

BUSYBOX = "/system/xbin/busybox"
BASE64 = "/system/bin/base64"
SH = "/system/bin/sh"
CONTROL_TAG = "o4ctl-"    # argv marker on the spawned listener loop; see _spawn_control_listener
DD_BS = 1048576          # toybox dd: no `bs=1M` suffix

MAX_FRAME = 1100
MAX_RUN_OUTPUT = 64 << 20


class TransportError(RuntimeError):
    pass


class Transport(abc.ABC):
    """A uid-0 device channel. Implement this from your own DUML code."""

    @abc.abstractmethod
    def usb_product(self) -> str:
        """USB iProduct string (e.g. the unit's product id). Read-only."""

    @abc.abstractmethod
    def usb_serial(self) -> str:
        """USB iSerial string. Read-only. (Treat as sensitive; never log/commit.)"""

    @abc.abstractmethod
    def run(self, cmd: str, timeout: float = 30.0) -> str:
        """Run a shell command as uid 0 on the device; return stdout as text.

        Must raise TransportError on transport failure (not on a nonzero exit of
        the remote command — callers decide what a given command's output means).
        """

    @abc.abstractmethod
    def read_partition(self, node: str, size: int) -> bytes:
        """Read exactly `size` bytes from block device `node` (e.g. the active
        vendor partition). Raw/binary-clean. Used by `backup`."""

    @abc.abstractmethod
    def write_partition(self, node: str, data: bytes) -> None:
        """Write `data` to block device `node`, raw/binary-clean. Used by
        `restore`/`install`. openO4 brackets this with `blockdev --setrw/--setro`
        via `run()` and always reads the partition back to verify afterwards."""

    def close(self) -> None:  # optional
        pass


# --- small helpers ------------------------------------------------------------

_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")


def _safe_node(node: str) -> str:
    """Reject anything that is not a plain absolute device path (injection guard)."""
    if not _PATH_RE.match(node):
        raise TransportError(f"refusing implausible device node: {node!r}")
    return node


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw, 0)
    except ValueError as e:
        raise TransportError(f"{name} must be an integer, got {raw!r}") from e


def _env_int_opt(name: str) -> int | None:
    raw = os.environ.get(name)
    if not raw:
        return None
    try:
        return int(raw, 0)
    except ValueError as e:
        raise TransportError(f"{name} must be an integer, got {raw!r}") from e


def _pkill(pattern: str) -> str:
    """`pkill -f PATTERN` for both Android flavours (toybox and busybox).

    Which `pkill` a build exposes is not knowable offline, so try the PATH one and
    the busybox applet; a missing applet writes to /dev/null and changes nothing.
    """
    return (f"pkill -f '{pattern}' 2>/dev/null; "
            f"{BUSYBOX} pkill -f '{pattern}' 2>/dev/null")


# --- DUML framing (CRC-8 header, CRC-16 frame; DJI reflected polynomials) -----

_T8: list[int] | None = None
_T16: list[int] | None = None


def _tables() -> tuple[list[int], list[int]]:
    global _T8, _T16
    if _T8 is None:
        t8, t16 = [], []
        for v in range(256):
            c = v
            for _ in range(8):
                c = (c >> 1) ^ 0x8C if c & 1 else c >> 1
            t8.append(c)
            c = v
            for _ in range(8):
                c = (c >> 1) ^ 0x8408 if c & 1 else c >> 1
            t16.append(c)
        _T8, _T16 = t8, t16
    return _T8, _T16


def _crc8(data: bytes) -> int:
    t8, _ = _tables()
    c = 0x77
    for b in data:
        c = t8[(c ^ b) & 0xFF]
    return c


def _crc16(data: bytes) -> int:
    _, t16 = _tables()
    c = 0x3692
    for b in data:
        c = t16[(c ^ b) & 0xFF] ^ (c >> 8)
    return c & 0xFFFF


def _frame(body: bytes) -> bytes:
    n = len(body) + 6
    hdr = bytes([0x55, n & 0xFF, ((n >> 8) & 3) | 4])
    out = hdr + bytes([_crc8(hdr)]) + body
    c = _crc16(out)
    return out + bytes([c & 0xFF, c >> 8])


def _packet(cs: int, cid: int, payload: bytes, seq: int = DUML_SEQ,
            sender: int = DUML_SENDER, dst: int = DUML_DST, ack: int = DUML_ACK) -> bytes:
    return _frame(bytes([sender, dst, seq & 0xFF, (seq >> 8) & 0xFF, ack, cs, cid]) + payload)


def _split_frames(buf: bytes) -> tuple[list[bytes], bytes]:
    """Split a byte stream into whole DUML frames; return (frames, remainder)."""
    frames: list[bytes] = []
    i, n = 0, len(buf)
    while i < n:
        if buf[i] != 0x55:
            i += 1
            continue
        if n - i < 12:
            break
        whole = (buf[i + 1] | (buf[i + 2] << 8)) & 0x3FF
        if whole < 12 or whole > MAX_FRAME:
            i += 1
            continue
        if n - i < whole:
            break
        frames.append(buf[i:i + whole])
        i += whole
    return frames, buf[i:]


def _body(frame: bytes) -> bytes | None:
    if len(frame) < 11 or frame[0] != 0x55:
        return None
    return frame[4:-2]


def _parse_config(buf: bytes) -> list[tuple[int, int, list[tuple[int, int]]]]:
    """Minimal USB config-descriptor walk -> [(iface_num, iface_class, [(ep, attr)])]."""
    ifaces: list[tuple[int, int, list[tuple[int, int]]]] = []
    cur: list | None = None
    i = 0
    while i + 2 <= len(buf):
        blen, btype = buf[i], buf[i + 1]
        if blen < 2:
            break
        if btype == 4 and i + blen >= 9:                 # INTERFACE
            cur = [buf[i + 2], buf[i + 5], []]
            ifaces.append(cur)  # type: ignore[arg-type]
        elif btype == 5 and i + blen >= 7 and cur is not None:  # ENDPOINT
            cur[2].append((buf[i + 2], buf[i + 3]))
        i += blen
    return ifaces


# --- DUML hop ----------------------------------------------------------------

def _usb_modules():
    try:
        import usb.control  # noqa: F401
        import usb.core
        import usb.util
    except ImportError as e:  # pragma: no cover - depends on host install
        raise TransportError("pyusb is required for the DUML channel (pip install pyusb)") from e
    return usb.core, usb.util, usb.control


class DumlUsb:
    """The USB control hop: fire one shell string, discard the ack detail."""

    def __init__(self, serial: str | None = None):
        self.want_serial = serial
        self.product = ""
        self.serial = ""
        self.id_product = 0
        self.iface = -1
        self.eo, self.ei = DUML_OUT_EP, DUML_IN_EP
        self._dev = None
        self._usb_util = None
        self._buf = b""

    # -- discovery --

    def open(self) -> None:
        usb_core, usb_util, usb_control = _usb_modules()
        target = None
        seen: list[str] = []
        for dev in usb_core.find(find_all=True, idVendor=DJI_VID):
            try:
                raw = usb_control.get_descriptor(dev, 512, 2, 0)
            except Exception:
                continue
            ifaces = _parse_config(bytes(raw))
            for inum, _cls, eps in ifaces:
                addrs = {a for a, _ in eps}
                if DUML_OUT_EP in addrs and DUML_IN_EP in addrs:
                    target = (dev, inum)
                    break
            if target:
                break
            seen.append(
                f"{dev.idVendor:04x}:{getattr(dev, 'idProduct', 0):04x} "
                + "; ".join(f"if{inum}[{','.join(f'0x{a:02x}' for a, _ in eps)}]"
                            for inum, _cls, eps in ifaces)
            )
        if not target:
            detail = ("\n  DJI devices seen: " + "\n  ".join(seen)) if seen else ""
            raise TransportError(
                f"no DJI unit with the DUML bulk interface (0x{DUML_OUT_EP:02x}/"
                f"0x{DUML_IN_EP:02x}) on USB (VID 0x{DJI_VID:04x}){detail}"
            )

        dev, inum = target
        self.product = self._string(dev, "product")
        self.serial = self._string(dev, "serial_number")
        self.id_product = int(getattr(dev, "idProduct", 0) or 0)
        if self.want_serial and self.serial != self.want_serial:
            raise TransportError("attached unit does not match O4_UNIT_SERIAL")

        try:
            if dev.is_kernel_driver_active(inum):
                dev.detach_kernel_driver(inum)
        except Exception:
            pass
        try:
            usb_util.claim_interface(dev, inum)
        except Exception:
            dev.set_configuration(1)
            usb_util.claim_interface(dev, inum)

        self._dev, self._usb_util, self.iface = dev, usb_util, inum
        self._handshake()

    _INDEX_ATTR = {"product": "iProduct", "serial_number": "iSerialNumber"}

    @classmethod
    def _string(cls, dev, attr: str) -> str:
        """Prefer the OS-cached string; fall back to a control read of the descriptor."""
        try:
            val = getattr(dev, attr, None)
            if val:
                return str(val)
        except Exception:
            pass
        try:
            index = int(getattr(dev, cls._INDEX_ATTR.get(attr, ""), 0) or 0)
        except Exception:
            return ""
        if not index:
            return ""
        try:
            import usb.control
            raw = usb.control.get_descriptor(dev, 255, 3, index)
            data = bytes(raw)
            if len(data) >= 2:
                return data[2:2 + data[0] - 2].decode("utf-16-le", errors="replace").rstrip("\x00")
        except Exception:
            pass
        return ""

    # -- wire --

    def _handshake(self) -> None:
        init = (
            bytes([0x2A, 0x1F, 0x10, 0x27, 0x40, 0x00, 0x01]),
            bytes([0x2A, 0x5C, 0x11, 0x27, 0x40, 0x00, 0x51, 0x04]),
            bytes([0x2A, 0x9C, 0x12, 0x27, 0x42, 0x00, 0x32, 0x00]),
            bytes([0x2A, 0x9C, 0x13, 0x27, 0x42, 0x00, 0x32, 0x31, 0x31, 0x00, 0x00, 0x00]),
        )
        for b in init:
            self._dev.write(self.eo, b, timeout=500)
        for i in range(24):
            self._dev.write(self.eo, bytes(
                [0x2A, 0xBC, (0x14 + i) & 0xFF, 0x27, 0x40, 0x00,
                 0x4F, 0x01, 0x00, i, 0x00, 0x00, 0xE8, 0x03, 0x00, 0x00]
            ), timeout=500)
        self._drain(500)

    def _drain(self, ms: int) -> list[bytes]:
        got: list[bytes] = []
        end = time.time() + ms / 1000.0
        while time.time() < end:
            try:
                chunk = bytes(self._dev.read(self.ei, 4096, timeout=60))
            except Exception:
                continue
            self._buf += chunk
            frames, self._buf = _split_frames(self._buf)
            got.extend(frames)
        return got

    def send_shell(self, cmd: str, wait_ms: int = 2000) -> list[tuple[int, bytes]]:
        """Run one shell string as uid 0 over DUML. Returns [(ack, payload)]."""
        body = cmd.encode()
        if not body:
            raise TransportError("empty DUML command")
        if len(body) > DUML_MAX_CMD:
            raise TransportError(f"DUML command too long ({len(body)} > {DUML_MAX_CMD} bytes)")
        payload = bytes([0x01, 0x02, 0x00, len(body)]) + body + b"\x00"
        pkt = _packet(DUML_CS, DUML_CID, payload)

        self._drain(200)
        try:
            self._dev.write(self.eo, pkt, timeout=800)
        except Exception as e:
            raise TransportError(f"DUML write failed: {e}") from e

        replies: list[tuple[int, bytes]] = []
        for fr in self._drain(wait_ms):
            b = _body(fr)
            if b and len(b) >= 7 and b[5] == DUML_CS and b[6] == DUML_CID:
                replies.append((b[4], b[7:]))
        return replies

    def close(self) -> None:
        if self._dev is not None and self._usb_util is not None:
            try:
                self._usb_util.dispose_resources(self._dev)
            except Exception:
                pass
        self._dev = None


# --- data hop ----------------------------------------------------------------

class RndisDumlTransport(Transport):
    """uid-0 shell over the unit's RNDIS interface, spawned via DUML."""

    def __init__(self, duml: DumlUsb, host: str = DEFAULT_UNIT_IP,
                 control_port: int | None = None,
                 data_port: int | None = None,
                 network_setup: bool | None = None):
        self.duml = duml
        self.host = host
        self.control_port = control_port if control_port else _env_int_opt("O4_CONTROL_PORT")
        self._pinned_control = self.control_port
        self.data_port = data_port if data_port else _env_int_opt("O4_DATA_PORT")
        self.network_setup = (os.environ.get("O4_SKIP_RNDIS_SETUP", "") == ""
                              if network_setup is None else network_setup)
        self.last_rc: int | None = None
        self._sock: socket.socket | None = None
        self._net_ready = False
        self._probing = False
        self._owns_listener = False

    # -- contract: identity --

    def usb_product(self) -> str:
        return self.duml.product

    def usb_serial(self) -> str:
        return self.duml.serial

    # -- contract: shell --

    def run(self, cmd: str, timeout: float = 30.0) -> str:
        if not cmd.strip():
            raise TransportError("empty command")
        self._ensure_control()
        self._drain_control()

        nonce = secrets.token_hex(8)
        marker = f"__O4_{nonce}__"
        script = (
            f"{cmd}\n"
            f"__o4rc=$?\n"
            f"printf '{marker}:%s\\n' \"$__o4rc\"\n"
        )
        try:
            self._sock.sendall(script.encode())  # type: ignore[union-attr]
        except OSError as e:
            self._close_control()
            raise TransportError(f"control channel write failed: {e}") from e

        return self._read_until_marker(marker, timeout)

    def _read_until_marker(self, marker: str, timeout: float) -> str:
        needle = (marker + ":").encode()
        buf = b""
        deadline = time.time() + timeout
        while True:
            idx = buf.find(needle)
            if idx >= 0:
                end = buf.find(b"\n", idx)
                if end >= 0:
                    rc_txt = buf[idx + len(needle):end].strip()
                    try:
                        self.last_rc = int(rc_txt)
                    except ValueError:
                        self.last_rc = None
                    out = buf[:idx]
                    return out.decode("utf-8", errors="replace").rstrip("\n")

            remaining = deadline - time.time()
            if remaining <= 0:
                raise TransportError(f"timed out after {timeout:.0f}s waiting for command output")
            if len(buf) > MAX_RUN_OUTPUT:
                raise TransportError("command produced more output than the transport will buffer")

            self._sock.settimeout(min(1.0, remaining))  # type: ignore[union-attr]
            try:
                chunk = self._sock.recv(65536)  # type: ignore[union-attr]
            except socket.timeout:
                continue
            except OSError as e:
                self._close_control()
                raise TransportError(f"control channel read failed: {e}") from e
            if not chunk:
                self._close_control()
                raise TransportError("control channel closed by the unit")
            buf += chunk

    def _drain_control(self) -> None:
        """Drop stale bytes left by an earlier (possibly timed-out) command."""
        if self._sock is None:
            return
        try:
            self._sock.settimeout(0.0)
            while True:
                if not self._sock.recv(65536):
                    break
        except (socket.timeout, OSError):
            pass
        finally:
            try:
                self._sock.settimeout(30.0)
            except OSError:
                pass

    # -- contract: partition I/O --

    def read_partition(self, node: str, size: int) -> bytes:
        node = _safe_node(node)
        if size <= 0:
            raise TransportError(f"read_partition needs a positive size, got {size}")
        chunk = _env_int("O4_READ_CHUNK", 262144)
        # dd `skip` is in 512-byte units, so chunk boundaries must be aligned or
        # the next read would start mid-block and duplicate bytes.
        chunk = max(512, (chunk // 512) * 512)

        out = bytearray()
        while len(out) < size:
            n = min(chunk, size - len(out))
            skip = len(out) // 512
            count = (n + 511) // 512
            cmd = f"dd if={node} bs=512 skip={skip} count={count} 2>/dev/null | {BASE64}"
            text = self.run(cmd, timeout=float(_env_int("O4_READ_TIMEOUT", 60)))
            packed = "".join(text.split())
            try:
                raw = base64.b64decode(packed + "=" * (-len(packed) % 4))
            except Exception as e:
                raise TransportError(f"undecodable read chunk at offset {len(out)}: {e}") from e
            raw = raw[:n]
            if len(raw) < n:
                raise TransportError(
                    f"short read at offset {len(out)}: got {len(raw)} of {n} bytes from {node}"
                )
            out += raw
        return bytes(out)

    def write_partition(self, node: str, data: bytes) -> None:
        node = _safe_node(node)
        if not data:
            raise TransportError("write_partition got no data")
        self._ensure_control()

        rc_file = f"/tmp/.o4write.{secrets.token_hex(4)}"
        port = self.data_port or self._pick_data_port()
        # One-shot raw listener: bytes in, dd to the node, exit status to a file.
        spawn = (
            f"({BUSYBOX} nc -l -p {port} | dd of={node} bs={DD_BS} 2>/dev/null; "
            f"__rc=$?; sync; echo $__rc > {rc_file}) >/dev/null 2>&1 &"
        )
        self.run(f"rm -f {rc_file}")
        self.run(spawn)

        sock = None
        try:
            sock = self._open_data_socket(deadline=time.time() + 15.0, port=port)
            view = memoryview(data)
            for off in range(0, len(view), DD_BS):
                sock.sendall(view[off:off + DD_BS])
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass

            rc = self._await_sentinel(rc_file, timeout=float(_env_int("O4_WRITE_TIMEOUT", 300)))
            if rc != 0:
                raise TransportError(
                    f"dd failed writing {node} (rc={rc}); is the block device still read-only? "
                    f"the caller is expected to run `blockdev --setrw {node}` first"
                )
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            try:
                # A data listener that never accepted a connection would linger,
                # so drop it along with the status file. (No-op after a good write:
                # nc exits as soon as the peer closes.)
                self.run(f"rm -f {rc_file}; {_pkill(f'nc -l -p {port}')}",
                         timeout=10.0)
            except TransportError:
                pass

    def _await_sentinel(self, rc_file: str, timeout: float) -> int:
        deadline = time.time() + timeout
        while time.time() < deadline:
            txt = self.run(f"cat {rc_file} 2>/dev/null", timeout=10.0).strip()
            if txt:
                try:
                    return int(txt.split()[0])
                except ValueError as e:
                    raise TransportError(f"unreadable write status {txt!r}") from e
            time.sleep(0.2)
        raise TransportError(f"write did not complete within {timeout:.0f}s (no status from {rc_file})")

    # -- plumbing --

    def _ensure_control(self) -> None:
        if self._sock is not None or self._probing:
            return
        if not self._net_ready:
            self._ensure_network()
            self._net_ready = True

        tried: list[str] = []

        # 1) Attach to a listener that is already up — a previous openO4 run, or
        #    a spawn_o4 session. A stale listener is normal here; a wrong service
        #    is not, so every candidate is probe-tested before it is trusted.
        for port in self._port_candidates(attach=True):
            sock = self._try_connect(port, timeout=1.5)
            if sock is None:
                continue
            self._sock, self.control_port = sock, port
            if self._probe():
                self._owns_listener = False   # someone else's listener — leave it
                return
            self._close_control()
            self.control_port = None
            tried.append(f"{port}: answered but is not a shell")

        # 2) Spawn our own, one candidate at a time, verifying each.
        for port in self._port_candidates(attach=False):
            try:
                self._spawn_control_listener(port)
            except TransportError as e:
                tried.append(f"{port}: spawn failed ({e})")
                continue
            sock = self._wait_for_port(port, deadline=time.time() + 5.0)
            if sock is None:
                tried.append(f"{port}: listener never accepted")
                continue
            self._sock, self.control_port = sock, port
            if self._probe():
                self._owns_listener = True    # ours — close() stops it again
                return
            self._close_control()
            self.control_port = None
            tried.append(f"{port}: answered but is not a shell")

        raise TransportError("could not open a uid-0 shell over DUML; " + "; ".join(tried))

    def _probe(self) -> bool:
        """Cheap round trip that proves the peer is our shell, not some service."""
        self._probing = True
        try:
            self.run(":", timeout=float(_env_int("O4_PROBE_TIMEOUT", 5)))
            return self.last_rc == 0
        except TransportError:
            return False
        finally:
            self._probing = False

    def _port_candidates(self, attach: bool) -> list[int]:
        if self._pinned_control:
            return [self._pinned_control]
        lo, hi = self._port_range()
        ports = [LEGACY_ATTACH_PORT] if attach else []
        return ports + list(range(lo, hi))

    def _port_range(self) -> tuple[int, int]:
        base = _env_int("O4_PORT_BASE", PORT_BASE)
        count = _env_int("O4_PORT_COUNT", PORT_COUNT)
        if count <= 0 or base <= 0 or base + count > 65535:
            raise TransportError(f"bad port range: base={base} count={count}")
        return base, base + count

    def _device_ports_in_use(self) -> set[int]:
        """Ports the unit currently holds, straight from /proc/net/tcp{,6}."""
        text = self.run("cat /proc/net/tcp /proc/net/tcp6 2>/dev/null", timeout=15.0)
        used: set[int] = set()
        for line in text.splitlines():
            parts = line.split()
            if len(parts) < 4 or ":" not in parts[1]:
                continue
            try:
                used.add(int(parts[1].rsplit(":", 1)[1], 16))
            except ValueError:
                continue
        return used

    def _pick_data_port(self) -> int:
        lo, hi = self._port_range()
        used = self._device_ports_in_use()
        for port in range(lo, hi):
            if port != self.control_port and port not in used:
                return port
        raise TransportError(
            f"no free port in {lo}-{hi - 1} on the unit (in use: "
            f"{sorted(p for p in used if lo <= p < hi)})"
        )

    def _spawn_control_listener(self, port: int) -> None:
        # Two things here are load-bearing:
        #  * `sleep 1` — if the bind fails (the port is held by something else)
        #    the loop would otherwise spin at full CPU on the unit.
        #  * the trailing tag — `sh -c '<loop>' o4ctl-<port>` puts the tag in the
        #    loop's argv, which is how close() finds and stops *this* loop later.
        #    Killing the `nc` alone would be useless: the loop would respawn it
        #    one second later, which is exactly how a listener survives a teardown.
        cmd = (f"{DUML_PREFIX};({SH} -c 'while true; do {BUSYBOX} nc -l -p {port} "
               f"-e {SH}; sleep 1; done' {CONTROL_TAG}{port} 2>/dev/null &)")
        self.duml.send_shell(cmd)

    def _wait_for_port(self, port: int, deadline: float) -> socket.socket | None:
        while time.time() < deadline:
            sock = self._try_connect(port, timeout=1.0)
            if sock is not None:
                return sock
            time.sleep(0.2)
        return None

    def _open_data_socket(self, deadline: float, port: int | None = None) -> socket.socket:
        port = port if port is not None else self.data_port
        if port is None:
            raise TransportError("no data port selected")
        last: Exception | None = None
        while time.time() < deadline:
            sock = self._try_connect(port, timeout=2.0)
            if sock is not None:
                return sock
            last = TransportError(f"nothing listening on {self.host}:{port}")
            time.sleep(0.25)
        raise TransportError(
            f"could not reach the unit shell at {self.host}:{port} ({last}); "
            f"check the RNDIS interface is up and carrying {HOST_CIDR}"
        )

    def _try_connect(self, port: int, timeout: float) -> socket.socket | None:
        try:
            sock = socket.create_connection((self.host, port), timeout=timeout)
        except OSError:
            return None
        sock.settimeout(30.0)
        return sock

    def _ensure_network(self) -> None:
        """Bring up the host-side RNDIS address when it is missing (Linux only)."""
        if not self.network_setup:
            return
        if _host_has_unit_address():
            return
        if not sys.platform.startswith("linux"):
            return
        ifaces = _dji_net_interfaces()
        if not ifaces:
            return
        errors = []
        for ifname in ifaces:
            for argv in (["ip", "addr", "add", HOST_CIDR, "dev", ifname],
                         ["ip", "link", "set", ifname, "up"]):
                try:
                    p = subprocess.run(argv, capture_output=True, text=True, timeout=10)
                except (OSError, subprocess.SubprocessError) as e:
                    errors.append(f"{' '.join(argv)}: {e}")
                    continue
                if p.returncode != 0 and "File exists" not in p.stderr:
                    errors.append(f"{' '.join(argv)}: {p.stderr.strip()}")
        if errors:
            raise TransportError(
                "could not configure the unit's RNDIS interface (needs CAP_NET_ADMIN).\n"
                "run this once as root, then retry:\n  "
                + "\n  ".join(f"ip addr add {HOST_CIDR} dev {i}" for i in ifaces)
                + "\n  " + "\n  ".join(f"ip link set {i} up" for i in ifaces)
                + f"\n(details: {'; '.join(errors[:3])})"
            )

    def _close_control(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None

    def close(self) -> None:
        # Recovery-first tooling should not leave a privileged shell listening on
        # the unit: stop a listener we started. A listener we merely attached to
        # belongs to someone else (a spawn_o4 session, or a previous run) — leave
        # it alone. Fire and forget: the kill takes the connection down, so there
        # is nothing to wait for, only a moment to let the shell read the line.
        if self._owns_listener and self._sock is not None and self.control_port:
            line = (_pkill(f"{CONTROL_TAG}{self.control_port}") + "; "
                    + _pkill(f"nc -l -p {self.control_port}") + "\n")
            try:
                self._sock.sendall(line.encode())
                time.sleep(0.2)
            except OSError:
                pass
        self._close_control()
        self.duml.close()


def _host_has_unit_address() -> bool:
    """True when the host already carries the RNDIS-side address."""
    try:
        p = subprocess.run(["ip", "-o", "-4", "addr", "show"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return p.returncode == 0 and HOST_CIDR.split("/")[0] + "/" in p.stdout


def _dji_net_interfaces() -> list[str]:
    """Network interfaces whose USB parent is a DJI device."""
    import pathlib
    found: list[str] = []
    base = pathlib.Path("/sys/class/net")
    if not base.is_dir():
        return found
    for entry in base.iterdir():
        dev = entry / "device"
        if not dev.exists():
            continue
        node = dev.resolve()
        for _ in range(4):
            vid = node / "idVendor"
            if vid.is_file():
                try:
                    if vid.read_text().strip().lower() == f"{DJI_VID:04x}":
                        found.append(entry.name)
                except OSError:
                    pass
                break
            node = node.parent
    return found


def open_transport() -> Transport:
    """Find the attached unit and return an open, verified uid-0 Transport."""
    duml = DumlUsb(serial=os.environ.get("O4_UNIT_SERIAL") or None)
    duml.open()
    transport = RndisDumlTransport(duml, host=os.environ.get("O4_UNIT_IP", DEFAULT_UNIT_IP))
    try:
        out = transport.run("id", timeout=20.0)
    except TransportError:
        transport.close()
        raise
    if "uid=0" not in out:
        transport.close()
        raise TransportError(f"DUML shell is not uid 0 (got {out.strip()!r})")
    return transport
