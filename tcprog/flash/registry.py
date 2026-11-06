# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The families tcprog knows, by name, and the driver for a chip."""
from ..chips import all_chips
from ..dap import DapError
from . import tc2xx, tc3xx, tc4xx
from .base import CMD_ERASE_LSR_C4

LAYOUTS = {family.LAYOUT.name: family.LAYOUT for family in (tc2xx, tc3xx, tc4xx)}
# The families whose flash tcprog drives.
DRIVEN_FAMILIES = tuple(name for name, layout in LAYOUTS.items() if layout.driver is not None)

for _layout in LAYOUTS.values():
    if CMD_ERASE_LSR_C4 in _layout.driver.WRITE_CMDS + _layout.driver.VERIFY_ERASED_CMDS:
        raise ImportError("the Erase command byte is in a write or verify allowlist")


def flash_driver(dap, chip):
    """The flash driver for the chip's family."""
    layout = family_layout(chip.family)
    return layout.driver(dap, chip, layout)


def identity_kind(id_addr, chip=None):
    """What the identity register at id_addr is ("chipid" or "jtagid"): from the
    chip's own family when it reads its identity there (a --device file
    included), else from the built-in families that do; None if none does."""
    if chip is not None and chip.id_addr == id_addr and chip.family in LAYOUTS:
        return LAYOUTS[chip.family].identity_register
    kinds = {LAYOUTS[known.family].identity_register for known in all_chips()
             if known.id_addr == id_addr and known.family in LAYOUTS}
    return kinds.pop() if len(kinds) == 1 else None


def is_driven_family(family):
    return family in DRIVEN_FAMILIES


def family_layout(family):
    """The layout of a family whose flash tcprog drives; DapError for any other."""
    if not is_driven_family(family):
        raise DapError("no flash profile for family %r; tcprog drives the flash of %s"
                       % (family, " and ".join(DRIVEN_FAMILIES)))
    return LAYOUTS[family]


def device_map_problem(chip):
    """None if the chip's UCB ranges are exactly the family's UCB windows, else
    why not. Both decide about UCBs: the device map drives the
    --enable-ucb-write gate, the layout the UCB erase size. If they disagree, a
    UCB could be written without the gate or erased as a larger DFLASH sector."""
    layout = family_layout(chip.family)
    map_ucbs = sorted((r.base, r.size) for r in chip.outer_ranges() if r.kind == "ucb")
    windows = sorted(layout.ucb_ranges)
    if map_ucbs != windows:
        return ("its UCB ranges (%s) are not the %s UCB windows (%s)"
                % (", ".join("0x%08X+0x%X" % u for u in map_ucbs) or "none", chip.family,
                   ", ".join("0x%08X+0x%X" % w for w in windows)))
    for r in chip.memory:
        if r.kind != "ucb" and any(r.base < base + size and base < r.end
                                   for base, size in windows):
            return ("its %s range %s at 0x%08X overlaps a UCB window"
                    % (r.kind, r.name, r.base))
    return None
