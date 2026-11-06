# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""What every flash family shares: the command bytes, page, wordline and
logical sector sizes, the profile and layout classes, the address windows and
the flash errors."""
import os

from ..dap import DapError
from ..util import Fail


class ReadFailed(Fail):
    """A read that did not answer; addr is the first word or 1 KiB block that
    failed."""
    def __init__(self, addr):
        super().__init__("no response reading 0x%08X" % addr, os.EX_IOERR)
        self.addr = addr


class ProtectionRefused(DapError):
    """The flash controller refused a program or erase command with PROER, so
    it did not start. `flash_kind` is "pflash" or "dflash" when the range has a
    Disable Protection password option, else None."""
    def __init__(self, message, flash_kind=None):
        super().__init__(message)
        self.flash_kind = flash_kind


class VerifyRejected(DapError):
    """The flash controller refused a Verify Erased command (a protected range,
    for example); a transport fault is a plain DapError."""


# Fourth-cycle data of the Erase / Verify Erased command sequences (AA50
# address, AA58 count or 0, AAA8 0x80, AAA8 this value).
# SAFETY: the Verify-Erased commands are one nibble from Erase.
# 0x5F = Verify Erased Logical Sector Range (non-destructive, array unchanged).
# 0x58 = Verify Erased WL, one wordline (non-destructive).
# 0x56 = Verify Erased Page, one page (non-destructive).
# 0x50 = Erase Logical Sector Range (DESTRUCTIVE).
CMD_ERASE_LSR_C4 = 0x50
CMD_VERIFY_ERASED_LSR_C4 = 0x5F
CMD_VERIFY_ERASED_WL_C4 = 0x58
CMD_VERIFY_ERASED_PAGE_C4 = 0x56
# Fourth-cycle data of Write Page / Write Burst (AA50 address, AA58 0, AAA8
# 0xA0, AAA8 this value). A burst programs the whole aligned group that Load
# Page filled. With too little data, TC3xx programs the previous contents of
# the assembly buffer and TC4xx refuses the command (SQER).
CMD_WRITE_PAGE_C4 = 0xAA
CMD_WRITE_BURST_C4 = 0xA6
PFLASH_PAGE, DFLASH_PAGE = 32, 8
PFLASH_WORDLINE = 0x400             # 1 KiB on TC3xx and TC4xx, one DAP block
DFLASH_WORDLINE = 0x200             # DFLASH and UCBs, TC3xx and TC4xx
PFLASH_LOG_SECTOR = 0x4000          # 16 KiB logical sector, TC3xx and TC4xx

# Largest range one Erase Logical Sector Range may cover: PFLASH <= 512 KB,
# DFLASH <= 256 KB, a UCB range at most one UCB, all inside one physical sector
# or bank; the count is 8-bit.
# Chunks are aligned to these sizes, so they never straddle a physical sector
# (PFLASH physical sectors are 1 MB on TC3xx and 512 KB on TC4xx).
ERASE_MAX_PFLASH, ERASE_MAX_DFLASH = 512 * 1024, 256 * 1024


class FlashProfile:
    """Per-family parameters for the DMU command interface and its status/
    error registers. The command *sequences* are the same on TC2xx, TC3xx and
    TC4xx; the command base, the register map, the EVER/PVER bit positions and
    the burst sizes differ; the driver class (FamilyLayout.driver: Tc2Flash,
    Tc3Flash, Tc4Flash) decides how a command is waited for. The Disable Protection status
    register is the chip's hf_protect (device file).
    """
    def __init__(self, *, cmd_base, err_reg, err_name, ever_bit, pver_bit,
                 reject_mask, refused_mask, proer, clr_err_reg, clr_err_all, status_reg,
                 busy_pflash=None, busy_dflash=None, load_lo, load_hi,
                 pflash_burst, dflash_burst, disable_protection_keys):
        self.cmd_base = cmd_base
        self.err_reg = err_reg
        self.err_name = err_name
        self.ever = 1 << ever_bit
        self.pver = 1 << pver_bit
        self.reject_mask = reject_mask          # OPER | SQER | PROER (a reject, not an answer)
        self.refused_mask = refused_mask        # SQER | PROER: the command did not start
        self.proer = proer
        self.clr_err_reg = clr_err_reg
        self.clr_err_all = clr_err_all
        self.status_reg = status_reg
        # TC3xx: the status busy bits for PFLASH, and for DFLASH as
        # ((lowest address, bits), ...) from the highest range down.
        self.busy_pflash = busy_pflash
        self.busy_dflash = busy_dflash
        # Load-page offsets for 32-bit writes: TC3xx takes lo at 0x55F0 then hi
        # at 0x55F4; TC4 sends both to 0x55F4.
        self.load_lo = load_lo
        self.load_hi = load_hi
        # Write Burst size: TC3xx 8 PFLASH pages (256 B), TC4xx 16 (512 B);
        # DFLASH 4 pages (32 B) on both.
        self.pflash_burst = pflash_burst
        self.dflash_burst = dflash_burst
        # Disable Protection: per flash ("pflash" / "dflash") the UCB selector
        # and the hf_protect bit that confirms it.
        self.disable_protection_keys = disable_protection_keys


class FamilyLayout:
    """Where a family keeps its UCBs and DFLASH, and how tcprog treats it.

    UCB index N of range R in `ucb_ranges` sits at <range base> + N * ucb_size.
    A UCB's ORIG confirmation word is at +confirm_off; its COPY is the UCB
    copy_off later (0: the same UCB) with the word at +copy_confirm_off.
    `ucb_indices` maps the UCBs `ucb` reads (BMHDs first, as bmhd0..) to their
    index in the first range; `ucb_names` names (range, index) for prompts and
    `ucb_name_format` formats the rest. `dflash_span` is the (lo, hi) of the
    data flash the program path treats as DFLASH.

    `profile` is the register profile and `driver` the flash driver class, both
    None where tcprog does not drive the flash. `pflash_write_needs_halt`: CPU0
    is halted for PFLASH program/erase. `pflash_bmhd_addrs`: the BMHDs kept in
    PFLASH instead of UCBs (TC2xx, 32 bytes each, evaluated in order). `prodis`
    maps a UCB pair to its Disable Protection bit in hf_protect (TC3xx).
    `identity_register` names the register the family's id_addr points at
    ("chipid": SCU_CHIPID, "jtagid": CBS_JTAGID); `cpu0_pc_reg` is the CPU0 PC
    register read to confirm a halt.

    `has_wordline_page_verify`: the flash has Verify Erased for a wordline and a
    page (TC3xx, TC4xx); without it (TC2xx) the blank-check works by logical
    sector only and PFLASH pages are told apart by the read ECC.
    `pflash_bank_sectors` gives PFLASH logical sector sizes from the start of
    each bank where they are not all 16 KiB (TC2xx)."""
    def __init__(self, *, name, ucb_size, confirm_off, copy_off, copy_confirm_off, ucb_indices,
                 ucb_names, ucb_name_format, ucb_ranges=None, dflash_span=None,
                 dflash_log_sector=None, profile=None, driver=None, pflash_write_needs_halt=False,
                 pflash_bmhd_addrs=(), prodis=None, identity_register="chipid", cpu0_pc_reg=None,
                 has_wordline_page_verify=True, pflash_bank_sectors=None, pflash_blankcheck_needs_halt=False,
                 erased_ucb_stops_boot=False):
        self.name = name
        self.ucb_size = ucb_size
        self.confirm_off = confirm_off
        self.copy_off = copy_off
        self.copy_confirm_off = copy_confirm_off
        self.ucb_indices = ucb_indices
        self.ucb_names = ucb_names
        self.ucb_name_format = ucb_name_format
        # UCB windows [(base, size)]; one erase command covers at most one UCB.
        self.ucb_ranges = ucb_ranges
        # DFLASH address window [lo, hi) and its logical-sector size. PFLASH is
        # 0x80/0xA0 and 16 KiB on both; the DFLASH page is 8 B on both.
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
        # Verify Erased on PFLASH stops a running application, so CPU0 is halted
        # for the PFLASH blank-check.
        self.pflash_blankcheck_needs_halt = pflash_blankcheck_needs_halt
        # One UCB per configuration, its copies inside it (TC2xx): between its
        # erase and the end of programming it is errored, and a reset then stops
        # the part booting. TC3xx/TC4xx keep ORIG and COPY in separate UCBs.
        self.erased_ucb_stops_boot = erased_ucb_stops_boot


def is_pflash(addr):
    return (addr & 0xFE000000) in (0x80000000, 0xA0000000)


def is_dflash(addr, layout):
    """True if addr is in this family's DFLASH window (TC3xx 0xAFxxxxxx, TC4
    0xAExxxxxx)."""
    lo, hi = layout.dflash_span
    return lo <= addr < hi


def is_ucb(addr, layout):
    return any(base <= addr < base + size for base, size in layout.ucb_ranges)
