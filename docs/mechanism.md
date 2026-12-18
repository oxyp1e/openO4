# Mechanism

What the modification actually is, and why it survives a reboot while leaving the unit as recoverable as a
stock image on disk. This is the "how it works under the hood" companion to the operational
[`method.md`](method.md); the channel it rides on is detailed in [`transport.md`](transport.md), the
read-only gate in [`detect-status.md`](detect-status.md), and the write path's sharp edges in
[`notes.md`](notes.md).

Everything below describes what the code in `openo4/` does — nothing aspirational.

## The one change: two files added to `/vendor`

Persistence is a single, additive edit to the unit's `/vendor` partition. It adds exactly two files and
touches nothing else (`openo4/build.py`):

| In-image path | What it is | Source |
|---|---|---|
| `/vendor/bin/usb_adb_boot.sh` | the boot-time root-ADB enable script | `openo4/payload/usb_adb_boot.sh` |
| `/vendor/etc/init/init.e3t.usb.rc` | the **existing** vendor USB init file, with one init stanza appended | original file + `openo4/payload/init-stanza.rc` |

No existing file is rewritten except `init.e3t.usb.rc`, and that one only has text appended to its end
(`build_persistence_image` dumps the real file and appends the stanza — it does not template a new one).
`build.py` proves the minimality: after the edit it `rdump`s both the stock and the built image and refuses
unless the change set is exactly `{+bin/usb_adb_boot.sh, ~etc/init/init.e3t.usb.rc}` (`_verify_only_two_changed`).

### Why `/vendor`, and why that is recoverable

Two properties of this hardware make the edit safe-by-construction, both checked live by the gate before any
write (`openo4/device.py::gate`):

- **`/vendor` is not dm-verity-protected.** It is a plain ext4 partition on an A/B slot
  (`/dev/block/mmcblk0p17` for slot 1, `p18` for slot 2 — `VENDOR_NODE_BY_SLOT`). Writing a modified image
  back and booting it does not trip a verity check, because there is no verity tree over `/vendor` on this
  firmware.
- **The byte-verified stock image is the rollback.** openO4 ships no firmware. `backup` dumps *your* unit's
  stock `vendor.img`; `build` modifies a copy of that; `install`/`restore` write it back and read the whole
  partition back to hash-compare before anything is trusted. Undo is "write the stock image you captured."

`/system`, by contrast, is never touched — see below.

## What the boot script does

`usb_adb_boot.sh` mirrors the proven *runtime* root-ADB enable, run once at boot. In order
(`openo4/payload/usb_adb_boot.sh`):

1. `sleep 20` — let DJI's own services (and the adb client that grabs smartsocket port 5037) settle first.
2. `setprop service.adb.root 1` and `setprop service.adb.tcp.port 5555`.
3. Kill a DJI-left `adb` client that would otherwise hold 5037 (adbd aborts if 5037 is already bound).
4. Bounce the USB composite: `sys.usb.config` → `none`, then →
   `rndis,mass_storage,bulk,acm,adb` (the stock composite plus `adb`).
5. Poll up to 25 s for `init.svc.adbd=running`, `sys.usb.state` matching the ADB composite, and the FFS
   endpoint `/dev/usb-ffs/adb/ep2` to exist.
6. **Fail-safe:** if that never comes up, revert `sys.usb.config` to the no-ADB composite
   (`rndis,mass_storage,bulk,acm`) so a failed enable does not leave USB in a broken state. Progress is
   logged to `/tmp/usb_adb.log`.

It changes only volatile runtime state (properties + USB composite); it writes nothing to disk, so a reboot
alone with the stock image restored fully undoes its effect.

## How it runs at boot: the init stanza and its SELinux labels

The appended stanza (`openo4/payload/init-stanza.rc`) registers one init service and a trigger:

```
service usb_adb_boot /vendor/bin/usb_adb_boot.sh
    disabled
    oneshot
    seclabel u:r:dji_services:s0

on property:init.svc.start_dji_system=stopped
    start usb_adb_boot
```

Three details are load-bearing, and all three are why this runs **with SELinux left enforcing** rather than
needing a permissive mode:

- **Domain:** the service runs as `u:r:dji_services:s0` — a domain the stock policy already defines and
  grants the privileges the script needs (`setprop`, killing processes, driving the USB composite). openO4
  adds no policy; it reuses an existing domain.
- **Entrypoint label:** init performs an SELinux entrypoint check on the executable when it transitions into
  the service domain. The script is installed with the label `u:object_r:system_file:s0` (see labels below),
  and `dji_services` is permitted to execute a `system_file` entrypoint — so the transition is allowed under
  enforcing policy. The service therefore execs the script **directly**, not via `/system/bin/sh`: running it
  through a shell would put the entrypoint check on the shell binary instead and break the label match.
- **Trigger:** the unit never sets `sys.boot_completed`, so the stanza instead starts on
  `init.svc.start_dji_system=stopped` — i.e. after DJI's own system init finishes. The service is `disabled`
  (not auto-started) and `oneshot` (runs once).

### The on-disk labels

`build.py` sets the SELinux xattr (`security.selinux`) on each file via `debugfs ea_set`, writing the label
value NUL-terminated as it is stored on disk (`_label_file`):

| File | Label | Mode / owner |
|---|---|---|
| `/vendor/bin/usb_adb_boot.sh` | `u:object_r:system_file:s0` | `0755`, `root:root` |
| `/vendor/etc/init/init.e3t.usb.rc` | `u:object_r:vendor_configs_file:s0` | `0644`, `root:root` |

The script's `system_file` label is what makes the enforcing-domain transition above legal. The rc file keeps
the `vendor_configs_file` label that init expects for files it reads out of `/vendor/etc/init`.

## Why `/system` dm-verity is untouched

The whole design routes around `/system`. `/system` is mounted read-only via a device-mapper node
(`/dev/block/dm-*`) under dm-verity, sealed with a signing key that is not available here — any edit to it
would fail verification at boot. openO4 never writes `/system`; the gate actively *requires* that `/system`
stay verity-protected and refuses otherwise (`device.py::gate` checks `androidboot.veritymode=enforcing`,
`androidboot.verity=1`, and that `/system` is an ext4 `/dev/block/dm-*` mount mounted `ro`). The persistence
edit lives entirely in the unsealed `/vendor`, and the boot script only *reads* from `/system` at runtime
(`/system/bin/adb`, `/system/bin/sh`) — it modifies nothing there.

The one honesty caveat (also noted in `detect-status.md`): this firmware has no `dmsetup`, so the live
dm-verity table cannot be queried. Verity state is read from `/proc/cmdline` and the `/system` device-mapper
source instead, and that limitation is stated in the `detect` output rather than papered over.

## The build is offline

The modified image is produced on the host with no device contact and no root, using `debugfs` from
e2fsprogs (`openo4/build.py`):

- **Structural gate first (fail-closed).** `structural_gate` dumps the stock `init.e3t.usb.rc` and refuses
  to build unless it contains the expected anchors (`on property:sys.usb.config=rndis,mass_storage,bulk,acm,adb`,
  `service setup_usb`, `on init_usb2`). An unexpected layout is a hard stop, not a guess.
- **One writable `debugfs` session** applies every edit: `write` the script, `sif` its mode/uid/gid,
  `ea_set` its label; then `rm` the old rc, `write` the appended rc, `sif` its mode/uid/gid, `ea_set` its
  label.
- **Byte-reproducible.** The session zeroes the inode timestamps (`atime/mtime/ctime/crtime`) and the
  superblock write time (`ssv wtime 0`), so the same stock image always yields the same bytes — the built
  image can be checked by hash.
- **Validated before it ships.** `e2fsck -fn` must report the built filesystem clean, and the tree-diff
  (`_verify_only_two_changed`) must show exactly the two intended changes, or `build` raises and produces
  nothing.

Because the image root maps to `/vendor`, in-image paths are `/bin/...` and `/etc/init/...` (not
`/vendor/bin/...`).

## Getting the image on and off the unit: DUML → TCP-over-RNDIS

The device channel is two hops opened from one USB session (`openo4/duml.py`; full framing and port details
in [`transport.md`](transport.md)):

1. **DUML hop** (pyusb, bulk out `0x04` / in `0x85`). Sends a single ≤255-byte shell string that runs as
   uid 0 — enough to *spawn* a listener, useless for bulk data (its reply path is hex-encoded acks). The
   command-execution primitive is the known DJI DUML channel; openO4 reaches the O4 Lite handler with
   destination byte `0x1D` (`DUML_DST`).
2. **Data hop** (TCP over the unit's RNDIS interface, `192.168.42.2`). The DUML hop starts
   `busybox nc -l -p <port> -e /system/bin/sh`, giving a persistent uid-0 shell. Every subsequent command and
   all partition I/O runs over this socket, not over DUML.

On that shell:

- **`run()`** is a request/response protocol: send the command, then `printf` a per-call random marker
  carrying `$?`, and read until the marker returns — so each call recovers the remote exit status over a
  shared, persistent shell.
- **`read_partition`** (used by `backup`) streams `dd if=<node> | base64` in aligned, bounded chunks and
  decodes host-side — ASCII-only on the wire, with the returned byte count validated against the expected
  size.
- **`write_partition`** (used by `restore`/`install`) streams raw bytes into a one-shot
  `busybox nc | dd of=<node>` listener so binary never touches the shell's line discipline, and a sentinel
  file reports `dd`'s exit status so a short write is an exception, not a silent corruption.

The transport primitives are deliberately un-gated byte-movers: the identity gate, the `blockdev
--setrw/--setro` bracket, the size check, and the mandatory readback hash-compare all live one layer up in
`openo4/ops.py` (`write_image_verified`) and `openo4/install.py`. See [`notes.md`](notes.md) for why the
safety logic is kept out of the transport.

### Transport is Linux-only

Host-side RNDIS setup (`ip addr add 192.168.42.1/24 dev <iface>` / `ip link set ... up`, in
`_ensure_network`) and the pyusb access path are implemented for Linux only; on other platforms the network
bring-up is skipped. macOS and Windows are not supported — see [`../COMPAT.md`](../COMPAT.md) and the README
requirements.
