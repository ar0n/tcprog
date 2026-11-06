# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The AURIX TC4xx flash module, with the DMU registers named HCI_*.

This module holds the register facts, the profile, the driver and the layout. It
contains only what differs from the shared code."""
from .base import FamilyLayout, FlashProfile, is_pflash
from .driver import DmuFlash

# The completion handshake and page mode flags in HCI_STATUS.
HCI_REQDONE = 1 << 31              # REQACK is bit 30
HCI_DFPAGE, HCI_PFPAGE = 1 << 24, 1 << 25

# The UCB0 window starts at 0xAE400000 and the UCB1 window at 0xAEC00000, with
# 2 KiB per UCB. The four BMHD UCBs, UCB_RTC_BMHD0 to UCB_RTC_BMHD3, each hold the
# 8-word password at offset 0x7D0. The ORIG confirmation word is at 0x7F0 and the
# COPY at 0x7F8.
BMHDS = {"bmhd%d" % n: 9 + n for n in range(4)}

# The command base is 0xF8080000. HCI_ERR is at 0xF8040010, where EVER is bit 7,
# PVER bit 6, OPER bit 16, SQER bit 1 and PROER bit 2. HCI_CLRERR at 0xF8040014
# clears the flags from CADER to CEVER. HCI_STATUS at 0xF8040004 carries the
# REQACK and REQDONE handshake.
PROFILE = FlashProfile(
    cmd_base=0xF8080000,
    err_reg=0xF8040010, err_name="HCI_ERR", ever_bit=7, pver_bit=6,
    reject_mask=(1 << 16) | (1 << 1) | (1 << 2), refused_mask=(1 << 1) | (1 << 2), proer=1 << 2,
    clr_err_reg=0xF8040014,
    clr_err_all=(1 << 0) | (1 << 1) | (1 << 2) | (1 << 4) | (1 << 5) | (1 << 6) | (1 << 7),
    status_reg=0xF8040004, load_lo=0x55F4, load_hi=0x55F4,
    pflash_burst=0x200, dflash_burst=0x20,
    # One UCB, UCB_RTC_FLASH, covers both kinds. Selector 0x10 lifts the global
    # read and write protection of HOST PFLASH and DFLASH and sets PRODISFL
    # (bit 13).
    disable_protection_keys={"pflash": (0x10, 1 << 13), "dflash": (0x10, 1 << 13)})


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


LAYOUT = FamilyLayout(
    name="tc4xx", ucb_size=0x800, confirm_off=0x7F0, copy_off=0, copy_confirm_off=0x7F8,
    ucb_indices=BMHDS,
    ucb_names={**{(0, index): "RTC_" + name.upper() for name, index in BMHDS.items()},
               (0, 21): "RTC_FLASH_ORIG", (0, 22): "RTC_FLASH_COPY",
               (1, 1): "DBGCS_ORIG", (1, 2): "DBGCS_COPY"},
    ucb_name_format="UCB{window}_{index:02d}",
    ucb_ranges=((0xAE400000, 0x14000), (0xAEC00000, 0xD000)),
    dflash_span=(0xAE000000, 0xAF000000), dflash_log_sector=0x800, profile=PROFILE,
    driver=Tc4Flash, identity_register="jtagid")
