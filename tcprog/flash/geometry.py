# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Logical sectors and the blank-check geometry of an address range."""
from ..chips import noncached_alias
from ..dap import Dap
from .base import (DFLASH_PAGE, DFLASH_WORDLINE, PFLASH_LOG_SECTOR, PFLASH_PAGE, PFLASH_WORDLINE,
                   is_dflash, is_pflash, is_ucb)
from .registry import driven_layout, drives


def _log_sector_size(addr, layout, chip=None):
    """Logical-sector size for the flash addr lives in: 16 KiB PFLASH (TC2xx:
    from the bank layout), one UCB for a UCB address, the family's DFLASH sector
    for the rest of DFLASH, or None if addr is neither. Raises ValueError for
    TC2xx PFLASH of a part whose device file gives no PFLASH bank size."""
    if is_pflash(addr):
        if layout.pflash_bank_sectors is None:
            return PFLASH_LOG_SECTOR
        return _bank_sector_size(addr, layout, chip)
    if is_ucb(addr, layout):
        return layout.ucb_size
    if is_dflash(addr, layout):
        return layout.dflash_log_sector
    return None


def _bank_sector_size(addr, layout, chip):
    """The size of the PFLASH logical sector at addr, from the family's sizes
    from the start of a bank and the part's bank starts (pflash_banks) or bank
    size."""
    bank = chip.pflash_bank_size if chip is not None else None
    if not bank:
        name = chip.name if chip is not None else layout.name
        raise ValueError("%s has no PFLASH logical sector layout in its device file"
                         % name)
    addr = noncached_alias(addr)
    starts = [base for base in chip.pflash_banks if base <= addr]
    if starts:
        offset = addr - starts[-1]
    else:
        offset = (addr - 0xA0000000) % bank
    start = 0
    for size, count in layout.pflash_bank_sectors:
        if count is None or offset < start + size * count:
            return size
        start += size * count
    raise ValueError("no PFLASH logical sector at 0x%08X" % addr)


def logical_sectors(chip, addr, length):
    """The logical sectors covering [addr, addr+length) as [(address, size)].
    Sizes may differ from one sector to the next (TC2xx PFLASH). Raises
    ValueError if part of the range is not PFLASH, DFLASH or a UCB."""
    layout = driven_layout(chip.family)
    out, at, end = [], addr, addr + length
    while at < end:
        size = _log_sector_size(at, layout, chip)
        if size is None:
            raise ValueError("0x%08X is not PFLASH, DFLASH or a UCB" % at)
        first = at & ~(size - 1)
        out.append((first, size))
        at = first + size
    return out


def sector_runs(sectors):
    """Logical sectors [(address, size)] as runs [(first, count, size)] of equal
    size, sorted, each sector once."""
    runs: list[list[int]] = []
    for addr, size in sorted(set(sectors)):
        if runs and runs[-1][2] == size and runs[-1][0] + runs[-1][1] * size == addr:
            runs[-1][1] += 1
        else:
            runs.append([addr, 1, size])
    return [tuple(run) for run in runs]


def _flash_sectors(addr, length, sector):
    """(first_sector_addr, count) of the logical sectors of size `sector` that
    cover [addr, addr+length)."""
    first = addr & ~(sector - 1)
    last = (addr + length - 1) & ~(sector - 1)
    return first, (last - first) // sector + 1


def block_span(addr, length):
    """[start, end) of the whole DAP blocks covering [addr, addr+length)."""
    return addr & ~(Dap.BLOCK - 1), (addr + length + Dap.BLOCK - 1) & ~(Dap.BLOCK - 1)


def merge_runs(spans):
    """Merge sorted (lo, hi) spans that touch into longer runs. -> [(lo, hi)]."""
    out: list[tuple[int, int]] = []
    for lo, hi in spans:
        if out and out[-1][1] == lo:
            out[-1] = (out[-1][0], hi)
        else:
            out.append((lo, hi))
    return out


def blankcheck_geometry(chip, addr, length):
    """(wordline, page) of the flash [addr, addr+length) lies in, for the Verify
    Erased commands, or None where there is no hardware blank-check: anything
    but PFLASH, DFLASH and the UCBs, a PFLASH whose logical sector layout is not
    known, and the TC2xx UCBs. The logical sectors come from logical_sectors().
    Without Verify Erased for a wordline and a page (TC2xx) both are None."""
    if chip is None or not drives(chip.family):
        return None
    layout = driven_layout(chip.family)
    kind = chip.kind_at(addr)
    if chip.kind_at(addr + length - 1) != kind:
        return None
    fine = layout.fine_verify
    if kind == "pflash" and is_pflash(addr):
        if layout.pflash_bank_sectors is not None and not chip.pflash_bank_size:
            return None
        return (PFLASH_WORDLINE, PFLASH_PAGE) if fine else (None, None)
    if kind == "ucb" and is_ucb(addr, layout):
        return (DFLASH_WORDLINE, DFLASH_PAGE) if fine else None
    if kind == "dflash" and is_dflash(addr, layout) and is_dflash(addr + length - 1, layout):
        return (DFLASH_WORDLINE, DFLASH_PAGE) if fine else (None, None)
    return None
