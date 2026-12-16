# `detect` and `status` (read-only)

Both commands open the transport, read the unit, print, and close. Neither calls `read_partition()` or
`write_partition()` — the offline test stub raises if they do, so that property is enforced, not promised.

Shared reading lives in `openo4/device.py`; the CLI handlers are printers. Later phases reuse
`read_identity()` / `gate()` / `read_state()` rather than re-deriving the same queries.

```sh
openo4 detect     # identity + fail-closed verdict   → exit 0 recognized, 3 refused, 1 unreachable
openo4 status     # persistence / adb / SELinux / verity → exit 0, or 3 when the gate refuses
```

## What each command asks

The queries mirror the ones the O4 project's own guard (`tools/check-verity-ro`) measured against this
hardware, so the fields and their expected values are measured rather than guessed.

| Field | Query | Expected on the tested unit |
|---|---|---|
| USB identity | pyusb device descriptor | DJI VID `0x2CA3`; product string is the unit name |
| USB serial | descriptor `iSerial` | printed masked (`1234…EF`) — identify, don't leak |
| model | `getprop ro.product.device` | `e3t_za530` |
| firmware | `getprop dji.prop.external_version` | `01.00.04.00` |
| active slot | `/proc/cmdline` → `androidboot.slot_suffix` | `1` or `2` |
| `/system` | `/proc/mounts` | `/dev/block/dm-N`, `ext4`, `ro` |
| `/vendor` | `/proc/mounts` | `/dev/block/mmcblk0p17` (slot 1) or `p18` (slot 2), `ext4`, `ro` |
| verity mode | `/proc/cmdline` → `androidboot.veritymode`, `androidboot.verity` | `enforcing`, `1` |
| shell | `id` | `uid=0`, `u:r:dji_services:s0` |
| persistence | script present **and** init stanza present | both, to count as installed |
| adb state | `getprop sys.usb.config`, `service.adb.root`, `service.adb.tcp.port` | reported, not gated |
| SELinux | `getenforce`, else `/sys/fs/selinux/enforce` | reported; `PERMISSIVE` is shouted |
| vendor RO flag | `/sys/block/mmcblk0/<vendor-node>/ro` | `1` |

## The gate

`detect` returns **3** and `status` exits **3** when any of these fail. Every reason is printed at once;
the tool never stops at the first one, because a unit that is wrong in two ways is worth seeing whole.

| Refusal | Why it matters |
|---|---|
| model ≠ `e3t_za530` | the payload paths and labels are specific to this model |
| firmware outside `COMPAT.md` | one unit, one firmware is the entire tested surface |
| slot not `1`/`2` | the vendor node is derived from the slot; an unknown slot means an unknown node |
| `/vendor` not mounted from the slot's expected node | writing to the wrong slot is how a unit stops booting |
| `/system` not on `/dev/block/dm-N` | no device-mapper means no dm-verity, which means the shape has changed |
| `/system` or `/vendor` not `ext4,ro` | a writable root is not the device this was measured on |
| `veritymode` not `enforcing`, `verity` not `1` | the whole design assumes verity is on and enforced |

**What `RECOGNIZED` means:** the identity, layout and mounts are the ones the tested unit has, so writes
are *eligible* to be gated further — it is not permission to write.

**What it does not mean:** that the payload's anchors are present. That check — `init.e3t.usb.rc`
containing the expected anchors, `/vendor/bin` being writable-in-image, the labels matching — lives in
`build.py` and runs at build time. `detect` deliberately does not duplicate it; if you want a pre-write
structure check, `build` on the stock image is that check.

## dm-verity: reported, not asserted

The O4 guard asks `dmsetup table` for the live mapping. **This firmware has no `dmsetup`**, so that
query is impossible here — which is why that guard is currently failing closed.

openO4 therefore reports verity from two things it *can* read: `androidboot.veritymode` / `verity` from
`/proc/cmdline`, and `/system` being mounted from a `dm-N` node. That is weaker evidence than a table
dump, and the output says so on the line itself rather than implying a verification that did not happen.

## Failure behaviour

| Situation | Output | Exit |
|---|---|---|
| unit missing, pyusb denied, RNDIS unusable | one line: `openo4: cannot reach the unit: …` | 1 |
| recognized | `RECOGNIZED — identity, layout and mounts match COMPAT.md…` | 0 |
| anything in the gate table | `REFUSED — this unit is outside the tested surface:` + reasons | 3 |

The transport is closed on every path, including the refusal paths.

## Verified live — 2026-12-16

Bench unit `O4-9BTKN5N00100Y8`, firmware `01.00.04.00`, composite `2ca3:0020`:

```
$ openo4 detect
unit      : O4-9BTKN5N00100Y8 (usb), serial 1234…EF
product   : e3t_za530
firmware  : 01.00.04.00   (tested: 01.00.04.00)
slot      : 2   system=/dev/block/dm-0 ext4,relatime,ro,seclabel
            vendor=/dev/block/mmcblk0p18 ext4,relatime,ro,seclabel
dm-verity : veritymode=enforcing verity=1 (from /proc/cmdline; no live table query on this firmware)

RECOGNIZED — identity, layout and mounts match COMPAT.md. Writes are gated, not yet safe.

$ openo4 status
shell     : uid=0(root) gid=0(root) groups=0(root) context=u:r:dji_services:s0
persistence: INSTALLED   (script yes, init stanza yes)
usb config: rndis,mass_storage,bulk,acm,adb
adb root  : 1   tcp port: 5555
selinux   : enforcing
vendor    : /dev/block/mmcblk0p18 ro flag 1
dm-verity : veritymode=enforcing verity=1
gate      : recognized
```

The `status` output is independent corroboration of the O4 project's persistence result, read over a
different channel than the one that recorded it. No writes: vendor RO flag `1`, no `dd of=`, no
`setprop`, no reboot. Both runs tore their listener down — no `2710` in `/proc/net/tcp` afterwards.

## Not covered yet

- **One firmware in the list.** Widening it is a `COMPAT.md` change plus a capture of `detect`, as that
  file explains — and it stays a personal-use action, not a support claim.
- **No hashing of the installed payload.** `status` says "installed" from presence of the script and the
  init stanza, not from comparing either against a known-good build.
- **`production_sn` is printed nowhere and gated nowhere.** The O4 guard pins its bench unit's
  `production_sn`; a published tool must not be unit-locked, so openO4 checks model/firmware/layout
  instead.
- **macOS/Windows.** Same story as the transport: the RNDIS hop is not implemented.
