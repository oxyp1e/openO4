# Method

The command surface and the order you use it in. This is the operational companion to
[`mechanism.md`](mechanism.md) (what the modification actually is). For the detail behind each step see
[`detect-status.md`](detect-status.md) (the read-only commands + gate), [`install.md`](install.md) (the
write flow), [`transport.md`](transport.md) (the channel), and [`notes.md`](notes.md) (design wrinkles).

> Read [`../SAFETY.md`](../SAFETY.md) first. There is no recovery from a full boot brick on this platform.
> Run this on your own hardware only.

## Command surface

Every command is implemented in `openo4/cli.py`; the ones that write refuse on an unrecognized
unit/firmware.

| Command | Writes? | What it does |
|---|---|---|
| `openo4 detect` | no | Identify the unit + firmware and print the fail-closed gate verdict. Exit 0 recognized, 3 refused. |
| `openo4 status` | no | Report persistence state (installed or not), adb/selinux/verity, and the gate result. |
| `openo4 shell [-- CMD]` | no* | uid-0 shell over DUML — one-shot (`shell -- id`) or interactive. The access primitive. |
| `openo4 backup -o FILE` | no | Dump the whole stock `vendor.img`, size/hash-verify it, write a `<FILE>.meta.json` sidecar. **Mandatory before install.** |
| `openo4 build --stock FILE -o OUT` | no | Produce the modified persistence image offline (`debugfs`). No device contact. |
| `openo4 restore IMAGE` | **yes** | Roll `/vendor` back to a verified stock image: `setrw → write → setro → readback-verify`. |
| `openo4 install --backup FILE` | **yes** | The full flow: gate → backup-check → build → write+verify → reboot. Dry-run by default. |

\* `shell` runs whatever you type as uid 0; it can write if you tell it to. The *tool's* own partition writes
are only `restore` and `install`.

## The method, end to end

The order is the safety design — do not skip or reorder:

```sh
pip install -e .            # Linux host (see Requirements below)

openo4 detect               # 1. is this the tested surface? refuses otherwise
openo4 backup -o stock.img  # 2. MANDATORY — your byte-verified rollback (+ stock.img.meta.json)
openo4 install --dry-run    # 3. see the exact plan + change set; writes NOTHING (this is the default)
openo4 install --backup stock.img --yes --ack "I ACCEPT THE BRICK RISK"
                            # 4. actually write: gate → build → write → readback-verify → reboot
# after the unit is back (~60-90s):
openo4 status               # 5. confirm persistence shows INSTALLED and adbd came up on its own

# if anything ever looks wrong:
openo4 restore stock.img    # roll back to the verified stock image, then reboot
```

Why each guard exists:

1. **`detect` / the gate.** One product (`e3t_za530`), one firmware (`01.00.04.00`), the expected
   slot/mount/verity state — or every write refuses. An unexpected firmware is where an unrecoverable brick
   happens, so it is a hard stop, never a warning. See [`detect-status.md`](detect-status.md) and
   [`../COMPAT.md`](../COMPAT.md).
2. **`backup` is mandatory.** `install` refuses without a backup whose size matches the live partition. The
   sidecar meta also lets `install`/`restore` refuse a backup captured from a *different* unit or slot.
3. **`install` is dry-run by default.** It prints the partition, hashes, and the exact two-file change set
   and writes nothing until you pass `--yes` **and** the typed acknowledgement `--ack "I ACCEPT THE BRICK
   RISK"`.
4. **Write is always verified.** The single sanctioned write (`ops.write_image_verified`) reads the whole
   partition back and hash-compares it, and restores the block device to read-only, *before* the reboot is
   even attempted — a partial or mismatched write never reaches a reboot. See [`install.md`](install.md).
5. **`status` confirms.** `install` does not ride the reboot (the channel drops); you re-run `status`
   afterwards to confirm.

## Requirements

- **Linux host only.** The transport brings up the unit's RNDIS interface with `ip addr add
  192.168.42.1/24` and talks USB via pyusb — both Linux-only (`openo4/duml.py`). macOS and Windows are not
  implemented and are out of scope for now.
- **`pyusb`** (installed as a dependency) and USB access to the unit. RNDIS bring-up needs `CAP_NET_ADMIN`
  (run the one-time `ip` setup as root, or run the tool with the capability).
- **`e2fsprogs`** on `PATH` — `build` shells out to `debugfs` and `e2fsck`.
- The unit connected over USB, powered, in its normal boot state.

## Exit codes

- `0` — success / recognized.
- `1` — transport or build failure (could not reach the unit, `debugfs` missing, bad image, etc.).
- `3` — **refused**: the unit is outside the tested surface (the gate said no). Read-only commands still
  work; writes stay refused.
- `130` — interrupted (Ctrl-C).
