# Design notes & known wrinkles

Honest, specific notes on the write path's sharp edges — what is deliberate, what was a bug, and
what is defence-in-depth. The safety story is meant to be a property of the code, not a promise in
prose, so each item below points at where it lives and how it is tested.

For the end-to-end flow see [`install.md`](install.md); for the channel see [`transport.md`](transport.md);
for the read-only queries and gate see [`detect-status.md`](detect-status.md).

## The recovery-first contract — one sanctioned write

Every real partition write goes through exactly one helper, `ops.write_image_verified`, and only this:

```
blockdev --setrw <node>  →  write_partition(<node>, image)  →  blockdev --setro <node>
                         →  read the whole partition back   →  sha256 == sha256(image)?
```

- The caller must have confirmed `len(image) == partition_size(node)` first.
- The RO flag is restored (`--setro`) even if the write raises.
- A readback mismatch is a **hard error**: the partition is declared suspect and the message tells
  you to `restore` a known-good image and **not** reboot.

Because that bracket, the size check, and the readback all live *above* the transport, the transport
primitive `duml.write_partition()` is deliberately **un-gated** — it is a dumb `nc | dd` byte mover with
no notion of identity, size, or RO state. Gating it there would split the safety logic across two layers
and invite a second, weaker code path. Keeping all of it in `ops` means there is one place to read and
one place to test (`tests/test_ops.py::WriteImageVerifiedTests`). The cost: anyone calling
`write_partition` directly bypasses every check, so it is treated as private to `ops`.

## The swallowed-`setro` bug (found by tests, fixed)

An earlier `write_image_verified` restored read-only in a `finally` as best-effort and then carried on
to the readback and the "verified" return — so if `blockdev --setro` *failed* after a good write, the
function could report success while **leaving the block device writable**. On a verity-enforcing unit a
writable `/vendor` is exactly the state a stray write can brick.

Fixed: a failed RO-restore is now surfaced, not swallowed. The function raises a `TransportError` naming
the node and telling you to re-assert `--setro`, re-verify, and not reboot — and it does so *before* the
readback, so it never reports a verified write with the device left writable. Guarded by
`tests/test_ops.py::test_setro_failure_after_a_good_write_is_surfaced_not_swallowed`.

## Meta cross-check — refuse a backup from another unit/slot

`backup` writes a sidecar `<image>.meta.json` recording the capture's provenance (node, slot, size,
sha256, masked USB ids). `restore` and `install` now cross-check it via `ops.check_meta_matches` before
writing:

- **Absent sidecar → proceeds.** The meta is optional; older backups predate it, and absence is not an
  error. This is load-bearing — it keeps existing flows working.
- **Refuses** when the meta's `slot` differs from the unit's active slot, or when `usb_product_masked`
  is present and differs from `device.mask_product(ident.usb_product)`.
- It compares on the axes that actually distinguish units: the active slot and the **masked** USB product
  (iProduct embeds the production serial, so the masked form is the stable, non-leaky per-unit id). It
  does **not** gate on `product` (every unit of this model is `e3t_za530`) nor on any raw/un-masked serial.
- A sidecar that exists but is unreadable/malformed JSON is a clear `TransportError`, not a bare crash.

This is a convenience guardrail layered on top of the hard gate, not a replacement for it: the size check
and the structural gate already refuse an image that is wrong for *this* partition. The meta check adds
"this image was captured somewhere else" to the refusals. Tested in `test_restore.py` / `test_install.py`
(wrong slot, wrong product, matching, no-meta-proceeds, malformed).

## Reboot liveness — "already dead" is not "rebooted"

`install`'s last step reboots the unit, and the reboot command drops the channel — so a `TransportError`
on that line is *expected* and is swallowed, with `rebooted=True` reported. The wrinkle: a channel that
was **already** dead (for an unrelated reason) would raise on that same line and be mistaken for a
successful reboot.

Mitigation: a cheap liveness probe (`transport.run("true")`) is issued immediately before the reboot
line. If the channel is already gone, that probe raises and `install` fails loudly — *before* claiming a
reboot it never sent. Only the actual `setprop sys.powerctl reboot; reboot` line swallows its
`TransportError`, and a genuine reboot that drops the channel there is still treated as success. Tested in
`test_install.py::test_a_dead_channel_before_reboot_fails_loudly_not_a_fake_reboot` and
`test_a_reboot_that_drops_the_channel_is_still_success`.

## One deliberately-kept defensive branch

`ops.require_recognized` runs `device.gate(ident)` and then *also* refuses if it cannot resolve the
vendor node for the slot:

```python
if not ident.vendor_node:
    raise Refused([f"could not resolve the vendor node for slot {ident.slot!r}"])
```

In practice this branch is unreachable: `device.gate` already refuses any slot that is not `'1'` or `'2'`,
and both map to a vendor node — so by the time we get here the node is always resolvable. It is kept
anyway as belt-and-suspenders: `require_recognized` returns a node that the write path will `dd` to, and a
one-line refusal is cheaper than ever letting an empty node string reach a write. It is exercised
explicitly (with the gate patched away) by
`test_ops.py::test_refuses_when_the_vendor_node_cannot_be_resolved`, so the branch stays live and honest
rather than rotting.

## Fail-closed gating & the single tested surface

Everything above sits behind one blunt gate (`device.gate`, see [`detect-status.md`](detect-status.md)):
one product (`e3t_za530`), one firmware (`01.00.04.00`), the right slot/mount/verity state, or it refuses
to write. Every branch in the gate is a reason to refuse, never a warning to wave through — `COMPAT.md`
is the contract, and it is one unit, one firmware. The persistence payload is likewise a single, fixed,
additive change set (two files; `build.py` tree-diffs to prove *only* those two changed). The tool ships
no firmware and tests exactly one surface; on anything else it is a hard stop, by design.
