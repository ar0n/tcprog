# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Parses and validates the Boot Mode Headers (BMHD) of TC2xx, TC3xx and TC4xx, CRC included."""
import zlib
from typing import TypeAlias

from .chips import Chip

# A parsed boot mode header: field name to value, as the parse_bmhd_* functions
# return it.
BmhdFields: TypeAlias = dict[str, int]

BMHDID = 0xB359
HWCFG_FLASH, HWCFG_ABM, HWCFG_GEN_BSL, HWCFG_ASC_BSL = 0x7, 0x6, 0x4, 0x3
VALID_HWCFG = {HWCFG_FLASH, HWCFG_ABM, HWCFG_GEN_BSL, HWCFG_ASC_BSL}


def crc32_bmhd(header: bytes) -> int:
    """Returns the BMHD CRC of `header`.

    The CRC is CRC-32/ISO-HDLC, the one zlib.crc32 computes. It runs over whole
    32-bit words, and each word is byte-swapped so that it is fed big-endian. The
    header part it covers is 8 bytes on TC2xx and TC3xx and 12 bytes on TC4xx."""
    if len(header) < 8 or len(header) % 4:
        raise ValueError("need 8 or more header bytes, whole words")
    swapped = b"".join(bytes(header[i:i + 4][::-1]) for i in range(0, len(header), 4))
    return zlib.crc32(swapped) & 0xFFFFFFFF


def _check_bmhdid(header: BmhdFields, problems: list[str]) -> None:
    if header["bmhdid"] != BMHDID:
        problems.append("BMHDID 0x%04X != 0xB359" % header["bmhdid"])


def _check_stad(stad: int, label: str, chip: Chip, problems: list[str]) -> None:
    """Check that a start address is word-aligned and inside the chip's PFLASH."""
    if stad & 0x3:
        problems.append("%s 0x%08X not word-aligned" % (label, stad))
    if not any(rng.contains(stad) for rng in chip.ranges("pflash")):
        problems.append("%s 0x%08X not in program flash" % (label, stad))


def _check_crc(header: BmhdFields, key: str, covered: bytes, problems: list[str]) -> None:
    """Check the CRC field `key` against the `covered` header bytes.

    Where the layout has an inverted copy of the CRC in `key`_n, that is checked
    too."""
    expected = crc32_bmhd(covered)
    if header[key] != expected:
        problems.append("%s 0x%08X != 0x%08X" % (key.upper(), header[key], expected))
    if key + "_n" in header and header[key + "_n"] != (~expected & 0xFFFFFFFF):
        problems.append("%s_N invalid" % key.upper())


# The three BMHD layouts differ. Every parser reports the start address as "stad".
def parse_bmhd_tc3(data: bytes) -> BmhdFields:
    if len(data) < 16:
        raise ValueError("BMHD is 16 bytes")
    bmi = int.from_bytes(data[0:2], "little")
    return {"bmi": bmi, "pindis": bmi & 1, "hwcfg": (bmi >> 1) & 0x7,
            "bmhdid": int.from_bytes(data[2:4], "little"),
            "stad": int.from_bytes(data[4:8], "little"),
            "crcbmhd": int.from_bytes(data[8:12], "little"),
            "crcbmhd_n": int.from_bytes(data[12:16], "little")}


def validate_bmhd_tc3(data: bytes, chip: Chip) -> tuple[bool, list[str]]:
    problems: list[str] = []
    if len(data) < 16:
        return False, ["shorter than 16 bytes"]
    header = parse_bmhd_tc3(data)
    _check_bmhdid(header, problems)
    if header["hwcfg"] not in VALID_HWCFG:
        problems.append("HWCFG 0x%X not in {7,6,4,3}" % header["hwcfg"])
    if header["bmi"] & 0xF000:
        problems.append("BMI reserved bits 15:12 not zero (0x%04X)" % header["bmi"])
    _check_stad(header["stad"], "STAD", chip, problems)
    _check_crc(header, "crcbmhd", data[0:8], problems)
    return (not problems), problems


# The TC2xx (AURIX 1G) Boot Mode Header is 32 bytes long, and the four BMHDs sit
# in PFLASH. In the BMI, PINDIS is bit 3 and HWCFG is bits 6:4. The lockstep
# enables LCL0LSEN and LCL1LSEN are bits 8 and 9, and they are not checked. Bits
# 15:10, 7 and 2:0 are reserved and must be 0.
TC2_BMHD_SIZE = 32
TC2_BMI_RESERVED = 0xFC87
# The layout differs from TC3xx. STADABM comes first, and word 1 holds the BMI and
# BMHDID. Next comes a code range checked by CRC: ChkStart and ChkEnd, then
# CRCrange and !CRCrange. CRChead and !CRChead come last and cover the first 24
# bytes. The BMI has PINDIS at bit 3 and HWCFG at bits 6:4, where TC3xx uses bit 0
# and bits 3:1.
def parse_bmhd_tc2(data: bytes) -> BmhdFields:
    if len(data) < 32:
        raise ValueError("TC2xx BMHD is 32 bytes")
    word1 = int.from_bytes(data[4:8], "little")   # BMHDID<<16 | BMI
    bmi = word1 & 0xFFFF
    return {"stad": int.from_bytes(data[0:4], "little"),      # STADABM
            "bmi": bmi, "pindis": (bmi >> 3) & 1, "hwcfg": (bmi >> 4) & 0x7,
            "lcl0lsen": (bmi >> 8) & 1, "lcl1lsen": (bmi >> 9) & 1,
            "bmhdid": (word1 >> 16) & 0xFFFF,
            "chkstart": int.from_bytes(data[8:12], "little"),
            "chkend": int.from_bytes(data[12:16], "little"),
            "crcrange": int.from_bytes(data[16:20], "little"),
            "crcrange_n": int.from_bytes(data[20:24], "little"),
            "crchead": int.from_bytes(data[24:28], "little"),
            "crchead_n": int.from_bytes(data[28:32], "little")}


def validate_bmhd_tc2(data: bytes, chip: Chip) -> tuple[bool, list[str]]:
    if len(data) < 32:
        return False, ["shorter than 32 bytes"]
    header = parse_bmhd_tc2(data)
    problems: list[str] = []
    _check_bmhdid(header, problems)
    if header["bmi"] & TC2_BMI_RESERVED:
        problems.append("BMI 0x%04X has reserved bits set (0x%04X)"
                        % (header["bmi"], header["bmi"] & TC2_BMI_RESERVED))
    if header["hwcfg"] not in VALID_HWCFG:
        problems.append("BMI.HWCFG 0x%X is a reserved start-up mode" % header["hwcfg"])
    # STADABM is the start address for Alternate Boot Mode only. An internal start
    # always begins at 0xA0000020, whatever STADABM holds.
    if header["hwcfg"] == HWCFG_ABM:
        _check_stad(header["stad"], "STADABM", chip, problems)
    # CRChead covers the first 24 bytes, STADABM to !CRCrange. It therefore
    # already protects the CRCrange and !CRCrange fields, and they need no
    # separate check as an inverted pair. Both are 0 when the range check is not
    # used. CRCrange itself covers the user code range, which cannot be
    # recomputed from the header alone.
    _check_crc(header, "crchead", data[0:24], problems)
    return (not problems), problems


# The TC4xx BMHD holds SAL, BMI, BMHDID, STAD and CRC in that order. SAL is the
# header's own address. There is no inverted CRC, and the CRC covers the first 12
# bytes, SAL included. In the BMI, bit 0 is 1, MODE is bits 3:1 and bits 15:4 are
# 0. tcprog reports the BMI as a raw value and does not decode it.
def parse_bmhd_tc4(data: bytes) -> BmhdFields:
    if len(data) < 16:
        raise ValueError("TC4xx BMHD is 16 bytes")
    return {"sal": int.from_bytes(data[0:4], "little"),
            "bmi": int.from_bytes(data[4:6], "little"),
            "bmhdid": int.from_bytes(data[6:8], "little"),
            "stad": int.from_bytes(data[8:12], "little"),
            "crcbmhd": int.from_bytes(data[12:16], "little")}


def validate_bmhd_tc4(data: bytes, addr: int, chip: Chip) -> tuple[bool, list[str]]:
    if len(data) < 16:
        return False, ["shorter than 16 bytes"]
    header = parse_bmhd_tc4(data)
    problems: list[str] = []
    _check_bmhdid(header, problems)
    if header["sal"] != addr:
        problems.append("SAL 0x%08X != header address 0x%08X" % (header["sal"], addr))
    _check_stad(header["stad"], "STAD", chip, problems)
    _check_crc(header, "crcbmhd", data[0:12], problems)
    return (not problems), problems
