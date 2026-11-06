# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Flash programmer (DMU command sequences), flash reads and blank-check.

tcprog issues the flash command sequences over DAP WRITEMEM instead of from a
CPU. The command interface is at 0xAF000000 on TC2xx and TC3xx and 0xF8080000
on TC4xx; command addresses must use the non-cached 0xA0000000 PFLASH alias.
Shared code lives in base, driver, geometry, read and program; each family
module (tc2xx, tc3xx, tc4xx) holds only what differs.
"""
from .base import ReadFailed, is_pflash
from . import tc2xx, tc3xx, tc4xx
from .registry import (flash_driver, identity_kind, driven_layout, drives,
                       device_map_problem)
from .geometry import block_span, blankcheck_geometry, logical_sectors, sector_runs
from .read import (read_region, read_region_blankcheck, read_region_pages,
                   read_region_sparse, read_words)
from .program import write_image, logical_sector_ranges

__all__ = ["tc2xx", "tc3xx", "tc4xx", "ReadFailed", "block_span",
           "is_pflash", "write_image", "read_region", "blankcheck_geometry", "device_map_problem",
           "driven_layout", "drives", "flash_driver", "identity_kind", "logical_sector_ranges",
           "logical_sectors", "read_region_blankcheck", "read_region_pages", "read_region_sparse",
           "read_words", "sector_runs"]
