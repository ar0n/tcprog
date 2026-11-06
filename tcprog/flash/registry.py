# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The families tcprog knows, by name, and the driver for a chip."""
from ..chips import Chip, all_chips
from ..link import Link, LinkError
from . import tc2xx, tc3xx, tc4xx
from .base import CMD_ERASE_LSR_C4, FamilyLayout
from .driver import DmuFlash

LAYOUTS: dict[str, FamilyLayout] = {family.LAYOUT.name: family.LAYOUT
                                     for family in (tc2xx, tc3xx, tc4xx)}
# The families tcprog supports: it reads, writes and erases their flash.
SUPPORTED_FAMILIES = tuple(LAYOUTS)

for _layout in LAYOUTS.values():
    if CMD_ERASE_LSR_C4 in _layout.driver.WRITE_CMDS + _layout.driver.VERIFY_ERASED_CMDS:
        raise ImportError("the Erase command byte is in a write or verify allowlist")


def flash_driver(dap: Link, chip: Chip) -> DmuFlash:
    """Returns the flash driver for the chip's family."""
    layout = family_layout(chip.family)
    return layout.driver(dap, chip, layout)


def identity_kind(id_addr: int, chip: Chip | None = None) -> str | None:
    """Returns which identity register sits at id_addr, "chipid" or "jtagid".

    If the chip reads its identity at id_addr, its own family decides. This also
    covers a part loaded with --device. Otherwise the built-in families that read
    their identity there decide. Returns None if no family does, or if they
    disagree."""
    if chip is not None and chip.id_addr == id_addr and chip.family in LAYOUTS:
        return LAYOUTS[chip.family].identity_register
    kinds = {LAYOUTS[known.family].identity_register for known in all_chips()
             if known.id_addr == id_addr and known.family in LAYOUTS}
    return kinds.pop() if len(kinds) == 1 else None


def is_supported_family(family: str) -> bool:
    return family in SUPPORTED_FAMILIES


def family_layout(family: str) -> FamilyLayout:
    """Returns the layout of a family whose flash tcprog drives.

    Raises LinkError for any other family."""
    if not is_supported_family(family):
        raise LinkError("no flash profile for family %r; tcprog drives the flash of %s"
                       % (family, " and ".join(SUPPORTED_FAMILIES)))
    return LAYOUTS[family]


def device_map_problem(chip: Chip) -> str | None:
    """Checks that the chip's UCB ranges match the family's UCB windows exactly.

    Returns None if they match, and otherwise the reason they do not. Both sides
    affect UCB handling: the device map decides where the --enable-ucb-write gate
    applies, and the layout decides the UCB erase size. If they disagreed, a UCB
    could be written without the gate, or erased as a larger DFLASH sector."""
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
