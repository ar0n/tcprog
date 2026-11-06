# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The AURIX TC2xx flash module, FLASH0.

This module holds the register facts, the profile, the driver and the layout. It
contains only what differs from the shared code."""
from ..util import Fail
from .base import (
    CMD_VERIFY_ERASED_LSR_C4,
    CMD_WRITE_PAGE_C4,
    FamilyLayout,
    FlashProfile,
    is_pflash,
)
from .driver import DmuFlash

# The fourth byte of Write Burst on FLASH0. TC3xx and TC4xx use 0xA6 instead.
CMD_WRITE_BURST = 0x7A

# FSR at 0xF8002010 holds both status and errors. PROG is bit 7, ERASE bit 8,
# PFPAGE bit 9 and DFPAGE bit 10. OPER, SQER and PROER are bits 11, 12 and 13.
# PVER is bit 25 and EVER bit 26. The busy bits that tcprog waits on are FABUSY,
# D0BUSY and the PFLASH bank bits, which are bits 0, 1 and 3 to 6. D1BUSY (bit 2)
# belongs to DF1 of the HSM, which tcprog does not write.
FSR = 0xF8002010
FSR_PROG, FSR_ERASE = 1 << 7, 1 << 8
FSR_PFPAGE, FSR_DFPAGE = 1 << 9, 1 << 10
FSR_BUSY = 0x7B

# A reset leaves the debug interface locked in two cases. One is when UCB_DBG sets
# DBGIFLCK, bit 1 of PROCONDBG. The other is when flash read protection is
# installed, which shows as RPRO in bit 31 of PROCONP0 or PROCOND.
PROCONP0, PROCOND = 0xF8002020, 0xF8002030
DBGIFLCK, RPRO = 1 << 1, 1 << 31

# The UCBs are 1 KiB each and start at 0xAF100000. The confirmation word is at
# offset 0x70 and its copy at 0x78. UCB0 is the PFLASH UCB, UCB1 the DFLASH UCB
# and UCB5 the DBG UCB.
UCBS = {"pflash": 0x00, "dflash": 0x01, "dbg": 0x05}
# The four BMHDs live in PFLASH rather than in UCBs. The device evaluates them in
# this order.
BMHDS = (0xA0000000, 0xA0020000, 0xA000FFE0, 0xA001FFE0)
# Each PFLASH bank starts with 8 logical sectors of 16 KiB, 8 of 32 KiB, 4 of
# 64 KiB and 3 of 128 KiB. Logical sectors of 256 KiB follow up to the end of the
# bank. Each logical sector is aligned to its size.
BANK_SECTORS = ((0x4000, 8), (0x8000, 8), (0x10000, 4), (0x20000, 3), (0x40000, None))

# The command base is 0xAF000000. There is no error-clear register, so Clear
# Status resets the errors. The burst sizes match TC3xx: 256 B on PFLASH and 32 B
# on DFLASH. Disable Protection takes the UCB number, 0 for UCB_PFlash or 1 for
# UCB_DFlash. It sets FPRO.PRODISP (bit 1) or FPRO.PRODISD (bit 3), and FPRO is
# the chip's hf_protect.
PROFILE = FlashProfile(
    cmd_base=0xAF000000,
    err_reg=FSR, err_name="FSR", ever_bit=26, pver_bit=25,
    reject_mask=(1 << 11) | (1 << 12) | (1 << 13), refused_mask=(1 << 12) | (1 << 13),
    proer=1 << 13,
    clr_err_reg=None, clr_err_all=None, status_reg=FSR,
    load_lo=0x55F0, load_hi=0x55F4,
    pflash_burst=0x100, dflash_burst=0x20,
    disable_protection_keys={"pflash": (0x00, 1 << 1), "dflash": (0x01, 1 << 3)})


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
        if self.chip.procondbg and self.dap.read_word(self.chip.procondbg) & DBGIFLCK:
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


# DFLASH0 starts at 0xAF000000, uses 8 KiB logical sectors and ends below the UCBs
# at 0xAF100000. The UCBs are data flash in the same bank, so the DFLASH window
# covers both, as on TC3xx. DF1 at 0xAF110000 stays outside the window.
LAYOUT = FamilyLayout(
    name="tc2xx", ucb_size=0x400, confirm_off=0x70, copy_off=0, copy_confirm_off=0x78,
    ucb_indices=UCBS, ucb_names={}, ucb_name_format="{index}",
    ucb_ranges=((0xAF100000, 0x4000),),
    dflash_span=(0xAF000000, 0xAF104000), dflash_log_sector=0x2000,
    profile=PROFILE, driver=Tc2Flash, pflash_write_needs_halt=True, cpu0_pc_reg=0xF881FE08,
    pflash_bmhd_addrs=BMHDS, has_wordline_page_verify=False, pflash_blankcheck_needs_halt=True,
    erased_ucb_stops_boot=True, pflash_bank_sectors=BANK_SECTORS)
