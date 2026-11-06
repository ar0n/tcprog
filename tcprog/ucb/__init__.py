# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The UCBs and boot mode headers the startup software evaluates, read and
judged per family, and the TC2xx/TC3xx next boot validation. Read-only.
Shared code is in common; each family module (tc2xx, tc3xx, tc4xx) holds
only what differs."""
from . import tc2xx, tc3xx, tc4xx
from .common import bmhd_blocks, is_unknown_confirmation, ucb_name

__all__ = ["bmhd_blocks", "is_unknown_confirmation", "next_boot_report", "read_ucbs", "tc2xx",
           "tc3xx", "tc4xx", "ucb_name"]


def read_ucbs(dap, chip):
    """Read and judge the UCBs the startup software evaluates. -> list of dicts
    with the same keys on every family: name, addr, state, orig, copy,
    orig_word, copy_word, source, bmhd, bmhd_ok, bmhd_problems, boot, and
    "problems" (`ucb verify` fails on them) and "warnings". On TC4xx only the
    BMHD blocks are read."""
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


def next_boot_report(dap, chip, ucbs):
    """TC2xx/TC3xx: compare the protection the UCBs will install at the next
    reset with the live registers, using the UCBs read_ucbs judged. -> list of
    (level, message), level "ok" / "warn" / "lockout". Read-only. Empty for
    TC4xx."""
    if chip.family == "tc2xx":
        return tc2xx.next_boot(dap, ucbs)
    if chip.family == "tc3xx":
        return tc3xx.next_boot(dap, chip, ucbs)
    return []
