# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""What every flash family shares.

This module holds the command bytes, the page, wordline and logical sector sizes, the
profile and layout classes, the address window checks and the flash errors."""
import os
from collections.abc import Callable
from typing import TYPE_CHECKING, TypeAlias

from ..link import LinkError
from ..util import Fail

if TYPE_CHECKING:
    from .driver import DmuFlash

# The address shapes used across the flash code.
Span: TypeAlias = tuple[int, int]               # (lo, hi), hi exclusive
AddrRange: TypeAlias = tuple[int, int]          # (base, size), e.g. one logical sector
SectorRun: TypeAlias = tuple[int, int, int]     # (first, count, size): count logical sectors of one size
Segment: TypeAlias = tuple[int, bytes]          # (addr, data) read from the part
SectorState: TypeAlias = tuple[int, int, bool]  # (address, size, blank) of one logical sector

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
PFLASH_PAGE, DFLASH_PAGE = 32, 8
PFLASH_WORDLINE = 0x400             # 1 KiB on TC3xx and TC4xx, the size of one DAP block
DFLASH_WORDLINE = 0x200             # DFLASH and UCBs on TC3xx and TC4xx
PFLASH_LOG_SECTOR = 0x4000          # the 16 KiB logical sector of TC3xx and TC4xx

# These are the largest ranges one Erase Logical Sector Range command may cover:
# 512 KB of PFLASH or 256 KB of DFLASH. A UCB range covers at most one UCB. The
# range must stay inside one physical sector or bank, and the count is 8 bits wide.
# tcprog aligns each erase to these sizes, so no command crosses a physical sector.
# PFLASH physical sectors are 1 MB on TC3xx and 512 KB on TC4xx.
ERASE_MAX_PFLASH, ERASE_MAX_DFLASH = 512 * 1024, 256 * 1024


class FlashProfile:
    """The parameters of one family's flash command interface and its status and
    error registers.

    The command sequences are the same on TC2xx, TC3xx and TC4xx. What differs is
    the command base, the register map, the positions of the EVER and PVER bits and
    the burst sizes. The driver class in FamilyLayout.driver (Tc2Flash, Tc3Flash or
    Tc4Flash) decides how to wait for a command. The register that shows whether
    Disable Protection is in effect is the chip's hf_protect, from the device file.
    """
    def __init__(self, *, cmd_base: int, err_reg: int, err_name: str, ever_bit: int, pver_bit: int,
                 reject_mask: int, refused_mask: int, proer: int, clr_err_reg: int | None,
                 clr_err_all: int | None, status_reg: int, busy_pflash: int | None = None,
                 busy_dflash: tuple[tuple[int, int], ...] | None = None, load_lo: int, load_hi: int,
                 pflash_burst: int, dflash_burst: int,
                 disable_protection_keys: dict[str, tuple[int, int]]) -> None:
        self.cmd_base = cmd_base
        self.err_reg = err_reg
        self.err_name = err_name
        self.ever = 1 << ever_bit
        self.pver = 1 << pver_bit
        self.reject_mask = reject_mask          # OPER, SQER and PROER: the command was rejected, so there is no result
        self.refused_mask = refused_mask        # SQER and PROER: the command never started
        self.proer = proer
        self.clr_err_reg = clr_err_reg
        self.clr_err_all = clr_err_all
        self.status_reg = status_reg
        # On TC3xx these are the busy bits in the status register. busy_pflash is
        # one mask for PFLASH. busy_dflash is a tuple of (lowest address, bits)
        # pairs for DFLASH, ordered from the highest range down.
        self.busy_pflash = busy_pflash
        self.busy_dflash = busy_dflash
        # Load Page takes 64 bits as two 32-bit writes. TC3xx takes the low word at
        # 0x55F0 and then the high word at 0x55F4. TC4xx takes both at 0x55F4.
        self.load_lo = load_lo
        self.load_hi = load_hi
        # A Write Burst covers 8 PFLASH pages (256 B) on TC3xx and 16 (512 B) on
        # TC4xx. On DFLASH it covers 4 pages (32 B) on both.
        self.pflash_burst = pflash_burst
        self.dflash_burst = dflash_burst
        # For Disable Protection, this maps "pflash" and "dflash" to the UCB
        # selector and to the hf_protect bit that confirms the protection is off.
        self.disable_protection_keys = disable_protection_keys


class FamilyLayout:
    """Where a family keeps its UCBs and DFLASH, and how tcprog treats them.

    UCB index N of a range in `ucb_ranges` sits at the range base plus N * ucb_size.
    The ORIG confirmation word of a UCB is at offset confirm_off. Its COPY lives
    copy_off bytes later, with the word at offset copy_confirm_off. A copy_off of 0
    means the COPY is in the same UCB.

    `ucb_indices` maps the UCBs that the `ucb` command reads to their index in the
    first range. The BMHDs come first, named bmhd0 and up. `ucb_names` gives names
    to (range, index) pairs for prompts, and `ucb_name_format` formats the name of
    any other UCB. `dflash_span` is the (lo, hi) address window that the program
    path treats as DFLASH.

    `profile` is the register profile and `driver` the flash driver class. When
    `pflash_write_needs_halt` is set, CPU0 is halted for PFLASH program and erase.
    `pflash_bmhd_addrs` lists the BMHDs that a family keeps in PFLASH instead of in
    UCBs. On TC2xx each is 32 bytes and the device evaluates them in this order.
    `prodis` maps a UCB pair to its Disable Protection bit in hf_protect, which
    TC3xx uses. `identity_register` names the register that the family's id_addr
    points at: "chipid" for SCU_CHIPID or "jtagid" for CBS_JTAGID. `cpu0_pc_reg` is
    the CPU0 PC register, which tcprog reads to confirm a halt.

    `has_wordline_page_verify` is set when the flash has Verify Erased for a single
    wordline and a single page, as TC3xx and TC4xx do. TC2xx lacks them, so there
    the blank-check works by logical sector only, and the read ECC tells blank
    PFLASH pages from programmed ones. `pflash_bank_sectors` lists the PFLASH
    logical sector sizes from the start of each bank, for a family where they are
    not all 16 KiB (TC2xx)."""
    def __init__(self, *, name: str, ucb_size: int, confirm_off: int, copy_off: int,
                 copy_confirm_off: int, ucb_indices: dict[str, int],
                 ucb_names: dict[tuple[int, int], str], ucb_name_format: str,
                 ucb_ranges: tuple[AddrRange, ...], dflash_span: Span, dflash_log_sector: int,
                 profile: FlashProfile, driver: "type[DmuFlash]",
                 pflash_write_needs_halt: bool = False, pflash_bmhd_addrs: tuple[int, ...] = (),
                 prodis: dict[str, int] | None = None, identity_register: str = "chipid",
                 cpu0_pc_reg: int | None = None, has_wordline_page_verify: bool = True,
                 pflash_bank_sectors: tuple[tuple[int, int | None], ...] | None = None,
                 pflash_blankcheck_needs_halt: bool = False,
                 erased_ucb_stops_boot: bool = False) -> None:
        self.name = name
        self.ucb_size = ucb_size
        self.confirm_off = confirm_off
        self.copy_off = copy_off
        self.copy_confirm_off = copy_confirm_off
        self.ucb_indices = ucb_indices
        self.ucb_names = ucb_names
        self.ucb_name_format = ucb_name_format
        # The UCB windows as (base, size) pairs. One erase command covers at most
        # one UCB.
        self.ucb_ranges = ucb_ranges
        # The DFLASH address window (lo, hi) and its logical sector size. PFLASH
        # sits at 0x80... and 0xA0... with 16 KiB logical sectors on both TC3xx and
        # TC4xx, and the DFLASH page is 8 B on both.
        self.dflash_span = dflash_span
        self.dflash_log_sector = dflash_log_sector
        self.profile = profile
        self.driver = driver
        self.pflash_write_needs_halt = pflash_write_needs_halt
        self.pflash_bmhd_addrs = pflash_bmhd_addrs
        self.prodis = prodis or {}
        self.identity_register = identity_register
        self.cpu0_pc_reg = cpu0_pc_reg
        self.has_wordline_page_verify = has_wordline_page_verify
        self.pflash_bank_sectors = pflash_bank_sectors
        # Verify Erased on PFLASH stops a running application, so tcprog halts
        # CPU0 for the PFLASH blank-check.
        self.pflash_blankcheck_needs_halt = pflash_blankcheck_needs_halt
        # TC2xx keeps each configuration in one UCB, with its copies inside that
        # UCB. From its erase until programming ends, the UCB is errored, and a
        # reset in that window stops the part from booting. TC3xx and TC4xx keep
        # ORIG and COPY in separate UCBs.
        self.erased_ucb_stops_boot = erased_ucb_stops_boot


def is_pflash(addr: int) -> bool:
    return (addr & 0xFE000000) in (0x80000000, 0xA0000000)


def is_dflash(addr: int, layout: FamilyLayout) -> bool:
    """Returns True if addr lies in the family's DFLASH window.

    The window is 0xAFxxxxxx on TC3xx and 0xAExxxxxx on TC4xx."""
    lo, hi = layout.dflash_span
    return lo <= addr < hi


def is_ucb(addr: int, layout: FamilyLayout) -> bool:
    return any(base <= addr < base + size for base, size in layout.ucb_ranges)
