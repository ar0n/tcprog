# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Flash programming, flash reads and the blank-check.

The flash controller (the DMU, Data Memory Unit) takes its commands as sequences of
writes to a command interface. tcprog sends these writes over DAP instead of running
them on a CPU. The command interface is at 0xAF000000 on TC2xx and TC3xx and at
0xF8080000 on TC4xx. Command addresses must use the non-cached PFLASH alias at
0xA0000000.

The shared code lives in base, driver, geometry, read and program. Each family module
(tc2xx, tc3xx, tc4xx) holds only what differs.
"""
from . import tc2xx, tc3xx, tc4xx
from .base import ReadFailed, is_pflash
from .geometry import blankcheck_geometry, block_span, logical_sectors, sector_runs
from .program import image_sector_runs, write_image
from .read import (
                       read_region,
                       read_region_blankcheck,
                       read_region_pages,
                       read_region_sparse,
                       read_words,
)
from .registry import (
                       device_map_problem,
                       family_layout,
                       flash_driver,
                       identity_kind,
                       is_driven_family,
)

__all__ = [
                       "ReadFailed",
                       "blankcheck_geometry",
                       "block_span",
                       "device_map_problem",
                       "family_layout",
                       "flash_driver",
                       "identity_kind",
                       "image_sector_runs",
                       "is_driven_family",
                       "is_pflash",
                       "logical_sectors",
                       "read_region",
                       "read_region_blankcheck",
                       "read_region_pages",
                       "read_region_sparse",
                       "read_words",
                       "sector_runs",
                       "tc2xx",
                       "tc3xx",
                       "tc4xx",
                       "write_image",
]
