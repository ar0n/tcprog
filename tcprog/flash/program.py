# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Writing an image: the erase plan, the --erase changed compare, erase,
program and verify."""
from ..dap import DapError
from ..util import EX_VERIFY, Fail, Progress, log
from .base import DFLASH_PAGE, PFLASH_PAGE, is_pflash
from .geometry import blankcheck_geometry, logical_sectors, merge_spans, sector_runs
from .read import read_region, read_region_blankcheck
from .registry import flash_driver


def image_sector_runs(chip, image):
    """The logical sector ranges a write of `image` erases, as [(first logical
    sector, count, logical sector size)], each logical sector once even if
    several segments share it. Raises ValueError
    for a segment that is not PFLASH, DFLASH or a UCB in the device map, so a
    write is refused before anything is erased."""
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


def _page_map(segments, page):
    """{page address: page bytes} of page-aligned (addr, bytes) segments."""
    return {addr + off: bytes(data[off:off + page])
            for addr, data in segments for off in range(0, len(data), page)}


def _image_pages(image, lo, hi, page):
    """The pages a write of `image` programs inside [lo, hi), padded with 0xFF to
    whole pages the way DmuFlash.program pads a segment. -> [(addr, bytes)]"""
    out = []
    for segment in image.segments:
        a, b = max(segment.addr, lo), min(segment.end, hi)
        if a >= b:
            continue
        base, end = a & ~(page - 1), (b + page - 1) & ~(page - 1)
        out.append((base, b"\xFF" * (a - base) + segment.data[a - segment.addr:b - segment.addr]
                    + b"\xFF" * (end - b)))
    return out


def unchanged_logical_sectors(dap, chip, image, plan):
    """The logical sectors of `plan` that already hold exactly what a write of
    `image` leaves there: its pages, padded as program() pads them, and no other
    programmed page. -> {logical sector address}. Read-only: the --skip-blank
    blank-check and reads; a logical sector with unreadable data counts as
    changed."""
    unchanged = set()
    for first, count, size in plan:
        if blankcheck_geometry(chip, first, count * size) is None:
            continue
        present_pages, unreadable = read_region_blankcheck(dap, first, count * size, chip)
        page = PFLASH_PAGE if is_pflash(first) else DFLASH_PAGE
        present_pages = _page_map(present_pages, page)
        for lo in range(first, first + count * size, size):
            hi = lo + size
            if any(a < hi and lo < b for a, b in unreadable):
                continue
            if ({addr: data for addr, data in present_pages.items() if lo <= addr < hi}
                    == _page_map(_image_pages(image, lo, hi, page), page)):
                unchanged.add(lo)
    return unchanged


def write_image(dap, image, args, chip, plan):
    """Erase the planned logical sectors, program and verify every segment. With
    --erase changed, logical sectors that already hold the image's data are
    compared first and then neither erased nor programmed. -> the driver, whose
    `erased`/`programmed`/`unchanged` say what was done. Raises Fail when it
    stops part way (saying what was already done) or when the read-back differs."""
    flash = flash_driver(dap, chip)
    try:
        segments_to_program = [(segment.addr, segment.data) for segment in image.segments]
        if args.erase == "changed":
            unchanged = unchanged_logical_sectors(dap, chip, image, plan)
            total = sum(count for _, count, _ in plan)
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
                      (args.progress or args.progress_interval) and not args.quiet,
                      args.progress_interval) as programming:
            for addr, data in segments_to_program:

                def on_progress(written, before=done):
                    programming.update(before + written)
                flash.program(addr, data, on_progress)
                done += len(data)
        flash.reset_to_read()
    except (DapError, KeyboardInterrupt) as error:
        raise flash.stop_failure(error, "write")

    if not args.no_verify:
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
                                       "not verified" if args.no_verify else "verified"),
        verbose=True)
    return flash
