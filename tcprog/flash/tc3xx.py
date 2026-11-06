# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The AURIX TC3xx flash module, with the DMU registers named HF_*.

This module holds the register facts, the profile, the driver and the layout. It
contains only what differs from the shared code."""
from ..link import LinkError
from .base import FamilyLayout, FlashProfile, is_dflash
from .driver import DmuFlash

# The UCBs are 512 B each and start at 0xAF400000. The confirmation word is at
# offset 0x1F0, and each COPY sits 8 UCBs (0x1000) after its ORIG. The ORIG
# indices double as the Disable Protection selectors: 0x00 for BMHD0, 0x10 for
# PFLASH, 0x11 for DFLASH and 0x12 for DBG.
UCBS = {"bmhd0": 0x00, "bmhd1": 0x01, "bmhd2": 0x02, "bmhd3": 0x03,
        "pflash": 0x10, "dflash": 0x11, "dbg": 0x12}
COPY_OFF = 0x1000
# PRODISP, PRODISD and PRODISDBG are bits 0, 1 and 2 of HF_PROTECT. Each one is
# set while its Disable Protection is in effect.
PRODIS = {"pflash": 0, "dflash": 1, "dbg": 2}

# In HF_ERRSR, EVER is bit 4 and PVER bit 3, and OPER, SQER and PROER are bits 0,
# 1 and 2. In HF_STATUS, P0BUSY to P5BUSY (bits 2 to 7) cover PFLASH. D1BUSY
# (bit 1) covers DFLASH1 from 0xAFC00000 up, and D0BUSY (bit 0) covers the rest of
# 0xAFxxxxxx, which holds DFLASH0, the UCBs and the CFS.
PROFILE = FlashProfile(
    cmd_base=0xAF000000,
    err_reg=0xF8040034, err_name="HF_ERRSR", ever_bit=4, pver_bit=3,
    reject_mask=(1 << 0) | (1 << 1) | (1 << 2), refused_mask=(1 << 1) | (1 << 2), proer=1 << 2,
    clr_err_reg=0xF8040038, clr_err_all=(1 << 1) | (1 << 2) | (1 << 3) | (1 << 4) | (1 << 5),
    status_reg=0xF8040010,
    busy_pflash=0xFC, busy_dflash=((0xAFC00000, 0x02), (0xAF000000, 0x01)),
    load_lo=0x55F0, load_hi=0x55F4,
    pflash_burst=0x100, dflash_burst=0x20,
    disable_protection_keys={flash_kind: (UCBS[flash_kind], 1 << PRODIS[flash_kind]) for flash_kind in ("pflash", "dflash")})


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


# TC3xx has one UCB window. The DFLASH logical sector is 4 KiB in single-ended
# mode. Complement-sensing mode, with 2 KiB logical sectors, is not modelled.
LAYOUT = FamilyLayout(
    name="tc3xx", ucb_size=0x200, confirm_off=0x1F0, copy_off=COPY_OFF,
    copy_confirm_off=0x1F0, ucb_indices=UCBS,
    ucb_names={**{(0, index): name.upper() + "_ORIG" for name, index in UCBS.items()},
               **{(0, index + COPY_OFF // 0x200): name.upper() + "_COPY"
                  for name, index in UCBS.items()}},
    ucb_name_format="{index}",
    ucb_ranges=((0xAF400000, 0x6000),), dflash_span=(0xAF000000, 0xB0000000),
    dflash_log_sector=0x1000, profile=PROFILE, driver=Tc3Flash, pflash_write_needs_halt=True,
    prodis=PRODIS, cpu0_pc_reg=0xF881FE08)
