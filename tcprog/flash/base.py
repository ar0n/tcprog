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
    it did not start. `flash` is "pflash" or "dflash" when the range has a
    Disable Protection password option, else None."""
    def __init__(self, message, flash=None):
        super().__init__(message)
        self.flash = flash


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
    def __init__(self, *, cmd_base, err, err_name, ever_bit, pver_bit,
                 reject_mask, refused_mask, proer, clr_err, clr_err_all, status,
                 busy_pflash=None, busy_dflash=None, load_lo, load_hi,
                 pflash_burst, dflash_burst, dp_selector):
        self.cmd_base = cmd_base
        self.err = err
        self.err_name = err_name
        self.ever = 1 << ever_bit
        self.pver = 1 << pver_bit
        self.reject_mask = reject_mask          # OPER | SQER | PROER (a reject, not an answer)
        self.refused_mask = refused_mask        # SQER | PROER: the command did not start
        self.proer = proer
        self.clr_err = clr_err
        self.clr_err_all = clr_err_all
        self.status = status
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
        self.dp_selector = dp_selector


class FamilyLayout:
    """Where a family keeps its UCBs and DFLASH, and how tcprog treats it.

    UCB index N of window W sits at <window base> + N * ucb_size. A UCB's ORIG
    confirmation word is at +confirm_off; its COPY is the UCB copy_off later
    (0: the same UCB) with the word at +copy_confirm_off. `ucbs` maps the UCBs
    `ucb` reads (BMHDs first, as bmhd0..) to their index in the first window;
    `ucb_names` names (window, index) for prompts, `ucb_unnamed` formats the
    rest. `flash` is the DMU profile and `driver` the flash driver class, both
    None where tcprog does not drive the flash; `halt_for_pflash` halts CPU0
    for PFLASH program/erase. `pflash_bmhds` are the addresses of the BMHDs
    kept in PFLASH instead of UCBs (TC2xx, 32 bytes each, evaluated in order); `prodis` maps a UCB pair to its
    Disable Protection bit in hf_protect (TC3xx). `identity` names the identity
    register the family's id_addr points at ("chipid": SCU_CHIPID, "jtagid":
    CBS_JTAGID); `cpu0_pc` is the CPU0 PC register read to confirm a halt.
    `fine_verify`: the flash has Verify Erased for a wordline and a page
    (TC3xx, TC4xx); without it (TC2xx) the blank-check works by logical sector
    only and PFLASH pages are told apart by the read ECC. `pflash_bank_sectors`
    gives PFLASH logical sector sizes from the start of each bank where they are
    not all 16 KiB (TC2xx)."""
    def __init__(self, *, name, ucb_size, confirm_off, copy_off, copy_confirm_off, ucbs,
                 ucb_names, ucb_unnamed, ucb_windows=None, dflash_window=None,
                 dflash_log_sector=None, flash=None, driver=None, halt_for_pflash=False,
                 pflash_bmhds=(), prodis=None, identity="chipid", cpu0_pc=None,
                 fine_verify=True, pflash_bank_sectors=None, pflash_blankcheck_halts=False,
                 single_copy_ucbs=False):
        self.name = name
        self.ucb_size = ucb_size
        self.confirm_off = confirm_off
        self.copy_off = copy_off
        self.copy_confirm_off = copy_confirm_off
        self.ucbs = ucbs
        self.ucb_names = ucb_names
        self.ucb_unnamed = ucb_unnamed
        # UCB windows [(base, size)]; one erase command covers at most one UCB.
        self.ucb_windows = ucb_windows
        # DFLASH address window [lo, hi) and its logical-sector size. PFLASH is
        # 0x80/0xA0 and 16 KiB on both; the DFLASH page is 8 B on both.
        self.dflash_window = dflash_window
        self.dflash_log_sector = dflash_log_sector
        self.flash = flash
        self.driver = driver
        self.halt_for_pflash = halt_for_pflash
        self.pflash_bmhds = pflash_bmhds
        self.prodis = prodis or {}
        self.identity = identity
        self.cpu0_pc = cpu0_pc
        self.fine_verify = fine_verify
        self.pflash_bank_sectors = pflash_bank_sectors
        # Verify Erased on PFLASH stops a running application, so CPU0 is halted
        # for the PFLASH blank-check.
        self.pflash_blankcheck_halts = pflash_blankcheck_halts
        # One UCB per configuration, its copies inside it (TC2xx): between its
        # erase and the end of programming it is errored, and a reset then stops
        # the part booting. TC3xx/TC4xx keep ORIG and COPY in separate UCBs.
        self.single_copy_ucbs = single_copy_ucbs


def is_pflash(addr):
    return (addr & 0xFE000000) in (0x80000000, 0xA0000000)


def is_dflash(addr, layout):
    """True if addr is in this family's DFLASH window (TC3xx 0xAFxxxxxx, TC4
    0xAExxxxxx)."""
    lo, hi = layout.dflash_window
    return lo <= addr < hi


def is_ucb(addr, layout):
    return any(base <= addr < base + size for base, size in layout.ucb_windows)
