# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""AURIX TC3xx (DMU HF_*): register facts, profile, driver and layout. Only
what differs from the shared code."""
from .base import FamilyLayout, FlashProfile, is_dflash
from .driver import DmuFlash

# 512 B UCBs at 0xAF400000, confirmation at +0x1F0, each COPY 8 UCBs (0x1000)
# later. The ORIG indices are the Disable Protection selectors (BMHD0 0x00,
# PFLASH 0x10, DFLASH 0x11, DBG 0x12).
UCBS = {"bmhd0": 0x00, "bmhd1": 0x01, "bmhd2": 0x02, "bmhd3": 0x03,
        "pflash": 0x10, "dflash": 0x11, "dbg": 0x12}
COPY_OFF = 0x1000
# HF_PROTECT PRODISP/PRODISD/PRODISDBG (bits 0/1/2): Disable Protection in effect.
PRODIS = {"pflash": 0, "dflash": 1, "dbg": 2}

# DMU HF_* registers: EVER bit4, PVER bit3; OPER/SQER/PROER are bits 0/1/2.
# HF_STATUS busy bits: P0BUSY..P5BUSY (bits 2..7) for PFLASH, D1BUSY (bit 1)
# for DFLASH1 (0xAFC00000 up), D0BUSY (bit 0) for the rest of 0xAFxxxxxx
# (DFLASH0, UCB, CFS).
PROFILE = FlashProfile(
    cmd_base=0xAF000000,
    err=0xF8040034, err_name="HF_ERRSR", ever_bit=4, pver_bit=3,
    reject_mask=(1 << 0) | (1 << 1) | (1 << 2), refused_mask=(1 << 1) | (1 << 2), proer=1 << 2,
    clr_err=0xF8040038, clr_err_all=(1 << 1) | (1 << 2) | (1 << 3) | (1 << 4) | (1 << 5),
    status=0xF8040010,
    busy_pflash=0xFC, busy_dflash=((0xAFC00000, 0x02), (0xAF000000, 0x01)),
    load_lo=0x55F0, load_hi=0x55F4,
    pflash_burst=0x100, dflash_burst=0x20,
    dp_selector={which: (UCBS[which], 1 << PRODIS[which]) for which in ("pflash", "dflash")})


class Tc3Flash(DmuFlash):
    """TC3xx DMU: a command is done when the busy bits in HF_STATUS for the flash
    it addresses are clear."""

    def _wait_cmd_done(self, addr, timeout=5.0):
        busy = self.p.busy_pflash
        if is_dflash(addr, self.layout):
            busy = next(bits for base, bits in self.p.busy_dflash if addr >= base)
        self._poll_status(lambda status: not status & busy, "flash busy", timeout)


# One UCB window; the DFLASH logical sector is 4 KiB in single-ended mode,
# complement-sensing mode (2 KiB) is not modelled.
LAYOUT = FamilyLayout(
    name="tc3xx", ucb_size=0x200, confirm_off=0x1F0, copy_off=COPY_OFF,
    copy_confirm_off=0x1F0, ucbs=UCBS,
    ucb_names={**{(0, index): name.upper() + "_ORIG" for name, index in UCBS.items()},
               **{(0, index + COPY_OFF // 0x200): name.upper() + "_COPY"
                  for name, index in UCBS.items()}},
    ucb_unnamed="{index}",
    ucb_windows=((0xAF400000, 0x6000),), dflash_window=(0xAF000000, 0xB0000000),
    dflash_log_sector=0x1000, flash=PROFILE, driver=Tc3Flash, halt_for_pflash=True,
    prodis=PRODIS, cpu0_pc=0xF881FE08)
