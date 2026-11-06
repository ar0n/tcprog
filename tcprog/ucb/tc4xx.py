# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""AURIX TC4xx UCBs: the four BMHD UCBs."""
from ..flash.tc4xx import LAYOUT
from ..bmhd import parse_bmhd_tc4, validate_bmhd_tc4
from .common import confirm_state, mark_boot, orig_copy, read_header, in_use, bmhd_blocks


def read_ucbs(dap, chip):
    """TC4xx: the four BMHD UCBs (UCB_RTC_BMHD0..3) as the startup firmware
    evaluates them. Each is a single UCB with an ORIG and a COPY confirmation
    code: ORIG decides if it is UNLOCKED or CONFIRMED, else COPY does, else the
    UCB is ERRORED and skipped. The first BMHD in order 0..3 whose state and
    header are valid is marked "boot"; with none, the firmware falls back
    instead of starting the user code. Entries carry "problems" and "warnings"
    like the TC3xx ones."""
    out = []
    for name, block, _ in bmhd_blocks(chip):
        pair = orig_copy(LAYOUT, block)
        codes, words = {}, {}
        for which in ("orig", "copy"):
            words[which] = dap.read_word_retry(pair[which][1])
            codes[which] = ("unreadable" if words[which] is None
                            else confirm_state(words[which]))
        source = in_use(codes)
        ucb = codes[source] if source else "ERRORED"
        entry = {"name": name, "addr": block,
                 "state": "ORIG %s, COPY %s -> %s" % (codes["orig"], codes["copy"], ucb),
                 "orig": codes["orig"], "copy": codes["copy"], "orig_word": words["orig"],
                 "copy_word": words["copy"], "source": source,
                 "bmhd": None, "problems": [], "warnings": []}
        if source is None:
            entry["state"] += " (not evaluated)"
        else:
            if source == "copy":
                entry["warnings"].append("UCB_RTC_%s ORIG confirmation code is %s; the COPY "
                                         "code is in use, reprogram the UCB"
                                         % (name.upper(), codes["orig"]))
            header = read_header(dap, pair[source][0], 16)
            entry["bmhd"] = parse_bmhd_tc4(header)
            entry["bmhd_ok"], entry["bmhd_problems"] = validate_bmhd_tc4(header, block, chip)
        out.append(entry)
    mark_boot(out, "firmware falls back instead of starting the user code")
    return out
