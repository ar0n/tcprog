# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The flash driver for the AURIX TC2xx flash module, FLASH0.

Only what differs from the shared driver is here; the register facts are in
tcprog.family.tc2xx."""
from ..family.base import DBGIFLCK, RPRO, is_pflash
from ..family.tc2xx import (
    FSR_BUSY,
    FSR_DFPAGE,
    FSR_ERASE,
    FSR_PFPAGE,
    FSR_PROG,
    PROCOND,
    PROCONDBG,
    PROCONP0,
)
from ..util import Fail
from .base import CMD_VERIFY_ERASED_LSR_C4, CMD_WRITE_PAGE_C4
from .driver import DmuFlash

# The fourth byte of Write Burst on FLASH0. TC3xx and TC4xx use 0xA6 instead.
CMD_WRITE_BURST = 0x7A


class Tc2Flash(DmuFlash):
    """The flash driver for TC2xx FLASH0.

    FLASH0 takes the same command sequences as the later families, with a few
    differences. Status and errors are both in FSR, and Clear Status is the only
    way to reset the error flags. Write Burst uses 0x7A, and there is no Verify
    Erased for a wordline or a page.

    The driver sends Clear Status before each sequence, except in page mode. A
    command is done once FSR shows PROG or ERASE, which its last cycle sets, or a
    reject, and no bank is busy. After a debug unlock the application does not
    start until the next reset."""
    WRITE_PAGE, WRITE_BURST = CMD_WRITE_PAGE_C4, CMD_WRITE_BURST
    WRITE_CMDS = (WRITE_PAGE, WRITE_BURST)
    VERIFY_ERASED_CMDS = (CMD_VERIFY_ERASED_LSR_C4,)
    APP_RUNS_AFTER_DEBUG_UNLOCK = False

    def reset_locks_debug(self) -> bool:
        if self.dap.read_word(PROCONDBG) & DBGIFLCK:
            return True
        return bool((self.dap.read_word(PROCONP0) | self.dap.read_word(PROCOND)) & RPRO)

    def clear_errors(self) -> None:
        self.clear_status()

    def _begin_cmd(self) -> None:
        """Sends Clear Status before a sequence, unless the flash is in page mode.

        In page mode, Clear Status ends the page mode, and the Write Page or Write
        Burst that follows fails with SQER."""
        if not self.dap.read_word(self.profile.status_reg) & (FSR_PFPAGE | FSR_DFPAGE):
            self.clear_status()

    def _wait_cmd_done(self, addr: int, timeout: float = 5.0) -> None:
        taken = FSR_PROG | FSR_ERASE | self.profile.reject_mask

        def done(status: int) -> bool:
            return bool(status & taken) and not status & FSR_BUSY
        self._poll_status(done, "flash busy", timeout)

    def _wait_page_mode(self, page_addr: int, timeout: float = 1.0) -> None:
        bit = FSR_PFPAGE if is_pflash(page_addr) else FSR_DFPAGE

        def fail_early(_status: int) -> None:
            self.check_errors("enter page mode at 0x%08X" % page_addr)
        self._poll_status(lambda status: status & bit, "page mode not entered", timeout,
                          fail_early)

    def stop_failure(self, error: BaseException, command: str) -> Fail:
        """Works like DmuFlash.stop_failure, with a warning about UCBs.

        A UCB left erased or partly programmed is errored. After a reset the part
        does not boot and that UCB cannot be rewritten, so the message says so."""
        fail = super().stop_failure(error, command)
        spans = self.erased + ([self.in_flight[1:]] if self.in_flight else [])
        hit = sorted({(lo - base) // self.layout.ucb_size
                      for lo, hi in spans for base, size in self.layout.ucb_ranges
                      if base <= lo < base + size})
        if not hit:
            return fail
        return Fail("%s; UCB %s %s not complete: do not reset or power off the part (it "
                    "would not boot), write the UCB again now"
                    % (fail, ", ".join(str(index) for index in hit),
                       "is" if len(hit) == 1 else "are"), fail.code)
