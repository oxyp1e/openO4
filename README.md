# openO4

Persistent uid-0 ADB on a DJI **O4 Lite (ZA530)** air unit — installed into the unsealed `/vendor`
partition, surviving reboot and power-cycle, with **SELinux left enforcing** and `/system` **dm-verity intact**.
Recovery-first by design.

> ## ⚠️ READ THIS FIRST — brick risk
>
> - **There is no recovery from a full boot brick on this platform.** If a write corrupts boot, the unit is
>   dead. This tool is designed to make that nearly impossible (see below), but it cannot make it impossible.
> - **Your own hardware only.** This modifies a device over USB with physical access. Do not run it on anything
>   that is not yours.
> - **Firmware-gated, fail-closed.** It has been tested on **one** unit, firmware **`v01.00.0400`**. On anything
>   it does not recognize, it **refuses to write** — it does not guess. See [`COMPAT.md`](COMPAT.md).
> - **You accept the risk.** `install` requires a verified stock backup and a typed acknowledgement.
>
> Full risk discussion: [`SAFETY.md`](SAFETY.md).

## What it does

- Modifies **only** `/vendor` (which is _not_ dm-verity-protected on this device) — never `/system`, never
  boot, never env/RPMB. It adds a small init service that re-enables root ADB on each boot.
- Ships **no firmware**: it dumps _your_ unit's stock `vendor.img`, modifies a copy, and writes it back. The
  byte-verified stock image is your rollback.

## How it stays safe (recovery-first)

1. `backup` dumps + verifies your stock `vendor.img` **before any write is possible**.
2. `restore` is a single, bulletproof rollback to that verified image.
3. `install` refuses without a backup, writes, **reads the whole partition back and compares hashes**, and
   **only reboots if it matches** — a partial write never reaches a reboot.
4. Every unknown firmware / identity mismatch is a **hard stop**.

## Requirements

- **Linux host only.** The transport brings up the unit's RNDIS interface (`ip addr add …`) and talks USB
  via `pyusb` — both Linux-only. **macOS and Windows are not implemented** and are out of scope for now.
- `pyusb` (pulled in as a dependency) + USB access to the unit; RNDIS bring-up needs `CAP_NET_ADMIN` (the
  one-time `ip` setup run as root).
- `e2fsprogs` on `PATH` — `build` shells out to `debugfs` and `e2fsck`.

See [`docs/method.md`](docs/method.md) for the full requirements and the command-by-command method.

## Quickstart (Linux host, unit on USB)

```sh
pip install -e .
openo4 detect                 # identify + firmware gate
openo4 backup -o stock.img    # MANDATORY — your rollback
openo4 install --dry-run      # see exactly what it will do
openo4 install --yes          # requires the backup + typed risk ack
# if anything looks wrong:
openo4 restore stock.img
```

## What works today

Honest status — every command is implemented and exercised on the one bench unit:

| Command | State |
|---|---|
| `detect` / `status` | read-only identity, fail-closed gate, persistence/adb/selinux/verity report — **verified live** |
| `shell` | uid-0 DUML shell (one-shot or interactive) |
| `backup` | full `read_partition` + size/hash verify + sidecar meta — **verified live** (full 64 MiB read) |
| `restore` | `setrw` → write → `setro` → readback hash-verify — **verified live** (idempotent round-trip) |
| `build` | offline `debugfs` image build + structural gate + tree-diff — **verified** |
| `install` | gate → backup check → build → dry-run → `--ack`-gated write → verify → reboot — **verified live, full flow** |

Verified on firmware `01.00.04.00`, one unit (see [`COMPAT.md`](COMPAT.md) and the "Verified live" sections of
[`docs/transport.md`](docs/transport.md) / [`docs/detect-status.md`](docs/detect-status.md)). The read and
write paths, the `nc | dd` write composition, and a full `install`→reboot→`status` cycle have all run live.
Everything stays fail-closed on any unit/firmware outside that one tested surface.

## How it works

`/vendor/etc/init/init.e3t.usb.rc` gets one added init service that runs the proven runtime ADB-enable
at boot; `/vendor/bin/usb_adb_boot.sh` is the script it runs. `/system` is never touched — it is
dm-verity sealed with a key nobody here has.

Device access is a two-hop channel (DUML to start a shell, then TCP to use it). The full write-up:

- [`docs/mechanism.md`](docs/mechanism.md) — how it works under the hood: the additive `/vendor` edit, the
  SELinux-enforcing init service, why `/system` dm-verity is untouched, the offline `debugfs` build, and the
  DUML→TCP-over-RNDIS transport
- [`docs/method.md`](docs/method.md) — the command surface and the end-to-end method (what to run, in what
  order, and why each guard exists), plus host requirements
- [`docs/transport.md`](docs/transport.md) — the channel: DUML framing, partition I/O, port discovery, teardown
- [`docs/detect-status.md`](docs/detect-status.md) — the read-only commands: queries, the fail-closed gate, exit codes
- [`docs/install.md`](docs/install.md) — the write commands: backup/restore/install, the safe-write + recovery-first flow
- [`docs/notes.md`](docs/notes.md) — design notes & known wrinkles: the one sanctioned write, bugs found/fixed, the defensive branches

## Scope & limits

- **Linux host only** for now (needs USB access + `debugfs`). Mac/Windows is future work.
- **DJI O4 Lite / ZA530**, firmware `v01.00.0400`, tested on a single unit. Fail-closed elsewhere.

## Prior art & credits

openO4's device-access primitive — the DUML command-execution channel — is the **same method already
established on the DJI Goggles N3 (zv300)**; bringing it to the O4 Lite air unit took only a different DUML
destination byte. Credit to that prior work for the channel. No new vulnerability is disclosed here — the
access technique is known.

Everything else is **independent work on the ZA530 air unit**: establishing that `/vendor` is unsealed and sits
in the ADB path, the dm-verity / recovery analysis, the boot-time persistence design and its SELinux specifics,
and the recovery-first tooling and gating.

## License

MIT — see [`LICENSE`](LICENSE).

## Disclaimer

Not affiliated with, authorized, or endorsed by DJI. For use on your own hardware only.
