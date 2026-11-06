# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""What the flash programmer shares across families: the command bytes, the erase
limits, the progress callback types and the flash errors. The hardware facts (page
and sector sizes, profiles, layouts) are in tcprog.family."""
import os
from collections.abc import Callable
from typing import TypeAlias

from ..link import LinkError
from ..util import Fail

# Progress callbacks: one count (an address, a block count or bytes done), or a
# (done, total) pair.
OnProgress: TypeAlias = Callable[[int], None]
OnDoneTotal: TypeAlias = Callable[[int, int], None]


class ReadFailed(Fail):
    """A read got no answer from the target.

    `addr` is the first word or 1 KiB block that failed."""
    def __init__(self, addr: int) -> None:
        super().__init__("no response reading 0x%08X" % addr, os.EX_IOERR)
        self.addr = addr


class ProtectionRefused(LinkError):
    """The flash controller refused a program or erase command with PROER.

    PROER means the command never started. `flash_kind` is "pflash" or "dflash" when
    the range has a Disable Protection password option, and None otherwise."""
    def __init__(self, message: str, flash_kind: str | None = None) -> None:
        super().__init__(message)
        self.flash_kind = flash_kind


class VerifyRejected(LinkError):
    """The flash controller refused a Verify Erased command.

    A protected range is one cause. A transport fault raises a plain LinkError
    instead."""


# The Erase and Verify Erased command sequences are four writes: the address to
# AA50, the count (or 0) to AA58, 0x80 to AAA8, and then one of these bytes to AAA8
# again. The constants below are that fourth byte.
# The Verify Erased bytes differ from the Erase byte by one nibble, so a wrong
# value can turn a check into an erase.
# 0x5F is Verify Erased Logical Sector Range. It leaves the array unchanged.
# 0x58 is Verify Erased WL, which checks one wordline and leaves it unchanged.
# 0x56 is Verify Erased Page, which checks one page and leaves it unchanged.
# 0x50 is Erase Logical Sector Range, which destroys the data.
CMD_ERASE_LSR_C4 = 0x50
CMD_VERIFY_ERASED_LSR_C4 = 0x5F
CMD_VERIFY_ERASED_WL_C4 = 0x58
CMD_VERIFY_ERASED_PAGE_C4 = 0x56
# Write Page and Write Burst follow the same pattern: the address to AA50, 0 to
# AA58, 0xA0 to AAA8, and then one of these bytes to AAA8.
# A burst programs the whole aligned group that Load Page filled. If too little
# data was loaded, TC3xx programs the previous contents of the assembly buffer and
# TC4xx refuses the command with SQER.
CMD_WRITE_PAGE_C4 = 0xAA
CMD_WRITE_BURST_C4 = 0xA6

# These are the largest ranges one Erase Logical Sector Range command may cover:
# 512 KB of PFLASH or 256 KB of DFLASH. A UCB range covers at most one UCB. The
# range must stay inside one physical sector or bank, and the count is 8 bits wide.
# tcprog aligns each erase to these sizes, so no command crosses a physical sector.
# PFLASH physical sectors are 1 MB on TC3xx and 512 KB on TC4xx.
ERASE_MAX_PFLASH, ERASE_MAX_DFLASH = 512 * 1024, 256 * 1024
