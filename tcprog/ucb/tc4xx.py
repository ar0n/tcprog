# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""AURIX TC4xx UCBs. Only the four BMHD UCBs are read."""
from ..bmhd import parse_bmhd_tc4, validate_bmhd_tc4
from ..family.tc4xx import LAYOUT
from ..link import Link
from .common import (
    bmhd_blocks,
    confirm_state,
    confirmation_in_use,
    mark_boot,
    orig_copy_addrs,
    read_words_or_zero,
)


def read_ucbs(dap: Link, chip):
    """Read and judge the four BMHD UCBs (UCB_RTC_BMHD0..3) as the startup firmware does.

    Each BMHD is a single UCB with an ORIG and a COPY confirmation code. The ORIG
    code decides if it is UNLOCKED or CONFIRMED. Otherwise the COPY code decides,
    and if neither is valid the UCB is ERRORED and the firmware skips it.

    The first BMHD, in the order 0..3, whose state and header are valid is marked
    "boot". If there is none, the firmware falls back instead of starting the
    user code. The entries carry "problems" and "warnings" like the TC3xx ones."""
    out = []
    for name, block, _ in bmhd_blocks(chip):
        pair = orig_copy_addrs(LAYOUT, block)
        codes, words = {}, {}
        for half in ("orig", "copy"):
            words[half] = dap.read_word_retry(pair[half][1])
            codes[half] = ("unreadable" if words[half] is None
                            else confirm_state(words[half]))
        source = confirmation_in_use(codes)
        ucb = codes[source] if source else "ERRORED"
        entry = {"name": name, "addr": block,
                 "state": "ORIG %s, COPY %s -> %s" % (codes["orig"], codes["copy"], ucb),
                 "orig": codes["orig"], "copy": codes["copy"], "orig_word": words["orig"],
                 "copy_word": words["copy"], "in_use": source,
                 "bmhd": None, "problems": [], "warnings": []}
        if source is None:
            entry["state"] += " (not evaluated)"
        else:
            if source == "copy":
                entry["warnings"].append("UCB_RTC_%s ORIG confirmation code is %s; the COPY "
                                         "code is in use, reprogram the UCB"
                                         % (name.upper(), codes["orig"]))
            header = read_words_or_zero(dap, pair[source][0], 16)
            entry["bmhd"] = parse_bmhd_tc4(header)
            entry["bmhd_valid"], entry["bmhd_problems"] = validate_bmhd_tc4(header, block, chip)
        out.append(entry)
    mark_boot(out, "firmware falls back instead of starting the user code")
    return out


def next_boot(dap: Link, chip, ucbs):
    """TC4xx has no next boot validation yet: tcprog models only its BMHD UCBs."""
    return []
