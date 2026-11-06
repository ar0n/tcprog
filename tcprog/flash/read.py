# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Flash reads: exact, sparse, page by page, and guided by the hardware
blank-check."""
from ..dap import Dap, DapError
from ..util import Fail
from .base import PFLASH_PAGE, ReadFailed, VerifyRejected
from .geometry import blankcheck_geometry, block_span, logical_sectors, merge_spans
from .registry import family_layout, flash_driver


def _first_failing(dap, blocks):
    """The first of the 1 KiB blocks that does not answer a read on its own
    (after a miss the target needs the connect handshake again)."""
    dap.connect()
    for block in blocks:
        try:
            dap.read_block(block)
        except DapError:
            dap.connect()
            return block
    return blocks[0]


def read_region(dap, addr, length, on_progress=None):
    """Read exactly [addr, addr+length), never past the end: erased cells fail
    the read ECC, so over-reading the erased tail of a partly programmed block
    fails. Batch the whole blocks that fit, read the ragged ends word by word.
    on_progress(position) gets the address read up to after each step."""
    end = addr + length
    lo = (addr + Dap.BLOCK_SIZE - 1) & ~(Dap.BLOCK_SIZE - 1)   # first block fully inside
    hi = end & ~(Dap.BLOCK_SIZE - 1)                       # end of the last such block
    if lo >= hi:
        out = read_words(dap, addr, length)[:length]
    else:
        out = read_words(dap, addr, lo - addr)
        if on_progress:
            on_progress(lo)
        blocks = list(range(lo, hi, Dap.BLOCK_SIZE))
        for index in range(0, len(blocks), Dap.BLOCKS_PER_TRANSFER):
            group = blocks[index:index + Dap.BLOCKS_PER_TRANSFER]
            try:
                out += dap.read_blocks(group)
            except DapError:
                raise ReadFailed(_first_failing(dap, group))
            if on_progress:
                on_progress(blocks[min(index + Dap.BLOCKS_PER_TRANSFER, len(blocks)) - 1] + Dap.BLOCK_SIZE)
        out += read_words(dap, hi, end - hi)
    if on_progress:
        on_progress(end)
    return bytes(out)[:length]


def read_region_sparse(dap, addr, length, on_progress=None, on_miss=None):
    """Read [addr, addr+length) tolerating erased/unreadable blocks.

    Erased flash traps with a no-response on TC3xx/TC4xx parts, and after a miss the
    target ignores reads until the connect handshake is re-sent, so every miss
    reconnects. Blocks that answer are collected; blocks that do not are left
    out. Returns (segments, missed_blocks) where segments is a list of
    (block-aligned addr, bytes) runs of contiguous answered blocks, each cropped
    to the requested [addr, addr+length) window.

    on_progress(done_blocks) is called as it goes. on_miss(block_addr), if
    given, is asked for a block that did not answer and returns the
    [(addr, bytes)] pieces it could still read; such a block is not counted as
    missed.
    """
    block = Dap.BLOCK_SIZE
    start, end = block_span(addr, length)
    block_addrs = list(range(start, end, block))
    found, missed = [], 0
    for i in range(0, len(block_addrs), Dap.BLOCKS_PER_TRANSFER):
        addrs = block_addrs[i:i + Dap.BLOCKS_PER_TRANSFER]
        data = None
        if len(addrs) > 1:
            try:
                data = dap.read_blocks(addrs)
            except DapError:
                dap.connect()
        if data is not None:
            found += [(a, data[j * block:(j + 1) * block]) for j, a in enumerate(addrs)]
        else:
            # the group hit a hole: fall back to one block at a time
            for a in addrs:
                try:
                    found.append((a, dap.read_block(a)))
                except DapError:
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


def answering_pages(dap, block):
    """The PFLASH pages of the 1 KiB block at `block` that answer a read, as
    [(addr, bytes)]. A blank page fails the read ECC, and so does every block
    read that covers one, so a partly programmed block is read page by page.
    A page that does not answer is left out: without a page blank-check a
    blank page and an unreadable one look the same."""
    found = []
    for page in range(block, block + Dap.BLOCK_SIZE, PFLASH_PAGE):
        if dap.try_read_word(page) is None:
            dap.connect()
            continue
        try:
            found.append((page, read_words(dap, page, PFLASH_PAGE)))
        except Fail:
            dap.connect()
    return _join_segments(found)


def read_region_pages(dap, addr, length, on_progress=None):
    """PFLASH [addr, addr+length) without a blank-check: whole blocks where they
    answer, page by page where they do not (answering_pages). A blank page fails
    the read ECC, so the pages read are the programmed ones. on_progress(blocks)
    as read_region_sparse. -> segments"""
    segments, _ = read_region_sparse(dap, addr, length,
                                     on_miss=lambda block: answering_pages(dap, block),
                                     on_progress=on_progress)
    return segments


def blank_map(dap, addr, length, chip, on_progress=None):
    """Occupancy map of [addr, addr+length) by logical sector, using the flash
    controller's hardware blank-check (no array reads, no ECC traps).

    Returns a list of (logical sector address, size, blank: bool), one entry per
    logical sector (sizes from logical_sectors(), so they may differ on TC2xx
    PFLASH). A logical sector whose check the controller refuses counts as
    programmed, so the read decides.
    Issues only Verify-Erased (non-destructive) sequences.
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


def read_region_blankcheck(dap, addr, length, chip, on_map=None, on_read=None):
    """Sparse read of [addr, addr+length) guided by the hardware blank-check:
    map occupancy by logical sector (no array reads), then read only the
    programmed data of the programmed logical sectors.

    PFLASH: erased cells fail the read ECC, so the programmed sectors are read
    by block, and a block (one wordline) that does not answer is checked with
    Verify Erased WL and, if it holds data, page by page.
    DFLASH: erased cells read as 0x00, so every wordline of a programmed sector
    is checked, a programmed wordline is read, and only its all-zero pages are
    checked with Verify Erased Page (a page holding any other byte is
    programmed). A wordline that does not read is checked page by page.
    UCBs: a programmed UCB (one logical sector) is read whole. Its blank pages
    read as 0x00, the value the UCB holds there either way, so they are not
    told apart from programmed zeros. A UCB that does not read is checked page
    by page.

    Returns (segments, unreadable). on_map(done, total) reports the blank-check
    phase in sectors, on_read(done, total) the read phase in bytes.
    """
    wordline, page = blankcheck_geometry(chip, addr, length)
    sector_states = blank_map(dap, addr, length, chip, on_progress=on_map)
    is_pflash_range = chip.kind_at(addr) == "pflash"
    if wordline is None and not is_pflash_range:
        return _read_programmed_sectors(dap, addr, length, sector_states, on_read)
    flash = flash_driver(dap, chip)
    unreadable_pages = []

    def programmed_pages(lo, hi):
        """The programmed pages of the wordline at lo, cropped to [lo, hi), as
        [(lo, hi)] runs; all of it if the controller refuses the check."""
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

    def missed_block(block):
        """read_region_sparse: a PFLASH block that did not answer. Without a
        wordline blank-check, its pages that answer a read."""
        if wordline is None:
            return answering_pages(dap, block)
        return read_pages(programmed_pages(block, block + wordline))

    def read_pages(runs):
        found = []
        for lo, hi in runs:
            try:
                found.append((lo, read_region(dap, lo, hi - lo)))
            except (DapError, Fail):
                dap.connect()
                unreadable_pages.append((lo, hi))
        return found

    # The programmed sectors, merged and clipped to [addr, addr+length).
    programmed_spans = []
    for a, b in merge_spans((sector_addr, sector_addr + size) for sector_addr, size, blank in sector_states if not blank):
        lo, hi = max(a, addr), min(b, addr + length)
        if hi > lo:
            programmed_spans.append((lo, hi))
    total = sum(hi - lo for lo, hi in programmed_spans)
    done = 0                                  # bytes of the windows already read

    def on_block_progress(blocks):
        """read_region_sparse progress for the current window, as bytes of all."""
        on_read(done + min(blocks * Dap.BLOCK_SIZE, hi - lo), total)

    def dflash_wordline(lo, hi):
        """The programmed data of [lo, hi) inside one DFLASH or UCB wordline."""
        try:
            if flash.verify_erased_wordline(lo & ~(wordline - 1)):
                return []
        except VerifyRejected:
            pass
        finally:
            flash.reset_to_read()
        try:
            data = read_region(dap, lo, hi - lo)
        except (DapError, Fail):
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

    def whole_ucb(lo, hi):
        """The data of [lo, hi) inside one programmed UCB."""
        try:
            return [(lo, read_region(dap, lo, hi - lo))]
        except (DapError, Fail):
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

    # Per-sector fidelity check: a sector the blank-check called programmed but
    # from which nothing read back (e.g. uncorrectable ECC) is reported, not
    # faked. Done per sector so a readable neighbour cannot mask it.
    def _has_data(lo, hi):
        return any(sector_addr < hi and sector_addr + len(d) > lo for sector_addr, d in segments)

    sector_spans = ((max(sector_addr, addr), min(sector_addr + size, addr + length)) for sector_addr, size, blank in sector_states
                    if not blank)
    unreadable_sectors = [(lo, hi) for lo, hi in sector_spans if hi > lo and not _has_data(lo, hi)]
    # Programmed pages that did not read back, outside the sectors already
    # reported as a whole, cropped to the window.
    unreadable_page_spans = [(max(lo, addr), min(hi, addr + length)) for lo, hi in unreadable_pages
           if not any(e_lo <= lo < e_hi for e_lo, e_hi in unreadable_sectors)
           and max(lo, addr) < min(hi, addr + length)]
    return segments, merge_spans(sorted(unreadable_sectors + unreadable_page_spans))


def _read_programmed_sectors(dap, addr, length, sector_states, on_read=None):
    """read_region_blankcheck of DFLASH without a wordline or page check
    (TC2xx): read each programmed logical sector whole, clipped to [addr,
    addr+length). Its blank pages read as 0x00 and stay in the image. A sector
    that does not read is unreadable. -> (segments, unreadable)."""
    programmed_spans = [(max(sector_addr, addr), min(sector_addr + size, addr + length)) for sector_addr, size, blank in sector_states
                        if not blank and max(sector_addr, addr) < min(sector_addr + size, addr + length)]
    total = sum(hi - lo for lo, hi in programmed_spans)
    done = 0
    segments, unreadable = [], []
    for lo, hi in programmed_spans:
        try:
            segments.append((lo, read_region(dap, lo, hi - lo)))
        except (DapError, Fail):
            dap.connect()
            unreadable.append((lo, hi))
        done += hi - lo
        if on_read:
            on_read(done, total)
    return _join_segments(segments), merge_spans(unreadable)


def _join_segments(segments):
    """Join sorted (addr, bytes) segments that touch. -> [(addr, bytes)]"""
    out: list[tuple[int, bytes]] = []
    for seg_addr, data in segments:
        if out and out[-1][0] + len(out[-1][1]) == seg_addr:
            out[-1] = (out[-1][0], out[-1][1] + bytes(data))
        else:
            out.append((seg_addr, bytes(data)))
    return out


def read_words(dap, addr, size):
    """Read [addr, addr+size) one word at a time, reconnecting on a miss. -> bytes.
    The DAP aligns a word read down to the word boundary, so read the aligned
    words covering the range and slice; an unaligned addr is otherwise shifted."""
    start = addr & ~3
    end = (addr + size + 3) & ~3
    out = bytearray()
    for word in range(start, end, 4):
        value = dap.read_word_retry(word)
        if value is None:
            raise ReadFailed(word)
        out += value.to_bytes(4, "little")
    return bytes(out[addr - start:addr - start + size])
