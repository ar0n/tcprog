# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Logical sectors and the blank-check geometry of an address range."""
from collections.abc import Iterable

from ..chips import Chip, noncached_alias
from ..family import family_layout, is_supported_family
from ..family.base import (
    DFLASH_PAGE,
    DFLASH_WORDLINE,
    PFLASH_LOG_SECTOR,
    PFLASH_PAGE,
    PFLASH_WORDLINE,
    AddrRange,
    FamilyLayout,
    SectorRun,
    Span,
    is_dflash,
    is_pflash,
    is_ucb,
)
from ..link import BLOCK_SIZE


def _log_sector_size(addr: int, layout: FamilyLayout, chip: Chip | None = None) -> int | None:
    """Returns the logical sector size of the flash that addr lies in.

    PFLASH logical sectors are 16 KiB, except on TC2xx, where the bank layout gives
    the size. A UCB address gets the size of one UCB, and the rest of DFLASH gets
    the family's DFLASH logical sector. Returns None if addr is in none of these.
    Raises ValueError for TC2xx PFLASH when the part's device file gives no PFLASH
    bank size."""
    if is_pflash(addr):
        if layout.pflash_bank_sectors is None:
            return PFLASH_LOG_SECTOR
        return _bank_sector_size(addr, layout.pflash_bank_sectors, layout, chip)
    if is_ucb(addr, layout):
        return layout.ucb_size
    if is_dflash(addr, layout):
        return layout.dflash_log_sector
    return None


def _bank_sector_size(addr: int, bank_sectors: tuple[tuple[int, int | None], ...],
                      layout: FamilyLayout, chip: Chip | None) -> int:
    """Returns the size of the PFLASH logical sector at addr.

    The family lists the sector sizes from the start of a bank (bank_sectors). The
    part gives where its banks start (pflash_banks), or else its bank size."""
    if chip is None or not chip.pflash_bank_size:
        raise ValueError("%s has no PFLASH logical sector layout in its device file"
                         % (chip.name if chip is not None else layout.name))
    bank = chip.pflash_bank_size
    addr = noncached_alias(addr)
    starts = [base for base in chip.pflash_banks if base <= addr]
    offset = addr - starts[-1] if starts else (addr - 0xA0000000) % bank
    start = 0
    for size, count in bank_sectors:
        if count is None or offset < start + size * count:
            return size
        start += size * count
    raise ValueError("no PFLASH logical sector at 0x%08X" % addr)


def logical_sectors(chip: Chip, addr: int, length: int) -> list[AddrRange]:
    """Returns the logical sectors that cover length bytes from addr.

    Each sector is an (address, size) pair. On TC2xx PFLASH the size can change
    from one sector to the next. Raises ValueError if part of the range is not
    PFLASH, DFLASH or a UCB."""
    layout = family_layout(chip.family)
    out: list[AddrRange] = []
    at, end = addr, addr + length
    while at < end:
        size = _log_sector_size(at, layout, chip)
        if size is None:
            raise ValueError("0x%08X is not PFLASH, DFLASH or a UCB" % at)
        first = at & ~(size - 1)
        out.append((first, size))
        at = first + size
    return out


def sector_runs(sectors: Iterable[AddrRange]) -> list[SectorRun]:
    """Groups logical sectors into runs of adjacent sectors of equal size.

    Takes (address, size) pairs and returns sorted (first, count, size) runs that
    hold each sector once."""
    runs: list[list[int]] = []
    for addr, size in sorted(set(sectors)):
        if runs and runs[-1][2] == size and runs[-1][0] + runs[-1][1] * size == addr:
            runs[-1][1] += 1
        else:
            runs.append([addr, 1, size])
    return [(first, count, size) for first, count, size in runs]


def plan_spans(plan: Iterable[SectorRun]) -> list[Span]:
    """Returns the (lo, hi) span of each run of an erase plan."""
    return [(first, first + count * size) for first, count, size in plan]


def plan_sector_count(plan: Iterable[SectorRun]) -> int:
    """Returns the number of logical sectors in an erase plan."""
    return sum(count for _, count, _ in plan)


def plan_sectors(plan: Iterable[SectorRun]) -> list[AddrRange]:
    """Returns each logical sector of an erase plan as an (address, size) pair."""
    return [(first + n * size, size) for first, count, size in plan for n in range(count)]


def block_span(addr: int, length: int) -> Span:
    """Returns the start and end of the whole DAP blocks that cover length bytes
    from addr. The end is exclusive."""
    return addr & ~(BLOCK_SIZE - 1), (addr + length + BLOCK_SIZE - 1) & ~(BLOCK_SIZE - 1)


def merge_spans(spans: Iterable[Span]) -> list[Span]:
    """Merges sorted (lo, hi) spans that touch into longer ones and returns them."""
    out: list[Span] = []
    for lo, hi in spans:
        if out and out[-1][1] == lo:
            out[-1] = (out[-1][0], hi)
        else:
            out.append((lo, hi))
    return out


def blankcheck_geometry(chip: Chip | None, addr: int,
                        length: int) -> tuple[int | None, int | None] | None:
    """Returns the (wordline, page) sizes that the Verify Erased commands use for
    the flash holding length bytes from addr.

    Returns None where there is no hardware blank-check. That covers anything other
    than PFLASH, DFLASH and the UCBs, a PFLASH whose logical sector layout is not
    known, and the TC2xx UCBs. The logical sectors themselves come from
    logical_sectors(). TC2xx has no Verify Erased for a wordline or a page, so
    there both sizes are None."""
    if chip is None or not is_supported_family(chip.family):
        return None
    layout = family_layout(chip.family)
    kind = chip.kind_at(addr)
    if chip.kind_at(addr + length - 1) != kind:
        return None
    fine = layout.has_wordline_page_verify
    if kind == "pflash" and is_pflash(addr):
        if layout.pflash_bank_sectors is not None and not chip.pflash_bank_size:
            return None
        return (PFLASH_WORDLINE, PFLASH_PAGE) if fine else (None, None)
    if kind == "ucb" and is_ucb(addr, layout):
        return (DFLASH_WORDLINE, DFLASH_PAGE) if fine else None
    if kind == "dflash" and is_dflash(addr, layout) and is_dflash(addr + length - 1, layout):
        return (DFLASH_WORDLINE, DFLASH_PAGE) if fine else (None, None)
    return None
