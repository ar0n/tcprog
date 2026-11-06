# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The flash driver for the AURIX TC4xx host command interface (registers named
HCI_*).

Only what differs from the shared driver is here; the register facts are in
tcprog.family.tc4xx."""
from ..family.base import is_pflash
from ..family.tc4xx import HCI_DFPAGE, HCI_PFPAGE, HCI_REQDONE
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

    def _wait_page_mode(self, page_addr: int, timeout: float = 1.0) -> None:
        """Waits for HCI_STATUS.PFPAGE or DFPAGE after Enter Page Mode.

        A sequence or protection error ends the wait early."""
        bit = HCI_PFPAGE if is_pflash(page_addr) else HCI_DFPAGE

        def fail_early(_status: int) -> None:
            self.check_errors("enter page mode at 0x%08X" % page_addr)
        self._poll_status(lambda status: status & bit, "page mode not entered", timeout,
                          fail_early)

    def _wait_protection_done(self) -> None:
        self._wait_cmd_done(0)
