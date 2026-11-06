# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Flash reads.

A read can be exact, sparse, page by page, or guided by the hardware blank-check."""
from collections.abc import Callable, Iterable, Sequence

from ..chips import Chip
from ..family import family_layout
from ..family.base import PFLASH_PAGE, SectorState, Segment, Span
from ..link import BLOCK_SIZE, Link, LinkError
from ..util import Fail
from .base import OnDoneTotal, OnProgress, ReadFailed, VerifyRejected
from .geometry import blankcheck_geometry, block_span, logical_sectors, merge_spans
from .registry import flash_driver


def _first_failing(dap: Link, blocks: Sequence[int]) -> int:
    """Returns the first of the 1 KiB blocks that does not answer a read on its own.

    After a missed read the target needs the connect handshake again, so this
    reconnects first and again after the failing read."""
    dap.connect()
    for block in blocks:
        try:
            dap.read_block(block)
        except LinkError:
            dap.connect()
            return block
    return blocks[0]


def read_region(dap: Link, addr: int, length: int, on_progress: OnProgress | None = None) -> bytes:
    """Reads exactly length bytes from addr and never reads past the end.

    Erased cells fail the read ECC, so reading on into the erased tail of a partly
    programmed block would fail. The whole blocks inside the range are read in
    batches, and the uneven ends word by word. After each step, on_progress
    receives the address read up to so far."""
    end = addr + length
    lo = (addr + BLOCK_SIZE - 1) & ~(BLOCK_SIZE - 1)   # first block fully inside
    hi = end & ~(BLOCK_SIZE - 1)                       # end of the last such block
    if lo >= hi:
        out = read_words(dap, addr, length)[:length]
    else:
        out = read_words(dap, addr, lo - addr)
        if on_progress:
            on_progress(lo)
        blocks = list(range(lo, hi, BLOCK_SIZE))
        for index in range(0, len(blocks), dap.BLOCKS_PER_TRANSFER):
            group = blocks[index:index + dap.BLOCKS_PER_TRANSFER]
            try:
                out += dap.read_blocks(group)
            except LinkError:
                raise ReadFailed(_first_failing(dap, group))
            if on_progress:
                on_progress(blocks[min(index + dap.BLOCKS_PER_TRANSFER, len(blocks)) - 1] + BLOCK_SIZE)
        out += read_words(dap, hi, end - hi)
    if on_progress:
        on_progress(end)
    return bytes(out)[:length]


def read_region_sparse(dap: Link, addr: int, length: int, on_progress: OnProgress | None = None,
                       on_miss: Callable[[int], list[Segment]] | None = None) -> tuple[list[Segment], int]:
    """Reads length bytes from addr and skips blocks that are erased or unreadable.

    On TC3xx and TC4xx parts a read of erased flash gets no response. After such a
    miss the target ignores reads until the connect handshake is sent again, so
    every miss reconnects. Blocks that answer are kept and blocks that do not are
    left out.

    Returns (segments, missed_blocks). Each segment is an (address, bytes) run of
    adjacent blocks that answered, cropped to the requested range.

    on_progress receives the number of blocks done as the read goes on. If on_miss
    is given, it is called with the address of each block that did not answer and
    returns the (address, bytes) pieces it could still read. Such a block does not
    count as missed.
    """
    block = BLOCK_SIZE
    start, end = block_span(addr, length)
    block_addrs = list(range(start, end, block))
    found, missed = [], 0
    for i in range(0, len(block_addrs), dap.BLOCKS_PER_TRANSFER):
        addrs = block_addrs[i:i + dap.BLOCKS_PER_TRANSFER]
        data = None
        if len(addrs) > 1:
            try:
                data = dap.read_blocks(addrs)
            except LinkError:
                dap.connect()
        if data is not None:
            found += [(a, data[j * block:(j + 1) * block]) for j, a in enumerate(addrs)]
        else:
            # A block in the group did not answer, so read the group one block at
            # a time.
            for a in addrs:
                try:
                    found.append((a, dap.read_block(a)))
                except LinkError:
                    dap.connect()
                    if on_miss is None:
                        missed += 1
                    else:
                        found += on_miss(a)
        if on_progress:
            on_progress(i + len(addrs))
    lo, hi = addr, addr + length
    return [(max(a, lo), data[max(a, lo) - a:min(a + len(data), hi) - a])
            for a, data in _join_segments(found) if max(a, lo) < min(a + len(data), hi)], missed


def answering_pages(dap: Link, block: int) -> list[Segment]:
    """Returns the PFLASH pages of the 1 KiB block at `block` that answer a read.

    The pages come back as (address, bytes) pairs. A blank page fails the read
    ECC, and so does every block read that covers one, so a partly programmed block
    has to be read page by page. A page that does not answer is left out, because
    without a page blank-check a blank page and an unreadable one look the same."""
    found = []
    for page in range(block, block + BLOCK_SIZE, PFLASH_PAGE):
        if dap.try_read_word(page) is None:
            dap.connect()
            continue
        try:
            found.append((page, read_words(dap, page, PFLASH_PAGE)))
        except Fail:
            dap.connect()
    return _join_segments(found)


def read_region_pages(dap: Link, addr: int, length: int,
                      on_progress: OnProgress | None = None) -> list[Segment]:
    """Reads length bytes of PFLASH from addr without a blank-check.

    Blocks that answer are read whole. Blocks that do not are read page by page
    with answering_pages. A blank page fails the read ECC, so the pages that read
    are the programmed ones. on_progress works as in read_region_sparse. Returns
    the segments."""
    segments, _ = read_region_sparse(dap, addr, length,
                                     on_miss=lambda block: answering_pages(dap, block),
                                     on_progress=on_progress)
    return segments


def blank_map(dap: Link, addr: int, length: int, chip: Chip,
              on_progress: OnDoneTotal | None = None) -> list[SectorState]:
    """Finds out which logical sectors in the range are blank.

    The flash controller's hardware blank-check does the work, so nothing reads the
    array and no read hits an ECC error. Only Verify Erased sequences are sent,
    which leave the data unchanged.

    Returns one (logical sector address, size, blank) tuple per logical sector.
    The sizes come from logical_sectors(), so they can differ on TC2xx PFLASH. A
    logical sector whose check the controller refuses counts as programmed, so the
    read that follows decides.
    """
    sectors = logical_sectors(chip, addr, length)
    flash = flash_driver(dap, chip)
    flash.clear_status()
    out = []
    for i, (sector_addr, size) in enumerate(sectors):
        try:
            blank = flash.verify_erased_sectors(sector_addr, 1)
        except VerifyRejected:
            blank = False
        out.append((sector_addr, size, blank))
        if on_progress:
            on_progress(i + 1, len(sectors))
    flash.reset_to_read()
    return out


def read_region_blankcheck(dap: Link, addr: int, length: int, chip: Chip,
                           on_map: OnDoneTotal | None = None,
                           on_read: OnDoneTotal | None = None) -> tuple[list[Segment], list[Span]]:
    """Reads only the programmed data in the range, guided by the hardware
    blank-check.

    First the blank-check finds the programmed logical sectors without reading the
    array. Then only the programmed data in those sectors is read.

    On PFLASH, erased cells fail the read ECC. The programmed sectors are therefore
    read by block. A block is one wordline, and a block that does not answer is
    checked with Verify Erased WL. If it holds data, it is read page by page.

    On DFLASH, erased cells read as 0x00. Every wordline of a programmed sector is
    checked, and each programmed wordline is read. Only its all-zero pages are then
    checked with Verify Erased Page, since a page holding any other byte is
    programmed. A wordline that does not read is checked page by page.

    A programmed UCB is one logical sector and is read whole. Its blank pages read
    as 0x00, which is what the UCB holds there either way, so they are not told
    apart from programmed zeros. A UCB that does not read is checked page by page.

    Returns (segments, unreadable). on_map(done, total) reports the blank-check
    phase in sectors, and on_read(done, total) reports the read phase in bytes.
    """
    geometry = blankcheck_geometry(chip, addr, length)
    if geometry is None:
        raise ValueError("0x%08X..0x%08X has no hardware blank-check" % (addr, addr + length))
    wordline, page = geometry
    sector_states = blank_map(dap, addr, length, chip, on_progress=on_map)
    is_pflash_range = chip.kind_at(addr) == "pflash"
    if wordline is None or page is None:
        if is_pflash_range:
            return _read_programmed_pflash_pages(dap, addr, length, sector_states, on_read)
        return _read_programmed_sectors(dap, addr, length, sector_states, on_read)
    flash = flash_driver(dap, chip)
    unreadable_pages = []

    def programmed_pages(lo: int, hi: int) -> list[Span]:
        """Returns the programmed pages of the wordline at lo as (lo, hi) runs,
        cropped to end at hi. If the controller refuses the check, every page
        counts as programmed."""
        try:
            if flash.verify_erased_wordline(lo & ~(wordline - 1)):
                return []
            pages = [page_addr for page_addr in range(lo & ~(page - 1), hi, page)
                     if not flash.verify_erased_page(page_addr)]
        except VerifyRejected:
            pages = list(range(lo & ~(page - 1), hi, page))
        finally:
            flash.reset_to_read()
        return [(max(a, lo), min(b, hi)) for a, b in merge_spans((page_addr, page_addr + page) for page_addr in pages)]

    def missed_block(block: int) -> list[Segment]:
        """Handles a PFLASH block that did not answer in read_region_sparse."""
        return read_pages(programmed_pages(block, block + wordline))

    def read_pages(runs: Iterable[Span]) -> list[Segment]:
        found = []
        for lo, hi in runs:
            try:
                found.append((lo, read_region(dap, lo, hi - lo)))
            except (LinkError, Fail):
                dap.connect()
                unreadable_pages.append((lo, hi))
        return found

    # Merge the programmed sectors and clip them to the requested range.
    programmed_spans = []
    for a, b in merge_spans((sector_addr, sector_addr + size) for sector_addr, size, blank in sector_states if not blank):
        lo, hi = max(a, addr), min(b, addr + length)
        if hi > lo:
            programmed_spans.append((lo, hi))
    total = sum(hi - lo for lo, hi in programmed_spans)
    done = 0                                  # bytes of the spans already read

    def on_block_progress(blocks: int) -> None:
        """Turns read_region_sparse progress in the current span into bytes of the
        whole read."""
        if on_read is not None:
            on_read(done + min(blocks * BLOCK_SIZE, hi - lo), total)

    def dflash_wordline(lo: int, hi: int) -> list[Segment]:
        """Returns the programmed data between lo and hi inside one DFLASH or UCB
        wordline."""
        try:
            if flash.verify_erased_wordline(lo & ~(wordline - 1)):
                return []
        except VerifyRejected:
            pass
        finally:
            flash.reset_to_read()
        try:
            data = read_region(dap, lo, hi - lo)
        except (LinkError, Fail):
            dap.connect()
            return read_pages(programmed_pages(lo, hi))
        pages = []
        try:
            for page_addr in range(lo, hi, page):
                chunk = data[page_addr - lo:page_addr - lo + page]
                if any(chunk) or not flash.verify_erased_page(page_addr):
                    pages.append(page_addr)
        except VerifyRejected:
            pages = list(range(lo, hi, page))
        finally:
            flash.reset_to_read()
        return [(a, data[a - lo:b - lo])
                for a, b in merge_spans((page_addr, min(page_addr + page, hi)) for page_addr in pages)]

    def whole_ucb(lo: int, hi: int) -> list[Segment]:
        """Returns the data between lo and hi inside one programmed UCB."""
        try:
            return [(lo, read_region(dap, lo, hi - lo))]
        except (LinkError, Fail):
            dap.connect()
        found = []
        for wordline_addr in range(lo & ~(wordline - 1), hi, wordline):
            found += read_pages(programmed_pages(max(wordline_addr, lo), min(wordline_addr + wordline, hi)))
        return found

    is_ucb_range = chip.kind_at(addr) == "ucb"
    ucb_size = family_layout(chip.family).ucb_size
    segments = []
    for lo, hi in programmed_spans:
        if is_ucb_range:
            for sector_addr in range(lo & ~(ucb_size - 1), hi, ucb_size):
                segments.extend(whole_ucb(max(sector_addr, lo), min(sector_addr + ucb_size, hi)))
                if on_read:
                    on_read(done + min(sector_addr + ucb_size, hi) - lo, total)
        elif is_pflash_range:
            segs, _ = read_region_sparse(
                dap, lo, hi - lo,
                on_miss=missed_block,
                on_progress=on_block_progress if on_read else None)
            segments.extend(segs)
        else:
            for wordline_addr in range(lo & ~(wordline - 1), hi, wordline):
                segments.extend(dflash_wordline(max(wordline_addr, lo), min(wordline_addr + wordline, hi)))
                if on_read:
                    on_read(done + min(wordline_addr + wordline, hi) - lo, total)
        done += hi - lo
    segments = _join_segments(sorted(segments))

    # A sector that the blank-check called programmed but that gave no data back,
    # for example because of an uncorrectable ECC error, is reported as unreadable
    # rather than filled in. The check runs per sector, so a readable neighbour
    # cannot hide it.
    def _has_data(lo: int, hi: int) -> bool:
        return any(sector_addr < hi and sector_addr + len(d) > lo for sector_addr, d in segments)

    sector_spans = ((max(sector_addr, addr), min(sector_addr + size, addr + length)) for sector_addr, size, blank in sector_states
                    if not blank)
    unreadable_sectors = [(lo, hi) for lo, hi in sector_spans if hi > lo and not _has_data(lo, hi)]
    # Add the programmed pages that did not read back, unless their sector is
    # already reported as a whole, and crop them to the requested range.
    unreadable_page_spans = [(max(lo, addr), min(hi, addr + length)) for lo, hi in unreadable_pages
                             if not any(e_lo <= lo < e_hi for e_lo, e_hi in unreadable_sectors)
                             and max(lo, addr) < min(hi, addr + length)]
    return segments, merge_spans(sorted(unreadable_sectors + unreadable_page_spans))


def _read_programmed_pflash_pages(dap: Link, addr: int, length: int,
                                  sector_states: list[SectorState],
                                  on_read: OnDoneTotal | None = None) -> tuple[list[Segment], list[Span]]:
    """Does read_region_blankcheck for PFLASH that has no wordline or page check,
    as on TC2xx.

    Each programmed logical sector is read block by block, and page by page where
    a block does not answer. Blank pages fail the read ECC, so the pages that
    answer are the programmed ones. A programmed sector that gives no data back is
    reported as unreadable. Returns (segments, unreadable)."""
    programmed_sectors = merge_spans((sector_addr, sector_addr + size)
                                     for sector_addr, size, blank in sector_states if not blank)
    programmed_spans = [(max(a, addr), min(b, addr + length)) for a, b in programmed_sectors
                        if max(a, addr) < min(b, addr + length)]
    total = sum(hi - lo for lo, hi in programmed_spans)
    done = 0
    segments = []
    for lo, hi in programmed_spans:

        def on_block_progress(blocks: int, start: int = done, span: int = hi - lo) -> None:
            if on_read is not None:
                on_read(start + min(blocks * BLOCK_SIZE, span), total)
        segments.extend(read_region_pages(dap, lo, hi - lo,
                                          on_progress=on_block_progress if on_read else None))
        done += hi - lo
    segments = _join_segments(sorted(segments))
    unreadable = [(max(sector_addr, addr), min(sector_addr + size, addr + length))
                  for sector_addr, size, blank in sector_states
                  if not blank and not any(seg < min(sector_addr + size, addr + length)
                                           and seg + len(data) > max(sector_addr, addr)
                                           for seg, data in segments)
                  and max(sector_addr, addr) < min(sector_addr + size, addr + length)]
    return segments, merge_spans(unreadable)


def _read_programmed_sectors(dap: Link, addr: int, length: int, sector_states: list[SectorState],
                             on_read: OnDoneTotal | None = None) -> tuple[list[Segment], list[Span]]:
    """Does read_region_blankcheck for DFLASH that has no wordline or page check,
    as on TC2xx.

    Each programmed logical sector is read whole, clipped to the requested range.
    Its blank pages read as 0x00 and stay in the image. A sector that does not read
    is reported as unreadable. Returns (segments, unreadable)."""
    programmed_spans = [(max(sector_addr, addr), min(sector_addr + size, addr + length)) for sector_addr, size, blank in sector_states
                        if not blank and max(sector_addr, addr) < min(sector_addr + size, addr + length)]
    total = sum(hi - lo for lo, hi in programmed_spans)
    done = 0
    segments, unreadable = [], []
    for lo, hi in programmed_spans:
        try:
            segments.append((lo, read_region(dap, lo, hi - lo)))
        except (LinkError, Fail):
            dap.connect()
            unreadable.append((lo, hi))
        done += hi - lo
        if on_read:
            on_read(done, total)
    return _join_segments(segments), merge_spans(unreadable)


def _join_segments(segments: Iterable[Segment]) -> list[Segment]:
    """Joins sorted (address, bytes) segments that touch and returns them."""
    out: list[tuple[int, bytes]] = []
    for seg_addr, data in segments:
        if out and out[-1][0] + len(out[-1][1]) == seg_addr:
            out[-1] = (out[-1][0], out[-1][1] + bytes(data))
        else:
            out.append((seg_addr, bytes(data)))
    return out


def read_words(dap: Link, addr: int, size: int) -> bytes:
    """Reads size bytes from addr one word at a time and returns them.

    A missed read is retried after a reconnect. The DAP rounds a word read down to
    the word boundary, so an unaligned read would come back shifted. This reads the
    aligned words that cover the range and slices out the requested bytes."""
    start = addr & ~3
    end = (addr + size + 3) & ~3
    out = bytearray()
    for word in range(start, end, 4):
        value = dap.read_word_retry(word)
        if value is None:
            raise ReadFailed(word)
        out += value.to_bytes(4, "little")
    return bytes(out[addr - start:addr - start + size])
