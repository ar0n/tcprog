# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""AURIX TC2xx facts: the FLASH0 registers, the protection registers and bits,
the UCB and BMHD map, the PFLASH bank layout, the register profile and the
layout. Pure data, used by the flash driver and by the UCB analysis."""
from .base import FamilyLayout, FlashProfile

# FSR at 0xF8002010 holds both status and errors. PROG is bit 7, ERASE bit 8,
# PFPAGE bit 9 and DFPAGE bit 10. OPER, SQER and PROER are bits 11, 12 and 13.
# PVER is bit 25 and EVER bit 26. The busy bits that tcprog waits on are FABUSY,
# D0BUSY and the PFLASH bank bits, which are bits 0, 1 and 3 to 6. D1BUSY (bit 2)
# belongs to DF1 of the HSM, which tcprog does not write.
FSR = 0xF8002010

FSR_PROG, FSR_ERASE = 1 << 7, 1 << 8
FSR_PFPAGE, FSR_DFPAGE = 1 << 9, 1 << 10
FSR_BUSY = 0x7B

# The protection registers. The startup software installs them from the UCBs at
# reset. A reset leaves the debug interface locked in two cases: when UCB_DBG sets
# DBGIFLCK (bit 1 of PROCONDBG), and when flash read protection is installed,
# which shows as RPRO in bit 31 of PROCONP0 or PROCOND.
PROCONP0, PROCONP1, PROCOND = 0xF8002020, 0xF8002024, 0xF8002030
PROCONHSMCOTP, PROCONOTP0, PROCONOTP1 = 0xF8002034, 0xF8002038, 0xF800203C
PROCONWOP0, PROCONWOP1, PROCONDBG, PROCONHSM = 0xF8002048, 0xF800204C, 0xF8002058, 0xF800205C

# The UCBs are 1 KiB each and start at 0xAF100000. The confirmation word is at
# offset 0x70 and its copy at 0x78. UCB0 is the PFLASH UCB, UCB1 the DFLASH UCB
# and UCB5 the DBG UCB.
UCBS = {"pflash": 0x00, "dflash": 0x01, "dbg": 0x05}

# The four BMHDs live in PFLASH rather than in UCBs. The device evaluates them in
# this order.
BMHDS = (0xA0000000, 0xA0020000, 0xA000FFE0, 0xA001FFE0)

# Each PFLASH bank starts with 8 logical sectors of 16 KiB, 8 of 32 KiB, 4 of
# 64 KiB and 3 of 128 KiB. Logical sectors of 256 KiB follow up to the end of the
# bank. Each logical sector is aligned to its size.
BANK_SECTORS = ((0x4000, 8), (0x8000, 8), (0x10000, 4), (0x20000, 3), (0x40000, None))

# The command base is 0xAF000000. There is no error-clear register, so Clear
# Status resets the errors. The burst sizes match TC3xx: 256 B on PFLASH and 32 B
# on DFLASH. Disable Protection takes the UCB number, 0 for UCB_PFlash or 1 for
# UCB_DFlash. It sets FPRO.PRODISP (bit 1) or FPRO.PRODISD (bit 3), and FPRO is
# the chip's hf_protect.
PROFILE = FlashProfile(
    cmd_base=0xAF000000,
    err_reg=FSR, err_name="FSR", ever_bit=26, pver_bit=25,
    reject_mask=(1 << 11) | (1 << 12) | (1 << 13), refused_mask=(1 << 12) | (1 << 13),
    proer=1 << 13,
    clr_err_reg=None, clr_err_all=None, status_reg=FSR,
    load_lo=0x55F0, load_hi=0x55F4,
    pflash_burst=0x100, dflash_burst=0x20,
    disable_protection_keys={"pflash": (0x00, 1 << 1), "dflash": (0x01, 1 << 3)}, page_mode_bits=(FSR_PFPAGE, FSR_DFPAGE))

# CBS_OSTATE and the status registers of the CPU0 and safety watchdogs. Both
# watchdogs are enabled while CPU0 is halted at reset, so the halt relies on
# OCDS suspending them.
CBS_OSTATE = 0xF0000480
WATCHDOG_STATUS_REGS = {"CPU0": 0xF0036108, "safety": 0xF00360F8}

# DFLASH0 starts at 0xAF000000, uses 8 KiB logical sectors and ends below the UCBs
# at 0xAF100000. The UCBs are data flash in the same bank, so the DFLASH window
# covers both, as on TC3xx. DF1 at 0xAF110000 stays outside the window.
LAYOUT = FamilyLayout(
    name="tc2xx", ucb_size=0x400, confirm_off=0x70, copy_off=0, copy_confirm_off=0x78,
    ucb_indices=UCBS, ucb_names={}, ucb_name_format="{index}",
    ucb_ranges=((0xAF100000, 0x4000),),
    dflash_span=(0xAF000000, 0xAF104000), dflash_log_sector=0x2000,
    profile=PROFILE, pflash_write_needs_halt=True, cpu0_pc_reg=0xF881FE08,
    pflash_bmhd_addrs=BMHDS, has_wordline_page_verify=False, pflash_blankcheck_needs_halt=True,
    erased_ucb_stops_boot=True, pflash_bank_sectors=BANK_SECTORS,
    ocds_state_reg=CBS_OSTATE, watchdog_status_regs=WATCHDOG_STATUS_REGS)

# The UCBs that the startup software evaluates. Each entry has these fields:
#   - the UCB name;
#   - the UCB index;
#   - the number of configuration sets in the UCB, each 0x80 bytes long;
#   - the FPRO bit that shows the UCB is confirmed;
#   - the FPRO bit that shows its protection is disabled, or None if there is none.
# UCB_IFX (index 4) and UCB_HSMCFG (index 7) hold Infineon production data and
# are not listed.
EVALUATED_UCBS = (("pflash", 0, 1, 0, 1),
                  ("dflash", 1, 1, 2, 3),
                  ("hsmcotp", 2, 2, 4, None),
                  ("otp", 3, 8, 6, None),
                  ("dbg", 5, 1, 8, 9),
                  ("hsm", 6, 1, 10, None))

# The UCBs, by name, that hold a password PW0..PW7 at +0x20, with its copy at
# +0x40.
PASSWORD_UCBS = ("pflash", "dflash", "dbg")

# The FPRO register shows which UCBs are confirmed and where Disable Protection
# is in effect.
FPRO = 0xF800201C

# The configuration words of each UCB, keyed by (UCB name, offset in a set), with
# the name and address of the FLASH0 register that each one is installed into at
# reset. Each configuration word has its copy 0x10 bytes further on. Within a
# UCB the words are judged in this order.
CONFIG_WORDS = {("pflash", 0x00): ("PROCONP0", PROCONP0),
                ("pflash", 0x04): ("PROCONP1", PROCONP1),
                ("dflash", 0x00): ("PROCOND", PROCOND),
                ("hsmcotp", 0x00): ("PROCONHSMCOTP", PROCONHSMCOTP),
                ("otp", 0x00): ("PROCONOTP0", PROCONOTP0),
                ("otp", 0x04): ("PROCONOTP1", PROCONOTP1),
                ("otp", 0x20): ("PROCONWOP0", PROCONWOP0),
                ("otp", 0x24): ("PROCONWOP1", PROCONWOP1),
                ("dbg", 0x00): ("PROCONDBG", PROCONDBG),
                ("hsm", 0x00): ("PROCONHSM", PROCONHSM)}

# The offsets of the configuration words in a set, per UCB.
CONFIG_OFFSETS = {name: tuple(off for ucb, off in CONFIG_WORDS if ucb == name)
                  for name, *_ in EVALUATED_UCBS}

# The UCBs that tcprog writes, by index. An errored UCB_OTP or UCB_HSMCOTP set
# turns on every protection bit it holds, and for OTP that is permanent. tcprog
# therefore does not write those two.
WRITABLE_UCBS = {index: name for name, index in UCBS.items()}

# Bits of PROCONHSMCOTP. HSMBOOTEN is bit 0. DESTDBG is bits 12:11, and the
# value 11 selects destructive debug entry. S6ROM is bit 6, S16ROM and S17ROM are
# bits 16 and 17.
HSMBOOTEN = 1 << 0

DESTDBG = 3 << 11

HSM_ROM = 1 << 6 | 3 << 16
