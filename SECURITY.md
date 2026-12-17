# Security Policy

## Scope — what this project is

openO4 is a **local** tool for obtaining persistent root ADB on a **DJI O4 Lite (ZA530)
air unit that you physically own**, over USB, for personal development and research.

It is **not** a remote exploit and does **not** contain an undisclosed vulnerability:

- The root path is the **DUML execution channel** (`cmd_set 0x19` / `cmd_id 0x31`), a
  **known community technique**, not a new disclosure. See [`SAFETY.md`](SAFETY.md).
- It requires **physical USB access** to a device you control. There is no network-reachable
  attack surface here.
- It ships **no vendor firmware**. The write path operates only on a stock image that *you*
  capture from your own unit.
- Device identity (serials, `production_sn`) is masked or never printed. See
  [`docs/detect-status.md`](docs/detect-status.md).

Running this on hardware that is not yours, or using it to circumvent protections on devices
you do not own, is out of scope and not supported.

## Reporting a vulnerability

If you believe you have found a security issue **in openO4 itself** (for example: the
fail-closed gate can be bypassed, a write can land unverified, the recovery path is unsound,
or identity data leaks), please report it privately:

- **Preferred:** GitHub private vulnerability reporting — the **"Report a vulnerability"**
  button under this repository's **Security** tab. This opens a private advisory thread.
- Please do **not** open a public issue for a suspected security defect until it has been
  triaged.

Include, where possible: the command run, the unit model/firmware, the observed vs expected
behaviour, and whether any write occurred.

For non-security bugs, feature ideas, and compatibility reports (new firmware/unit for
[`COMPAT.md`](COMPAT.md)), a normal **GitHub issue** is the right place.

## What to expect

This is a personal, best-effort project maintained in spare time — there is no SLA. Reports
are triaged when the maintainer is available. A confirmed issue in the write/recovery path is
treated as the highest priority, because the failure mode is an unrecoverable brick.

## Responsible use

Read [`SAFETY.md`](SAFETY.md) before running anything that writes. The single risk that
matters is an unrecoverable AP-boot brick, for which this platform exposes no owner-usable
recovery. Only run write operations on a unit you can afford to lose.
