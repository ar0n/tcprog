# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The flash driver of each family, and the check that no driver can send the Erase
byte from its write or verify commands."""
from ..chips import Chip
from ..family import family_layout
from ..link import Link
from .base import CMD_ERASE_LSR_C4
from .driver import DmuFlash
from .tc2xx import Tc2Flash
from .tc3xx import Tc3Flash
from .tc4xx import Tc4Flash

DRIVERS: dict[str, type[DmuFlash]] = {"tc2xx": Tc2Flash, "tc3xx": Tc3Flash, "tc4xx": Tc4Flash}

for _driver in DRIVERS.values():
    if CMD_ERASE_LSR_C4 in _driver.WRITE_CMDS + _driver.VERIFY_ERASED_CMDS:
        raise ImportError("the Erase command byte is in a write or verify allowlist")


def flash_driver(dap: Link, chip: Chip) -> DmuFlash:
    """Returns the flash driver for the chip's family."""
    return DRIVERS[chip.family](dap, chip, family_layout(chip.family))
