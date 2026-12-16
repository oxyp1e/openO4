# `backup`, `restore`, `install` (the write path)

These are the only commands that change the unit. All three go through one safe-write helper and the
same fail-closed gate, so the recovery story is a property of the code, not a promise in prose.

```sh
openo4 backup -o stock.img                          # dump + verify the stock vendor partition (MANDATORY first)
openo4 restore stock.img                            # roll back: write a known-good image, readback-verified
openo4 build  --stock stock.img -o persist.img      # offline: produce the persistence image (no device)
openo4 install --backup stock.img                   # dry-run plan (default; changes nothing)
openo4 install --backup stock.img --yes --ack "I ACCEPT THE BRICK RISK"
```

## The one safe write — `ops.write_image_verified`

Every real partition write is this, and only this:

```
blockdev --setrw <node>   →   write_partition(<node>, image)   →   blockdev --setro <node>
                          →   read the whole partition back   →   sha256 == sha256(image)?
```

- The RO flag is restored (`--setro`) even if the write raises.
- A readback mismatch is a **hard error**: the partition is declared suspect, and the message tells you to
  `restore` a known-good image and **not** reboot. The tool never reports a write it did not verify.
- `write_partition` itself (see [transport.md](transport.md)) does no gating — the `setrw/setro` bracket, the
  size check, and the readback live here, above the transport.

## `backup`

- Refuses on an unrecognized unit (the gate), refuses to overwrite an existing file.
- Reads the **whole** vendor partition (slot-correct node, e.g. `mmcblk0p18` on slot 2) and verifies the byte
  count, then writes the image and a sidecar `*.meta.json` (node, slot, size, sha256, product/firmware, and
  **masked** USB ids — never the full serial).
- This image is your rollback. Keep it. `install` will not run without one.

## `restore`

- Refuses an unrecognized unit, an image whose size ≠ the partition, or an image that is not a valid vendor
  filesystem (structural gate: it must contain `init.e3t.usb.rc` with the expected anchors).
- Writes via `write_image_verified` (so it is readback-verified), then stops. It does **not** reboot — restoring
  stock takes effect on the next boot, which is yours to trigger.

## `build` (offline, no device)

- Copies the stock image and, via `debugfs` (no mount, no root), adds exactly two files:
  `/vendor/bin/usb_adb_boot.sh` (label `system_file`, 0755) and the appended stanza in
  `/vendor/etc/init/init.e3t.usb.rc`.
- Refuses (structural gate) if the stock image is not the expected layout; verifies with `e2fsck` and a full
  tree-diff that **only** those two files changed.
- **Byte-reproducible**: the same stock image always yields the same persistence image (inode and superblock
  timestamps are zeroed), so the result can be checked against a known hash.

## `install`

Ordered so the dangerous step is last and guarded:

1. **gate** — refuse unless the unit is the tested surface (see [detect-status.md](detect-status.md)).
2. **backup check** — the `--backup` image must exist, match the partition size, and pass the structural gate.
3. **build** — produce the persistence image offline (re-gates + tree-diff + `e2fsck`).
4. **dry-run (default)** — print the plan (partition, backup sha, persistence sha, the two changes) and write
   nothing.
5. **`--yes` + `--ack "I ACCEPT THE BRICK RISK"`** — required to proceed; the exact string, or it refuses.
6. **write + verify** — `write_image_verified`; a mismatch aborts before any reboot.
7. **reboot** — only reached once the readback matched. The channel drops; that is the reboot, not a failure.

Post-reboot confirmation is `openo4 status` (persistence `INSTALLED`, `adbd` running, SELinux still enforcing).
`install` does not try to ride the reboot — chasing a dropped channel adds failure modes without adding safety.

## Exit codes

| | |
|---|---|
| 0 | success (or a dry-run plan printed) |
| 1 | unit unreachable / transport error |
| 3 | refused by the gate (unit outside COMPAT.md) |

## Verified live — 2026-12-16, bench unit `O4-…Y8`, firmware `01.00.04.00`

- **`backup`** — full 64 MiB read of `mmcblk0p18`, sha matched the host-side file byte-for-byte.
- **`restore`** (idempotent round-trip) — wrote the same 64 MiB back; the readback hash matched. This is the
  live proof of the `nc | dd` write composition and the `setrw/write/setro/verify` bracket.
- **`install`** (full flow) — `install --backup <stock> --yes --ack …` built the persistence image, wrote it
  (`e34681b9…` readback-verified), and rebooted; `openo4 status` afterwards showed `persistence: INSTALLED`,
  `usb config: …,adb`, `adb root: 1`, `selinux: enforcing`, `/system` on `dm-` — persistent uid-0 ADB with
  verity and enforcing intact, achieved end to end through openO4's own code.

## Still true, and stated plainly

- **No recovery from a full AP-boot brick** on this platform. `restore` recovers a broken-ADB edit; it cannot
  recover a unit that won't boot. See [`../SAFETY.md`](../SAFETY.md).
- **One firmware, one unit** tested. The gate refuses everything else.
- `backup`/`restore` move the image over the shell as base64 chunks — correct and bounded, but a full
  partition takes a few minutes.
