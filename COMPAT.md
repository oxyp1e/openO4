# Compatibility

openO4 is **fail-closed**: if your unit/firmware is not on the tested list below and does not pass the
structural checks, it **refuses to write**. This is intentional — an unexpected firmware is where an
unrecoverable brick happens.

## Tested

| Device | Model | Firmware | Units tested | Status |
|---|---|---|---|---|
| DJI O4 Lite air unit | ZA530 (`e3t_za530`) | `v01.00.0400` | **1** (an RF-dead bench unit) | install + restore verified across soft reboot + cold power-cycle |

That is the entire tested surface: **one unit, one firmware.** Treat everything else as unverified.

## What the gate checks (before any write)

- USB identity: DJI VID `0x2CA3`, expected product/composition.
- `ro.product.device` / firmware version against the list above.
- SELinux enforcing + `/system` on dm-verity (sanity).
- The structure of the files openO4 will edit (`/vendor/etc/init/init.e3t.usb.rc` + the expected labels). If the
  layout differs, openO4 refuses rather than guessing.

## Contributing a test report

If you run `detect` on a different firmware and want to help widen support: open an issue with the (sanitized)
`detect` output — **no serials, no firmware dumps, no calibration data**. Do **not** run `install` on an
untested firmware hoping it works; that is the brick path. Support for a new firmware means someone verifies the
`backup`/`restore` round-trip on a disposable unit of that version first.
