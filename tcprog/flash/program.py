# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Writing an image.

This module builds the erase plan, runs the --erase changed compare, and then
erases, programs and verifies."""
from collections.abc import Iterable

from ..chips import Chip
from ..family.base import DFLASH_PAGE, PFLASH_PAGE, SectorRun, Segment, is_pflash
from ..image import FirmwareImage
from ..link import Link, LinkError
from ..util import EX_VERIFY, Fail, Progress, log
from .driver import DmuFlash
from .geometry import (
    blankcheck_geometry,
    logical_sectors,
    merge_spans,
    plan_sector_count,
    sector_runs,
)
from .read import read_region, read_region_blankcheck
from .registry import flash_driver


def image_sector_runs(chip: Chip, image: FirmwareImage) -> list[SectorRun]:
    """Returns the logical sectors that a write of `image` erases.

    The result is a list of (first logical sector, count, logical sector size)
    runs. Each logical sector appears once, even if several segments share it.
    Raises ValueError for a segment that the device map does not place in PFLASH,
    DFLASH or a UCB, so such a write is refused before anything is erased."""
    sectors = []
    for segment in image.segments:
        kind = chip.kind_at(segment.addr)
        if kind not in ("pflash", "dflash", "ucb"):
            raise ValueError("segment 0x%08X..0x%08X is %s, not PFLASH, DFLASH or a UCB; "
                             "tcprog only writes flash" % (segment.addr, segment.end, kind))
        try:
            sectors += logical_sectors(chip, segment.addr, len(segment.data))
        except ValueError as error:
            raise ValueError("segment 0x%08X..0x%08X: %s" % (segment.addr, segment.end, error))
    return sector_runs(sectors)


def _page_map(segments: Iterable[Segment], page: int) -> dict[int, bytes]:
    """Splits page-aligned (address, bytes) segments into a dict that maps each
    page address to the bytes of that page."""
    return {addr + off: bytes(data[off:off + page])
            for addr, data in segments for off in range(0, len(data), page)}


def _image_pages(image: FirmwareImage, lo: int, hi: int, page: int) -> list[Segment]:
    """Returns the pages that a write of `image` programs between lo and hi.

    Each piece is an (address, bytes) pair, padded with 0xFF to whole pages the
    same way DmuFlash.program pads a segment."""
    out = []
    for segment in image.segments:
        a, b = max(segment.addr, lo), min(segment.end, hi)
        if a >= b:
            continue
        base, end = a & ~(page - 1), (b + page - 1) & ~(page - 1)
        out.append((base, b"\xFF" * (a - base) + segment.data[a - segment.addr:b - segment.addr]
                    + b"\xFF" * (end - b)))
    return out


def unchanged_logical_sectors(dap: Link, chip: Chip, image: FirmwareImage,
                              plan: list[SectorRun]) -> set[int]:
    """Returns the addresses of the logical sectors in `plan` that already hold
    exactly what a write of `image` would leave there.

    That means the image's pages, padded the way program() pads them, and no other
    programmed page. This only reads: it uses the same blank-check and reads as
    --skip-blank. A logical sector with unreadable data counts as changed."""
    unchanged = set()
    for first, count, size in plan:
        if blankcheck_geometry(chip, first, count * size) is None:
            continue
        present, unreadable = read_region_blankcheck(dap, first, count * size, chip)
        page = PFLASH_PAGE if is_pflash(first) else DFLASH_PAGE
        present_pages = _page_map(present, page)
        for lo in range(first, first + count * size, size):
            hi = lo + size
            if any(a < hi and lo < b for a, b in unreadable):
                continue
            if ({addr: data for addr, data in present_pages.items() if lo <= addr < hi}
                    == _page_map(_image_pages(image, lo, hi, page), page)):
                unchanged.add(lo)
    return unchanged


def write_image(dap: Link, image: FirmwareImage, chip: Chip, plan: list[SectorRun], *,
                erase_changed: bool, verify: bool, show_progress: bool,
                progress_interval: float | None) -> DmuFlash:
    """Erases the planned logical sectors, then programs and verifies every segment.

    With erase_changed (--erase changed), the logical sectors are compared first,
    and those that already hold the image's data are neither erased nor
    programmed. show_progress and progress_interval work as in Progress. Returns the
    driver, whose `erased`, `programmed` and `unchanged` lists say what was done.
    Raises Fail when the write stops part way, with a message that says what was
    already done, and when the read-back differs from the image."""
    flash = flash_driver(dap, chip)
    try:
        segments_to_program = [(segment.addr, segment.data) for segment in image.segments]
        if erase_changed:
            unchanged = unchanged_logical_sectors(dap, chip, image, plan)
            total = plan_sector_count(plan)
            log("tcprog: %d of %d logical sector(s) unchanged; erasing and programming %d"
                % (len(unchanged), total, total - len(unchanged)), verbose=True)
            changed_plan, changed = [], []
            for first, count, size in plan:
                sectors = range(first, first + count * size, size)
                runs = merge_spans([(lo, lo + size) for lo in sectors if lo not in unchanged])
                flash.unchanged += merge_spans([(lo, lo + size) for lo in sectors
                                                if lo in unchanged])
                changed_plan += [(lo, (hi - lo) // size, size) for lo, hi in runs]
                changed += runs
            plan = changed_plan
            segments_to_program = [(max(addr, lo), data[max(addr, lo) - addr:min(addr + len(data), hi) - addr])
                                   for addr, data in segments_to_program for lo, hi in changed
                                   if max(addr, lo) < min(addr + len(data), hi)]
        flash.clear_status()
        flash.clear_errors()
        flash.erase_sector_runs(plan)
        done = 0
        log("tcprog: programming %d bytes in %d segment(s)"
            % (sum(len(data) for _, data in segments_to_program), len(segments_to_program)), verbose=True)
        with Progress("programmed", max(1, sum(len(data) for _, data in segments_to_program)), " bytes",
                      show_progress, progress_interval) as programming:
            for addr, data in segments_to_program:

                def on_progress(written: int, before: int = done) -> None:
                    programming.update(before + written)
                flash.program(addr, data, on_progress)
                done += len(data)
        flash.reset_to_read()
    except (LinkError, KeyboardInterrupt) as error:
        raise flash.stop_failure(error, "write")

    if verify:
        log("tcprog: verifying %d bytes" % image.total_bytes, verbose=True)
        mismatches = []
        for segment in image.segments:
            read_back = read_region(dap, segment.addr, len(segment.data))
            diffs = [i for i in range(len(read_back)) if read_back[i] != segment.data[i]]
            if diffs:
                first, last = diffs[0], diffs[-1]
                mismatches.append("%d byte(s) differ in 0x%08X..0x%08X (first at 0x%08X: "
                                  "wrote 0x%02X, read 0x%02X)"
                                  % (len(diffs), segment.addr + first, segment.addr + last + 1,
                                     segment.addr + first, segment.data[first], read_back[first]))
        if mismatches:
            raise Fail("verify mismatch: %s" % "; ".join(mismatches), EX_VERIFY)

    log("tcprog: wrote %d bytes, %s" % (image.total_bytes,
                                       "verified" if verify else "not verified"),
        verbose=True)
    return flash
