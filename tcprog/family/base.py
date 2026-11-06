# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""What every AURIX family shares as facts: page, wordline and logical sector sizes,
the protection bits every family uses the same way, the UCB confirmation codes,
the address shapes, and the profile and layout classes that each family module
fills in. Pure data: nothing here reads or writes a part."""
from typing import TypeAlias

# The address shapes used across tcprog.
Span: TypeAlias = tuple[int, int]               # (lo, hi), hi exclusive
AddrRange: TypeAlias = tuple[int, int]          # (base, size), e.g. one logical sector
SectorRun: TypeAlias = tuple[int, int, int]     # (first, count, size): count logical sectors of one size
Segment: TypeAlias = tuple[int, bytes]          # (addr, data) read from the part
SectorState: TypeAlias = tuple[int, int, bool]  # (address, size, blank) of one logical sector

PFLASH_PAGE, DFLASH_PAGE = 32, 8
PFLASH_WORDLINE = 0x400             # 1 KiB on TC3xx and TC4xx, the size of one DAP block
DFLASH_WORDLINE = 0x200             # DFLASH and UCBs on TC3xx and TC4xx
PFLASH_LOG_SECTOR = 0x4000          # the 16 KiB logical sector of TC3xx and TC4xx

# The confirmation codes. 0x43211234 means UNLOCKED on all three families. Any
# value other than UNLOCKED or CONFIRMED counts as ERRORED, and that includes the
# erased value.
UNLOCKED, CONFIRMED, ERASED = 0x43211234, 0x57B5327F, 0x00000000

# Bits of the protection words that the next boot validation compares. TC2xx and
# TC3xx use the same bits. RPRO is bit 31 of the PFLASH and DFLASH words.
# DBGIFLCK and OCDSDIS are bits of the DBG word. DF_L is the DFLASH write
# protection, bit 0 of PROCONDF on TC3xx.
RPRO, DF_L, OCDSDIS, DBGIFLCK = 1 << 31, 1 << 0, 1 << 0, 1 << 1

# The watchdogs stop while OCDS is enabled (OEN, bit 0 of CBS_OSTATE), unless
# WDTSUS (bit 7) is set, which keeps them running under OCDS. In a watchdog's
# status register, DS (bit 3) is set while the watchdog is disabled. TC2xx and
# TC3xx use the same bits.
OSTATE_OEN, OSTATE_WDTSUS, WDT_SR_DS = 1 << 0, 1 << 7, 1 << 3


class FlashProfile:
    """The parameters of one family's flash command interface and its status and
    error registers.

    The command sequences are the same on TC2xx, TC3xx and TC4xx. What differs is
    the command base, the register map, the positions of the EVER and PVER bits and
    the burst sizes. The family's flash driver class (tcprog.flash.registry) decides
    how to wait for a command. The register that shows whether
    Disable Protection is in effect is the chip's hf_protect, from the device file.
    """
    def __init__(self, *, cmd_base: int, err_reg: int, err_name: str, ever_bit: int, pver_bit: int,
                 reject_mask: int, refused_mask: int, proer: int, clr_err_reg: int | None,
                 clr_err_all: int | None, status_reg: int, busy_pflash: int | None = None,
                 busy_dflash: tuple[tuple[int, int], ...] | None = None, load_lo: int, load_hi: int,
                 pflash_burst: int, dflash_burst: int,
                 disable_protection_keys: dict[str, tuple[int, int]],
                 page_mode_bits: tuple[int, int] | None = None) -> None:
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
        # The PFLASH and DFLASH page mode bits in the status register, which the
        # driver waits for after Enter Page Mode. None where it does not wait.
        self.page_mode_bits = page_mode_bits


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

    `profile` is the register profile. When `pflash_write_needs_halt` is set,
    CPU0 is halted for PFLASH program and erase.
    `pflash_bmhd_addrs` lists the BMHDs that a family keeps in PFLASH instead of in
    UCBs. On TC2xx each is 32 bytes and the device evaluates them in this order.
    `prodis` maps a UCB pair to its Disable Protection bit in hf_protect, which
    TC3xx uses. `identity_register` names the register that the family's id_addr
    points at: "chipid" for SCU_CHIPID or "jtagid" for CBS_JTAGID. `cpu0_pc_reg` is
    the CPU0 PC register, which tcprog reads to confirm a halt. `ocds_state_reg` is
    CBS_OSTATE, and `watchdog_status_regs` maps each watchdog that runs while CPU0
    is halted at reset to its status register; after a halt tcprog reads them to
    check that the watchdogs are suspended.

    `has_wordline_page_verify` is set when the flash has Verify Erased for a single
    wordline and a single page, as TC3xx and TC4xx do. TC2xx lacks them, so there
    the blank-check works by logical sector only, and the read ECC tells blank
    PFLASH pages from programmed ones. `pflash_bank_sectors` lists the PFLASH
    logical sector sizes from the start of each bank, for a family where they are
    not all 16 KiB (TC2xx). `csrm_ucb_ranges` lists the UCB windows that only the
    CSRM command interface programs (TC4xx UCB1); by default only the CSRM CPU may
    use that interface, so a write there from the host side is expected to fail.

    `debug_lock_name` names the setting that locks the debug interface, for the
    "debug-locked" messages. `unlock_not_reached_text` replaces the shared reason
    when an unlock never reached the startup dialogue (TC4xx, where the firmware
    ignores the key unless the lock setting allows a tool password)."""
    def __init__(self, *, name: str, ucb_size: int, confirm_off: int, copy_off: int,
                 copy_confirm_off: int, ucb_indices: dict[str, int],
                 ucb_names: dict[tuple[int, int], str], ucb_name_format: str,
                 ucb_ranges: tuple[AddrRange, ...], dflash_span: Span, dflash_log_sector: int,
                 profile: FlashProfile,
                 pflash_write_needs_halt: bool = False, pflash_bmhd_addrs: tuple[int, ...] = (),
                 prodis: dict[str, int] | None = None, identity_register: str = "chipid",
                 cpu0_pc_reg: int | None = None, has_wordline_page_verify: bool = True,
                 pflash_bank_sectors: tuple[tuple[int, int | None], ...] | None = None,
                 pflash_blankcheck_needs_halt: bool = False,
                 erased_ucb_stops_boot: bool = False,
                 csrm_ucb_ranges: tuple[AddrRange, ...] = (),
                 debug_lock_name: str = "DBGIFLCK",
                 unlock_not_reached_text: str | None = None,
                 ocds_state_reg: int | None = None,
                 watchdog_status_regs: dict[str, int] | None = None) -> None:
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
        self.csrm_ucb_ranges = csrm_ucb_ranges
        self.debug_lock_name = debug_lock_name
        self.unlock_not_reached_text = unlock_not_reached_text
        self.ocds_state_reg = ocds_state_reg
        self.watchdog_status_regs = watchdog_status_regs or {}


def is_pflash(addr: int) -> bool:
    return (addr & 0xFE000000) in (0x80000000, 0xA0000000)


def is_dflash(addr: int, layout: FamilyLayout) -> bool:
    """Returns True if addr lies in the family's DFLASH window.

    The window is 0xAFxxxxxx on TC3xx and 0xAExxxxxx on TC4xx."""
    lo, hi = layout.dflash_span
    return lo <= addr < hi


def is_ucb(addr: int, layout: FamilyLayout) -> bool:
    return any(base <= addr < base + size for base, size in layout.ucb_ranges)
