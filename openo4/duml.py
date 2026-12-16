"""DUML transport interface — USER-SUPPLIED.

openO4's device-access primitive is the DUML command-execution channel (the same
method established on the DJI Goggles N3 — see README "Prior art & credits"). That
code is **not** provided here; you drop in your own implementation (e.g. adapted
from your `spawn_o4.py`) so this stays a personal tool built on your own technique.

Implement the `Transport` interface below and expose `open_transport()`. Everything
else in openO4 (gating, backup/restore, build, install) is written against this
contract and does not care how the channel works.

Expected behaviour, for reference:
  * The channel yields a uid-0 shell on the device, independent of ADB.
  * `run()` executes a shell command and returns its stdout.
  * `read_partition()` / `write_partition()` move whole-partition images over a raw
    (binary-clean) path — NOT line-buffered through the shell.
"""

from __future__ import annotations

import abc


class TransportError(RuntimeError):
    pass


class Transport(abc.ABC):
    """A uid-0 device channel. Implement this from your own DUML code."""

    @abc.abstractmethod
    def usb_product(self) -> str:
        """USB iProduct string (e.g. the unit's product id). Read-only."""

    @abc.abstractmethod
    def usb_serial(self) -> str:
        """USB iSerial string. Read-only. (Treat as sensitive; never log/commit.)"""

    @abc.abstractmethod
    def run(self, cmd: str, timeout: float = 30.0) -> str:
        """Run a shell command as uid 0 on the device; return stdout as text.

        Must raise TransportError on transport failure (not on a nonzero exit of
        the remote command — callers decide what a given command's output means).
        """

    @abc.abstractmethod
    def read_partition(self, node: str, size: int) -> bytes:
        """Read exactly `size` bytes from block device `node` (e.g. the active
        vendor partition). Raw/binary-clean. Used by `backup`."""

    @abc.abstractmethod
    def write_partition(self, node: str, data: bytes) -> None:
        """Write `data` to block device `node`, raw/binary-clean. Used by
        `restore`/`install`. openO4 brackets this with `blockdev --setrw/--setro`
        via `run()` and always reads the partition back to verify afterwards."""

    def close(self) -> None:  # optional
        pass


def open_transport() -> Transport:
    """Find the attached unit and return an open Transport.

    USER-SUPPLIED. Not implemented here. Provide your DUML-based implementation
    (from your own tooling) and return a `Transport` instance.
    """
    raise NotImplementedError(
        "openo4.duml.open_transport() is not provided. Drop in your own DUML "
        "transport (e.g. adapted from spawn_o4.py) implementing the Transport "
        "interface. See the module docstring."
    )
