# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""AURIX TC4xx (DMU HCI_*): register facts, profile, driver and layout. Only
what differs from the shared code."""
from .base import FamilyLayout, FlashProfile, is_pflash
from .driver import DmuFlash

# HCI_STATUS completion handshake and page-mode flags.
HCI_REQDONE = 1 << 31              # REQACK is bit 30
HCI_DFPAGE, HCI_PFPAGE = 1 << 24, 1 << 25

# UCB0 0xAE400000 and UCB1 0xAEC00000, 2 KiB per UCB. The four BMHD UCBs
# (UCB_RTC_BMHD0..3) each hold the 8-word password at +0x7D0 and the ORIG and
# COPY confirmation words at +0x7F0/+0x7F8.
BMHDS = {"bmhd%d" % n: 9 + n for n in range(4)}

# DMU HCI_* registers. Command base 0xF8080000. HCI_ERR @0xF8040010: EVER bit7,
# PVER bit6, OPER bit16, SQER bit1, PROER bit2. HCI_CLRERR @0xF8040014 clears
# CADER..CEVER. HCI_STATUS @0xF8040004 carries the REQACK/REQDONE handshake.
PROFILE = FlashProfile(
    cmd_base=0xF8080000,
    err_reg=0xF8040010, err_name="HCI_ERR", ever_bit=7, pver_bit=6,
    reject_mask=(1 << 16) | (1 << 1) | (1 << 2), refused_mask=(1 << 1) | (1 << 2), proer=1 << 2,
    clr_err_reg=0xF8040014,
    clr_err_all=(1 << 0) | (1 << 1) | (1 << 2) | (1 << 4) | (1 << 5) | (1 << 6) | (1 << 7),
    status_reg=0xF8040004, load_lo=0x55F4, load_hi=0x55F4,
    pflash_burst=0x200, dflash_burst=0x20,
    # One UCB_RTC_FLASH covers both: selector 0x10 lifts global read and write
    # protection of HOST PFLASH and DFLASH and sets PRODISFL (bit 13).
    disable_protection_keys={"pflash": (0x10, 1 << 13), "dflash": (0x10, 1 << 13)})


class Tc4Flash(DmuFlash):
    """TC4xx HCI: Clear Status before each command sequence, then wait for
    REQDONE in HCI_STATUS. Only Clear Status (or Reset to Read) resets
    REQACK/REQDONE, so without it a REQDONE wait sees the previous command's
    completion."""

    def _begin_cmd(self):
        self.clear_status()

    def _wait_cmd_done(self, addr, timeout=5.0):
        self._poll_status(lambda status: status & HCI_REQDONE, "flash cmd not done", timeout)

    def _wait_page_mode(self, page_addr, timeout=1.0):
        """Wait for HCI_STATUS.PFPAGE/DFPAGE after Enter Page Mode, failing
        early on a sequence/protection error."""
        bit = HCI_PFPAGE if is_pflash(page_addr) else HCI_DFPAGE

        def fail_early(_status):
            self.check_errors("enter page mode at 0x%08X" % page_addr)
        self._poll_status(lambda status: status & bit, "page mode not entered", timeout,
                          fail_early)

    def _wait_protection_done(self):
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
