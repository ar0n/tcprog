# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The flash driver for the AURIX TC3xx DMU (registers named HF_*).

Only what differs from the shared driver is here; the register facts are in
tcprog.family.tc3xx."""
from ..family.base import is_dflash
from ..link import LinkError
from .driver import DmuFlash


class Tc3Flash(DmuFlash):
    """The flash driver for the TC3xx DMU.

    A command is done when the HF_STATUS busy bits for the flash it addresses are
    clear."""

    def _wait_cmd_done(self, addr: int, timeout: float = 5.0) -> None:
        busy_pflash, busy_dflash = self.profile.busy_pflash, self.profile.busy_dflash
        if busy_pflash is None or busy_dflash is None:
            raise LinkError("the %s profile lists no HF_STATUS busy bits" % self.layout.name)
        busy = busy_pflash
        if is_dflash(addr, self.layout):
            busy = next(bits for base, bits in busy_dflash if addr >= base)
        self._poll_status(lambda status: not status & busy, "flash busy", timeout)
