# Transport (`openo4/duml.py`)

`openo4/duml.py` is the only module that touches the device. Everything else — gating, backup,
restore, build, install — is written against the `Transport` contract and does not know how the
channel works. The abstract class and its docstrings are unchanged; this document covers the
implementation behind `open_transport()`.

## Two hops

```
host                         unit
────                         ────
pyusb  ── bulk 0x04/0x85 ──► DUML (cmd_set 0x19 / cmd_id 0x31)
                               └─ runs one shell string, uid 0, ≤255 bytes
                                  └─ starts: sh -c 'while true; do busybox nc -l -p PORT
                                                     -e /system/bin/sh; sleep 1; done' o4ctl-PORT
TCP    ── 192.168.42.2:PORT ─► that shell  (uid 0, u:r:dji_services:s0)
```

`PORT` is discovered, not fixed — see [Ports](#ports). The loop and its `o4ctl-PORT` tag exist so the
listener can be stopped again — see [Teardown](#teardown).

The DUML hop is used **only** to (re)spawn the listener. Its command limit and hex-encoded ack
replies make it useless for bulk data. All commands and all partition I/O go over the TCP shell.

`run()` is request/response on that shell: send the command, then
`printf '__O4_<nonce>__:%s\n' "$?"`, and read until the nonce comes back. A fresh nonce per call
means a timed-out command cannot be mistaken for the next one's output.

## Partition I/O

| Direction | Mechanism | Why |
|---|---|---|
| `write_partition` | one-shot `busybox nc -l -p <port> \| dd of=<node> bs=1048576`; raw bytes in, `dd` exit status to a sentinel file | binary never crosses the shell; a failed write raises instead of silently short-writing |
| `read_partition` | `dd if=<node> bs=512 skip=K count=C \| /system/bin/base64`, chunked, decoded host-side | ASCII-safe on the wire, bounded memory, byte count validated against `size` |

Both are **primitives**. The module does no gating: the caller owns `blockdev --setrw/--setro`,
the read-back verification, and the fail-closed refusal on unrecognized units.

Device quirks encoded here, each of which cost a session to find:

- toybox `dd` rejects `conv=` and the `bs=1M` suffix → `bs=1048576`.
- binary through `nc -e sh` loses data on this build → the raw channel above.
- a pre-existing root listener on the control port is normal → attach, don't compete.

## Ports

Nothing is hard-coded to a port that might be busy. Discovery happens at runtime:

1. **4444 is attach-only.** A leftover listener there is normal (`spawn_o4` leaves one
   behind, and `--stop` needs privileges we may not have). openO4 reuses it if the port
   answers *and* the peer passes a probe round trip; it never spawns there, so it cannot
   compete with `spawn_o4`.
2. **Everything we start comes from `10000-10007`** — below the kernel's ephemeral range
   (`32768-60999`), and clear of the ports this unit is known to hold: `5037` (adbd's
   smartsocket) and `5555` (`service.adb.tcp.port`, set by `init.e3t.usb.rc`).
3. **Free is a fact, not a guess.** Once a shell exists, the unit is asked directly via
   `/proc/net/tcp` + `/proc/net/tcp6`, so a write never lands on a port something else
   already holds. For the first listener, which by definition has no shell to ask, each
   candidate is spawned and then probe-tested; a candidate that answers but is not a shell
   is discarded and the next one is tried.

A wrong-port failure is therefore loud (`could not open a uid-0 shell over DUML; 4444:
answered but is not a shell; 10000: listener never accepted; …`) rather than a silent
attach to some other service.

## Teardown

`close()` stops the listener **it** started and leaves alone any listener it merely
attached to (a `spawn_o4` session, or a port pinned with `O4_CONTROL_PORT`).

That sounds like one `pkill` and is not, because of how the listener is spawned:

```sh
sh -c 'while true; do busybox nc -l -p PORT -e /system/bin/sh; sleep 1; done' o4ctl-PORT
```

Killing the `nc` alone achieves nothing — the loop wakes up one second later and starts a
new one, so the listener *appears* to survive its own teardown. The loop must be killed
first, which is what the trailing `o4ctl-PORT` tag is for: `sh -c '<script>' TAG` puts the
tag in the loop's argv, so `pkill -f o4ctl-PORT` finds exactly that loop. Both `pkill`
flavours (toybox, busybox) are tried, because which one a build ships is not knowable
offline.

Verified live: after a spawned run, the loop process is gone and its port is free.

Two related gotchas, both measured on the bench unit:

- **Killing the `nc` is the failure mode you get if you skip the tag.** The stale listener
  from an earlier session behaved exactly this way.
- **`adb shell` cannot see these processes.** The shell lives in `u:r:dji_services:s0`, so
  `/proc/<pid>/cmdline` reads are denied and `ps` shows no `nc -l` at all. Verify teardown
  from the DUML channel or via `/proc/net/tcp` (the port must disappear), not from ADB.

`tools/stop_listener.py` does the same job for leftovers that predate teardown (it lists
first, kills only with `--yes`, and kills the loop before the child).

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `O4_UNIT_SERIAL` | any DJI unit | pin the unit by iSerial when several are attached |
| `O4_UNIT_IP` | `192.168.42.2` | unit address on the RNDIS link |
| `O4_CONTROL_PORT` | auto | pin the shell port; disables discovery |
| `O4_DATA_PORT` | auto | pin the raw write port; disables discovery |
| `O4_PORT_BASE` | `10000` | first port of the discovery range |
| `O4_PORT_COUNT` | `8` | how many ports to try from `O4_PORT_BASE` |
| `O4_PROBE_TIMEOUT` | `5` | seconds allowed for the "is this really our shell" round trip |
| `O4_SKIP_RNDIS_SETUP` | unset | don't try to add `192.168.42.1/24` on the host |
| `O4_READ_CHUNK` | `262144` | read chunk size (rounded down to a multiple of 512) |
| `O4_READ_TIMEOUT` | `60` | per-chunk read timeout, seconds |
| `O4_WRITE_TIMEOUT` | `300` | whole-partition write timeout, seconds |

## Host requirements

- **Linux** with pyusb and permission on the DJI USB device.
- The unit's RNDIS interface needs `192.168.42.1/24`. `_ensure_network()` adds it when it is
  missing, which needs `CAP_NET_ADMIN`; if that fails, the error prints the exact `ip` commands to
  run as root. Set `O4_SKIP_RNDIS_SETUP=1` to manage the address yourself.
- macOS/Windows: the RNDIS step is not implemented, so `open_transport()` will fail with a clear
  message unless the host already routes to the unit.

## Verified vs assumed

**Verified live** — 2026-12-16, bench unit `O4-9BTKN5N00100Y8`, firmware `01.00.04.00`, composite
`2ca3:0020`, via `tools/smoke_transport.py`:

- USB discovery of the DUML bulk interface (`0x04`/`0x85`, unbound and claimable), the handshake,
  and a `run()` round trip: `uid=0(root) gid=0(root) context=u:r:dji_services:s0`.
- Listener spawn on port 10000 (first candidate was free) and the probe gate that trusts it.
- `read_partition()` of the first 4 KiB of `/dev/block/mmcblk0p18`:
  `4fe62b5c17b8fa95aa7f6e0af55f85ebdc00cba8972b060fa1821a3336dc0eb2` — **identical** to the same
  range read through `adb-safe`, i.e. two independent channels returned the same bytes.
- No write occurred: block-layer RO flag still `1`, and `write_partition()` was never called.
- Teardown: after a spawned run, the listener loop (`sh -c 'while true; …' o4ctl-10000`) and
  its port are both gone — confirmed from a second channel (`/proc/net/tcp` and `/proc/<pid>`).

**Also verified live — 2026-12-16, openO4 `backup`/`restore` round-trip (idempotent, zero net change):**

- A full **64 MiB `read_partition`** of `/dev/block/mmcblk0p18` → sha `af2c0cd5…` (matches the
  installed persistence image, and the host-side file byte-for-byte).
- The **`busybox nc -l -p <port> | dd of=<node>` write composition**: `restore` wrote all 64 MiB
  back and `ops.write_image_verified` read it back — hash matched. The recovery write path works
  end to end; the `nc > <node>` fallback was not needed.

**Still assumed:**
- The `0x001f` (ADB) composite path: the live test ran in `0x0020`. Both layouts symlink `ffs.bulk`
  at `f3`, so the endpoints should be unchanged, but that is inference from the stock rc, not
  measurement.
- The ephemeral range being `32768-60999`. If a firmware narrowed it, the discovery range would
  merely be conservative. One live read settles it:
  `cat /proc/sys/net/ipv4/ip_local_port_range`.

## Tests

Offline, no device, no USB, no network — the DUML hop is a stub and the shell socket is an
emulator that answers like the unit (including toybox `dd` slice semantics):

```sh
python3 -m unittest discover -s tests -t . -v
```

Live, read-only smoke (needs the unit, pyusb access, and the host RNDIS address):

```sh
python3 tools/smoke_transport.py                                # proves discovery + shell + read
python3 tools/smoke_transport.py --expect-image vendor.img      # also compares the bytes
```

## Consumers

`openo4 detect` and `openo4 status` are the first real consumers: both go through `open_transport()`
and `run()`, and both were exercised live. See [`detect-status.md`](detect-status.md) for what they
check and what a refusal means.
