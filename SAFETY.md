# Safety

Read this before running anything that writes.

## The one risk that matters: an unrecoverable brick

This DJI platform (a custom ARM64 SoC) exposes **no owner-usable low-level recovery** — no sub-Android download
mode, no signed loaders in your hands. Concretely:

- A mistake that breaks **only ADB / USB** is recoverable (openO4's `restore`, over the ADB-independent DUML
  channel).
- A mistake that breaks **AP boot itself** is **not** recoverable. The unit is dead.

openO4 is built to keep every operation in the first category, but you are still modifying a raw partition on a
device with no safety net underneath the OS. **If you cannot afford to lose this unit, do not run `install`.**

## Why it is *usually* safe (and how the tool enforces it)

- **`/system` is never touched.** It is dm-verity sealed with a device key; openO4 does not try.
- **Only `/vendor` is modified**, and only additively: one new script + one appended init stanza, run *after*
  early boot — so a logic error breaks ADB, not boot.
- **Firmware/identity gate, fail-closed.** openO4 verifies the unit model, firmware version, and the structure
  of the files it will edit. Anything unrecognized → it refuses to write. It never "best-efforts" a write.
- **Backup is mandatory.** `install` will not run without a verified stock `vendor.img` on disk.
- **Write is verified before reboot.** The whole partition is read back and hashed against the image written;
  on any mismatch openO4 aborts and points you at `restore` — it never reboots into an unverified `/vendor`.
- **Dry-run by default.** `install --dry-run` shows the exact plan and changes nothing. A real write needs
  `--yes` and a typed acknowledgement of this risk.

## What openO4 does NOT guarantee

- That your firmware behaves like the one unit this was tested on. The gate reduces this risk to a refusal, not
  a brick — but a novel firmware that *passes* structural checks yet behaves differently at boot is a residual
  unknown. This is why the compat list is short and honest.
- Recovery from a full AP-boot brick (none exists).
- Anything about RF / flight behavior. openO4 touches none of it, but it also does not test it.

## Legal / ethical

Run this **only on hardware you own**, over local USB, for personal development. Do not use it to modify devices
that are not yours. The DUML execution channel is a known community technique, not a new disclosure.
