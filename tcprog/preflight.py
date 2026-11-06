# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Everything before the first flash command, in one place: the write and erase
plans (the logical sector ranges to erase) and every refusal: the family and
variant checks, the support and device-map check, the memory-map allowlist, the
UCB gate, the write- and erase-protected ranges, and the confirmation prompt.
`write --dry-run` runs the same plan and stops."""
import os
import sys

from .bmhd import validate_bmhd_tc2
from .chips import all_chips
from .flash import (
    device_map_problem,
    family_layout,
    identity_kind,
    image_sector_runs,
    is_driven_family,
    logical_sectors,
    sector_runs,
)
from .ucb import tc2xx as ucb_tc2xx
from .ucb import ucb_name
from .util import EX_REFUSED, Fail, format_size, warn


def detected_family(id_addr, id_value, chip=None):
    """The generation of the connected silicon from its identity register:
    SCU_CHIPID.CHTEC (01 TC2xx, 10 TC3xx), or the family whose own identity
    register answered (TC4xx has no SCU_CHIPID). None if it cannot tell."""
    if identity_kind(id_addr, chip) == "chipid":
        return {1: "tc2xx", 2: "tc3xx"}.get((id_value >> 6) & 3)
    families = {known.family for known in all_chips() if known.id_addr == id_addr}
    return families.pop() if len(families) == 1 else None


def refuse_other_family(chip, id_addr, id_value, named):
    """Refuse to drive the flash unless the connected silicon is the family -c
    or --device names (`named`, as given: "-c tc4d7"): the flash register map
    differs per family."""
    detected = detected_family(id_addr, id_value, chip)
    if detected is None:
        raise Fail("cannot tell the connected part's family (identity 0x%08X at 0x%08X); "
                   "the flash registers differ per family" % (id_value, id_addr), EX_REFUSED)
    if detected != chip.family:
        raise Fail("%s is a %s part but the connected one is %s; the flash registers "
                   "differ per family" % (named, chip.family, detected), EX_REFUSED)


def refuse_outside_variant(variant, spans):
    """Refuse unless every (lo, hi) span lies in one address range of the
    connected variant's memory map (a reduced-flash part has less PFLASH than
    its family entry)."""
    for lo, hi in spans:
        inside = any(r.base <= lo and hi <= r.end for r in variant.memory)
        if variant.unmapped_pflash_size is not None and variant.kind_at(lo) == "pflash":
            raise Fail("this %s variant has %d KiB PFLASH and the device file has no "
                       "layout for that size"
                       % (variant.name, variant.unmapped_pflash_size // 1024), EX_REFUSED)
        if not inside:
            raise Fail("0x%08X..0x%08X is outside the memory map of this %s variant"
                       % (lo, hi, variant.name), EX_REFUSED)


def check_supported(chip, what):
    """Raise Fail unless tcprog drives this chip's flash (TC2xx FLASH0, the
    TC3xx/TC4xx DMU) and its device map agrees with the flash profile about the
    UCBs. A device file without a known family names no register map."""
    if not is_driven_family(chip.family):
        raise Fail("%s is not supported on %s (family %s)" % (what, chip.name, chip.family),
                   os.EX_UNAVAILABLE)
    problem = device_map_problem(chip)
    if problem:
        raise Fail("%s: %s" % (chip.name, problem), EX_REFUSED)


def region_ranges(chip, regions):
    """[(base, size)] of the named regions, sorted, adjacent or overlapping ones
    merged. A name is an address range of the device file (dflash1, ucb, dspr0)
    or a kind: pflash is every PFLASH bank, dflash is DFLASH0."""
    spans = []
    for region in regions:
        found = ([r for r in chip.memory if r.name == region]
                 or chip.noncached_ranges(region))
        if not found:
            known = [r.name for r in chip.memory]
            known += [kind for kind in ("pflash", "dflash", "ucb") if kind not in known]
            raise Fail("%s has no region %r (choose from %s)"
                       % (chip.name, region, ", ".join(known)), os.EX_USAGE)
        spans += [(r.base, r.end) for r in found]
    ranges: list[tuple[int, int]] = []
    for lo, hi in sorted(spans):
        if ranges and lo <= ranges[-1][1]:
            ranges[-1] = (ranges[-1][0], max(hi, ranges[-1][1]))
        else:
            ranges.append((lo, hi))
    return [(lo, hi - lo) for lo, hi in ranges]


def regions_label(chip, segments):
    """Comma list of the regions the segments touch, naming UCBs individually."""
    names = []
    for seg in segments:
        region = chip.kind_at(seg.addr)
        name = ucb_name(chip, seg.addr) if region == "ucb" else region
        if name not in names:
            names.append(name)
    return ", ".join(names)


def refuse_protected(chip, spans, flag):
    """Raise Fail if any (lo, hi) span overlaps a range with `flag` set
    (write_protected or erase_protected)."""
    for lo, hi in spans:
        region = chip.protected_at(lo, hi, flag)
        if region is not None:
            raise Fail("0x%08X..0x%08X overlaps the %s range %s (0x%08X..0x%08X)"
                       % (lo, hi, flag.replace("_", "-"), region.name, region.base,
                          region.end), EX_REFUSED)


def write_plan(chip, image, args, prompt=True):
    """The checks of a write, in order: family and device map, allowlist, UCB
    gate, erase plan, write- and erase-protected ranges; then, with `prompt`,
    the confirmation prompt. -> erase plan. Raises Fail."""
    check_supported(chip, "write")

    # ALLOWLIST: every segment must sit inside one of the device's address ranges.
    # A custom --device file with only the permitted ranges thus confines a write
    # to those regions and refuses anything else.
    outside = [segment for segment in image.segments
               if not any(region.base <= segment.addr and segment.end <= region.end
                          for region in chip.memory)]
    if outside:
        raise Fail("%d segment(s) fall outside %s's memory map (%s)"
                   % (len(outside), chip.name,
                      ", ".join("0x%08X..0x%08X" % (s.addr, s.end) for s in outside)),
                   EX_REFUSED)

    # SAFETY GATE: refuse writes that touch any UCB region unless enabled.
    ucb_segments = [s for s in image.segments if chip.kind_at(s.addr) == "ucb"]
    if ucb_segments and family_layout(chip.family).erased_ucb_stops_boot:
        refuse_unsafe_ucb_write(chip, image, ucb_segments)
    if ucb_segments and not args.enable_ucb_write:
        raise Fail("the image writes to the UCB region (%s) and --enable-ucb-write is not "
                   "set; a wrong UCB can lock you out of the part or stop it booting"
                   % ", ".join("0x%08X" % s.addr for s in ucb_segments), EX_REFUSED)

    # Every segment must be flash; the erase is planned before anything is
    # erased, so a bad segment is refused first.
    try:
        plan = image_sector_runs(chip, image)
    except ValueError as error:
        raise Fail(str(error), EX_REFUSED)

    # PROTECTED: no segment, and no logical sector the write may erase, may
    # overlap a write-protected range. A logical sector it may erase in an
    # erase-protected range must be filled completely by the image, so none of
    # it is left erased. With --erase changed the checks cover the full plan,
    # before the comparison drops unchanged logical sectors. No option lifts this.
    spans = [(segment.addr, segment.end) for segment in image.segments]
    spans += [(first, first + count * size) for first, count, size in plan]
    refuse_protected(chip, spans, "write_protected")
    for first, count, size in plan:
        for lo in range(first, first + count * size, size):
            hi = lo + size
            region = chip.protected_at(lo, hi, "erase_protected")
            filled = sum(max(0, min(hi, s.end) - max(lo, s.addr)) for s in image.segments)
            if region is not None and filled < size:
                raise Fail("the image fills %s of the logical sector 0x%08X..0x%08X; "
                           "the rest would be left erased in the erase-protected range %s"
                           % (format_size(filled), lo, hi, region.name), EX_REFUSED)

    if prompt and not args.yes:
        confirm_or_abort(write_summary(chip, image, args, plan))
    return plan


def write_summary(chip, image, args, plan):
    """The plan of a write as the prompt and `write --dry-run` show it. -> [line]"""
    span_lo, span_hi = image.span
    count = sum(count for _, count, _ in plan)
    lines = ["tcprog: write to %s" % chip.name,
             "  range     0x%08X..0x%08X  %d B in %d segment(s)"
             % (span_lo, span_hi, image.total_bytes, len(image.segments)),
             "  regions   %s" % regions_label(chip, image.segments),
             "  erase     %s" % ("%d logical sector(s) first" % count if args.erase == "covered"
                                 else "the changed ones of %d logical sector(s); unchanged "
                                      "ones are skipped after comparing" % count)]
    lines += ["            0x%08X..0x%08X  %d logical sector(s)"
              % (first, first + n * size, n) for first, n, size in plan]
    lines.append("  verify    %s" % ("no" if args.no_verify else "yes"))
    lines.append("  WARNING   flash is erased and rewritten; this cannot be undone")
    if any(chip.kind_at(segment.addr) == "ucb" for segment in image.segments):
        lines.append("  WARNING   UCB write: applies at the next reset; check `tcprog ucb` first")
    return lines


def erase_plan(chip, args):
    """The checks of an erase and its confirmation prompt.
    -> [(first, count, logical sector size)], one per range. Raises Fail."""
    check_supported(chip, "erase")
    if args.region and (args.addr is not None or args.length is not None):
        raise Fail("erase takes --region or --addr/--length, not both", os.EX_USAGE)
    if args.region:
        ranges = region_ranges(chip, args.region)
    elif args.addr is None or args.length is None:
        raise Fail("erase needs --addr and --length, or --region", os.EX_USAGE)
    else:
        ranges = [(args.addr, args.length)]
    plan = []
    for addr, length in ranges:
        kind = chip.kind_at(addr)
        if kind not in ("pflash", "dflash", "ucb") or chip.kind_at(addr + length - 1) != kind:
            raise Fail("0x%08X..0x%08X is not PFLASH, DFLASH or a UCB; erase supports only "
                       "those" % (addr, addr + length), os.EX_USAGE)
        try:
            plan += sector_runs(logical_sectors(chip, addr, length))
        except ValueError as error:
            raise Fail("0x%08X..0x%08X: %s" % (addr, addr + length, error), os.EX_USAGE)
    if args.region and not args.allow_erase_all:
        raise Fail("erasing whole regions (%s) needs --allow-erase-all"
                   % ",".join(args.region), EX_REFUSED)
    spans = [(first, first + count * sector) for first, count, sector in plan]
    # SAFETY GATE: as for a write, a UCB is erased only with --enable-ucb-write.
    ucb = any(region.kind == "ucb" and region.base < hi and lo < region.end
              for lo, hi in spans for region in chip.memory)
    if ucb and family_layout(chip.family).erased_ucb_stops_boot:
        raise Fail("UCB erases are not supported on %s" % chip.family, EX_REFUSED)
    if ucb and not args.enable_ucb_write:
        raise Fail("the erase covers a UCB and --enable-ucb-write is not set; an erased UCB "
                   "can lock you out of the part or stop it booting",
                   EX_REFUSED)
    refuse_protected(chip, spans, "write_protected")
    refuse_protected(chip, spans, "erase_protected")
    if not args.yes:
        lines = ["tcprog: erase on %s" % chip.name]
        lines += ["  range     0x%08X..0x%08X  %d logical sector(s)"
                  % (first, first + count * sector, count) for first, count, sector in plan]
        if ucb:
            lines.append("  WARNING   UCB erase: applies at the next reset; check "
                         "`tcprog ucb` first")
        lines.append("  WARNING   the contents are erased; this cannot be undone")
        confirm_or_abort(lines)
    return plan


def _image_bytes(image, addr, size):
    """The image's bytes at [addr, addr+size), or None unless it covers all of them."""
    out = bytearray(size)
    covered = 0
    for segment in image.segments:
        lo, hi = max(segment.addr, addr), min(segment.end, addr + size)
        if lo < hi:
            out[lo - addr:hi - addr] = segment.data[lo - segment.addr:hi - segment.addr]
            covered += hi - lo
    return bytes(out) if covered == size else None


def refuse_bmhd_loss(dap, chip, plan, image=None):
    """TC2xx keeps its boot mode headers in PFLASH, inside logical sectors that
    also hold code. Refuse an erase of a logical sector that holds a valid BMHD,
    and a write that erases one unless the image puts a valid BMHD at the same
    address. Runs after connecting, before the first flash command; other
    families keep their BMHDs in UCBs (the UCB gate)."""
    if not family_layout(chip.family).pflash_bmhd_addrs:
        return
    for name, addr, _, valid, _ in ucb_tc2xx.read_bmhds(dap, chip):
        if not valid or not any(first <= addr < first + count * size
                                for first, count, size in plan):
            continue
        if image is None:
            raise Fail("the erase covers %s at 0x%08X, a valid boot mode header; the part "
                       "may not start without it" % (name.upper(), addr), EX_REFUSED)
        header = _image_bytes(image, addr, 32)
        if header is None:
            raise Fail("the write erases the logical sector holding %s (0x%08X) and the "
                       "image does not cover it; the part may not start without it"
                       % (name.upper(), addr), EX_REFUSED)
        ok, problems = validate_bmhd_tc2(header, chip)
        if not ok:
            raise Fail("the write replaces %s (0x%08X) with an invalid boot mode header: %s"
                       % (name.upper(), addr, "; ".join(problems)), EX_REFUSED)


def refuse_unsafe_ucb_write(chip, image, ucb_segments):
    """With one UCB per configuration (TC2xx) a UCB is errored between its
    erase and the end of programming, and a reset then stops the part booting.
    A UCB write therefore writes UCBs only (no halt, no reset, nothing else in
    between) and only UCB_PFLASH, UCB_DFLASH and UCB_DBG."""
    if len(ucb_segments) != len(image.segments):
        raise Fail("on %s a UCB write takes no other segments" % chip.family, EX_REFUSED)
    base, size = chip.first_range("ucb").base, family_layout(chip.family).ucb_size
    for segment in ucb_segments:
        for index in range((segment.addr - base) // size, (segment.end - 1 - base) // size + 1):
            if index not in ucb_tc2xx.WRITABLE_UCBS:
                raise Fail("%s writes only UCB_PFLASH, UCB_DFLASH and UCB_DBG (UCB %d at "
                           "0x%08X)" % (chip.family, index, base + index * size), EX_REFUSED)


def refuse_bad_ucb_image(dap, chip, image):
    """Single-copy UCBs (TC2xx): judge the UCBs as the image leaves them, with
    the current content of the others, before anything is erased. Refuse an
    errored or CONFIRMED UCB and a next boot lockout; print the warnings. Other
    families have ORIG and COPY UCBs and keep the UCB gate only."""
    if not (family_layout(chip.family).erased_ucb_stops_boot
            and any(chip.kind_at(s.addr) == "ucb" for s in image.segments)):
        return

    def image_word(addr):
        data = _image_bytes(image, addr, 4)
        return None if data is None else int.from_bytes(data, "little")
    problems, warnings = ucb_tc2xx.check_image(dap, chip, image_word)
    for message in warnings:
        warn(message)
    if problems:
        raise Fail("the UCB image is refused: %s" % "; ".join(problems), EX_REFUSED)


def confirm_or_abort(lines):
    """Show the plan and ask before touching flash. Raises Fail unless the
    answer is yes."""
    sys.stderr.write("\n".join(lines) + "\n")
    try:
        if input("continue? [y/N] ").strip().lower() not in ("y", "yes"):
            raise Fail("not confirmed; nothing was changed", EX_REFUSED)
    except EOFError:
        raise Fail("no terminal to confirm on; pass -y/--yes", EX_REFUSED)
