# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Reads the UCBs and boot mode headers that the startup software evaluates and
judges them the way each family does. For TC2xx and TC3xx it also runs the next boot
validation. Nothing here writes to the part.

Code that all families share lives in common. Each family module (tc2xx, tc3xx,
tc4xx) holds only what differs."""
from ..link import Link
from . import tc2xx, tc3xx, tc4xx
from .common import bmhd_blocks, is_unknown_confirmation, ucb_name

__all__ = ["bmhd_blocks", "is_unknown_confirmation", "next_boot_report", "read_ucbs", "tc2xx",
           "tc3xx", "tc4xx", "ucb_name"]


def read_ucbs(dap: Link, chip):
    """Read and judge the UCBs that the startup software evaluates.

    Returns a list of dicts with the same keys on every family: name, addr,
    state, orig, copy, orig_word, copy_word, source, bmhd, bmhd_ok,
    bmhd_problems, boot, problems and warnings. `ucb verify` fails if any entry
    has problems. On TC4xx only the BMHD blocks are read."""
    if chip.family == "tc4xx":
        entries = tc4xx.read_ucbs(dap, chip)
    elif chip.family == "tc2xx":
        entries = tc2xx.read_ucbs(dap, chip)
    else:
        entries = tc3xx.read_ucbs(dap, chip)
    for entry in entries:
        for key, empty in (("bmhd_valid", None), ("bmhd_problems", []), ("boot", False),
                           ("problems", []), ("warnings", [])):
            entry.setdefault(key, empty)
    return entries


def next_boot_report(dap: Link, chip, ucbs):
    """Compare the protection that the UCBs will install at the next reset with
    the live registers, on TC2xx and TC3xx.

    It works from the entries that read_ucbs returned and does not write to the
    part. Returns a list of (level, message) pairs, where level is "ok", "warn"
    or "lockout". On TC4xx the list is empty."""
    if chip.family == "tc2xx":
        return tc2xx.next_boot(dap, ucbs)
    if chip.family == "tc3xx":
        return tc3xx.next_boot(dap, chip, ucbs)
    return []
