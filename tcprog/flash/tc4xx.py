# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The flash driver for the AURIX TC4xx host command interface (registers named
HCI_*).

Only what differs from the shared driver is here; the register facts are in
tcprog.family.tc4xx."""
from ..family.tc4xx import HCI_REQDONE
from .driver import DmuFlash


class Tc4Flash(DmuFlash):
    """The flash driver for the TC4xx host command interface (HCI).

    The driver sends Clear Status before each command sequence and then waits for
    REQDONE in HCI_STATUS. Only Clear Status or Reset to Read resets REQACK and
    REQDONE. Without it, a wait for REQDONE would see the previous command's
    completion."""

    def _begin_cmd(self) -> None:
        self.clear_status()

    def _wait_cmd_done(self, addr: int, timeout: float = 5.0) -> None:
        self._poll_status(lambda status: status & HCI_REQDONE, "flash cmd not done", timeout)

    def _wait_protection_done(self) -> None:
        self._wait_cmd_done(0)
