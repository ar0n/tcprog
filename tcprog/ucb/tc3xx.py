# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""AURIX TC3xx UCBs: ORIG/COPY pairs judged like the DMU (live HF_CONFIRM)
and the next boot validation."""
from ..flash.tc3xx import LAYOUT
from ..bmhd import parse_bmhd_tc3, validate_bmhd_tc3
from .common import (DF_L, FIELDS, OCDSDIS, confirm_state, mark_boot, orig_copy,
                     protection_report, read_header, in_use, try_read, ucb_base_addr)

# What read protection without a debug password means: (already in effect,
# after the next reset).
NO_PASSWORD = ("after a reset only application software can open debug, not tcprog",
               "only application software can open it again, not tcprog")

# Confirmation states installed at the last reset, 2-bit PROIN fields:
# HF_CONFIRM0 holds BMHDx ORIG at bit 2x and COPY at 16 + 2x; HF_CONFIRM1 holds
# PFLASH, DFLASH and DBG ORIG at bits 0/2/4 and COPY at 16/18/20.
HF_CONFIRM0, HF_CONFIRM1 = 0xF8040020, 0xF8040024

PROIN_STATES = ("UNREAD", "UNLOCKED", "CONFIRMED", "ERRORED")

# Per pair: (confirm register, ORIG field bit). A CONFIRMED PFLASH/DFLASH/DBG
# UCB is read-protected; BMHD UCBs stay readable.
PROIN = {"bmhd0": (HF_CONFIRM0, 0), "bmhd1": (HF_CONFIRM0, 2),
         "bmhd2": (HF_CONFIRM0, 4), "bmhd3": (HF_CONFIRM0, 6),
         "pflash": (HF_CONFIRM1, 0), "dflash": (HF_CONFIRM1, 2), "dbg": (HF_CONFIRM1, 4)}

# Next boot validation: (name, offset of the config word in the UCB, the
# chip attribute holding the live register). The word is read from whichever
# of ORIG/COPY _pair selects.
NEXT_BOOT = (("pflash", 0x0C0, "proconpf"),
             ("dflash", 0x004, "procondf"),
             ("dbg", 0x000, "procondbg"))


def _pair(dap, ucb_base, name, live):
    """Judge one ORIG/COPY UCB pair the way the DMU installs it at the next
    reset: ORIG if UNLOCKED or CONFIRMED, else COPY if so, else ERRORED.

    A confirmation word that does not answer is CONFIRMED (read-protected) when
    the live HF_CONFIRM field says so and protection is not disabled; otherwise
    it is unreadable, which the DMU treats like ERRORED (uncorrectable ECC).
    -> dict with orig/copy states, source ("orig", "copy", None) and its address."""
    reg, bit = PROIN[name]
    prodis = LAYOUT.prodis.get(name)
    orig = ucb_base + LAYOUT.ucbs[name] * LAYOUT.ucb_size
    pair = orig_copy(LAYOUT, orig)
    out = {"name": name, "addr": orig}

    def field(shift):
        """The live 2-bit PROIN state at `shift` of the confirm register, or None."""
        if live[reg] is None:
            return None
        return PROIN_STATES[(live[reg] >> shift) & 3]

    # Protection covers ORIG and COPY together. While the ORIG is valid the
    # COPY is never evaluated and its field stays UNREAD, so the ORIG decides.
    protected = (prodis is not None and "CONFIRMED" in (field(bit), field(bit + 16))
                 and live["protect"] is not None and not live["protect"] & (1 << prodis))
    for which, shift in (("orig", bit), ("copy", bit + 16)):
        word = dap.try_read_word(pair[which][1])
        if word is not None:
            state = confirm_state(word)
        elif protected and field(shift) == "CONFIRMED":
            state = "CONFIRMED (read-protected)"
        elif protected:
            state = "read-protected"
        elif field(shift) in ("UNREAD", "ERRORED"):
            state = "unreadable"
        else:
            # The DMU installed this UCB at the last reset but the word does not
            # answer now (e.g. destructive debug entry); its state is unknown.
            state = "unreadable (live %s)" % (field(shift) or "state unknown")
        out[which], out[which + "_word"] = state, word
    out["source"] = in_use(out)
    out["block"] = pair[out["source"]][0] if out["source"] else None
    return out


def _live(dap, chip):
    """The live HF_CONFIRM0/1 and the chip's hf_protect ("protect")."""
    return {HF_CONFIRM0: dap.try_read_word(HF_CONFIRM0),
            HF_CONFIRM1: dap.try_read_word(HF_CONFIRM1),
            "protect": try_read(dap, chip.hf_protect)}


def read_ucbs(dap, chip):
    """TC3xx: every ORIG/COPY pair the startup software evaluates (BMHD0..3,
    PFLASH, DFLASH, DBG), each with the BMHD header it would use. The first
    valid BMHD, in order 0..3, is marked "boot". Pairs carry "problems" (the
    part will not boot as configured) and "warnings"."""
    base = ucb_base_addr(chip)
    live = _live(dap, chip)
    out = []
    for name in LAYOUT.ucbs:
        entry = _pair(dap, base, name, live)
        state = "ORIG %s, COPY %s" % (entry["orig"], entry["copy"])
        problems, warnings = [], []
        if entry["source"] is None and any(
                entry[which] == "read-protected" or entry[which].startswith("unreadable (")
                for which in ("orig", "copy")):
            state += " -> unknown"
            warnings.append("UCB_%s cannot be checked: its confirmation words do not "
                            "answer" % entry["name"].upper())
        elif entry["source"] is None:
            state += " -> ERRORED"
            # ORIG and COPY both ERRORED: the SSW exits with an error and the
            # device does not boot.
            problems.append("UCB_%s ORIG and COPY are both errored or unreadable: the "
                            "device does not boot" % entry["name"].upper())
        else:
            state += " -> %s" % entry["source"].upper()
            if entry["source"] == "copy":
                warnings.append("UCB_%s ORIG is %s; the COPY is in use, reprogram the ORIG"
                                % (entry["name"].upper(), entry["orig"]))
        entry.update({"state": state, "bmhd": None,
                      "problems": problems, "warnings": warnings})
        if entry["name"].startswith("bmhd") and entry["block"] is not None:
            header = read_header(dap, entry["block"], 16)
            entry["bmhd"] = parse_bmhd_tc3(header)
            entry["bmhd_ok"], entry["bmhd_problems"] = validate_bmhd_tc3(header, chip)
        out.append(entry)
    mark_boot([u for u in out if u["name"].startswith("bmhd")],
               "software does not start user code")
    return out


def next_boot(dap, chip, ucbs):
    """TC3xx: what the next reset installs from the ORIG/COPY pairs read_ucbs
    judged, compared with the live DMU registers. -> [(level, message)]"""
    pairs = {u["name"]: u for u in ucbs}
    nxt, live, notes = {}, {}, []
    for name, off, reg in NEXT_BOOT:
        live[name] = try_read(dap, getattr(chip, reg))
        entry = pairs[name]
        value = None
        if entry["source"] is None:
            notes.append(("warn", "UCB_%s has no readable valid ORIG or COPY; its next-boot "
                          "setting cannot be checked" % name.upper()))
        elif entry[entry["source"]].endswith("(read-protected)"):
            # A CONFIRMED UCB cannot change without its password, so the setting
            # installed at the last reset is what the next reset installs again.
            value = live[name]
            notes.append(("warn", "UCB_%s is CONFIRMED (read-protected); its current "
                          "setting stays at the next reset and is hard to undo"
                          % name.upper()))
        else:
            value = dap.try_read_word(entry["block"] + off)
        nxt[name] = value
    out = notes + protection_report(nxt, live, FIELDS + (("dflash", DF_L,
                                                             "DFLASH write protection"),),
                                     NO_PASSWORD, True)
    if nxt["dbg"] is not None and nxt["dbg"] & OCDSDIS:
        out.append(("warn", "after the next reset OCDS is disabled (OCDSDIS): no breakpoints "
                    "or core halt without the UCB_DBG password, so TC3xx PFLASH write/erase "
                    "runs without halting CPU0"))
    return out or [("ok", "no protection change pending at the next reset")]
