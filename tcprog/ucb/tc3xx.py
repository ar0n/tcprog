# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""AURIX TC3xx UCBs and the next boot validation.

Each UCB is an ORIG/COPY pair. The pairs are judged the way the DMU, the flash
controller, installs them at reset, with the live HF_CONFIRM registers filling in
what cannot be read."""
from ..bmhd import parse_bmhd_tc3, validate_bmhd_tc3
from ..flash.tc3xx import LAYOUT
from ..link import Link
from .common import (
    DF_L,
    FIELDS,
    OCDSDIS,
    confirm_state,
    confirmation_in_use,
    mark_boot,
    orig_copy_addrs,
    protection_report,
    read_word_if_known,
    read_words_or_zero,
    ucb_base_addr,
)

# What flash read protection without a debug password means for the user. The
# first text applies when it is already in effect, the second when it takes
# effect at the next reset.
NO_PASSWORD = ("after a reset only application software can open debug, not tcprog",
               "only application software can open it again, not tcprog")

# The confirmation states that the DMU installed at the last reset. Each state is
# a 2-bit PROIN field. HF_CONFIRM0 holds the field of BMHDx ORIG at bit 2x and of
# its COPY at bit 16 + 2x. HF_CONFIRM1 holds the ORIG fields of PFLASH, DFLASH and
# DBG at bits 0, 2 and 4, and their COPY fields at bits 16, 18 and 20.
HF_CONFIRM0, HF_CONFIRM1 = 0xF8040020, 0xF8040024

PROIN_STATES = ("UNREAD", "UNLOCKED", "CONFIRMED", "ERRORED")

# For each pair, the confirm register and the bit of its ORIG field. A CONFIRMED
# PFLASH, DFLASH or DBG UCB is read-protected. BMHD UCBs stay readable.
PROIN = {"bmhd0": (HF_CONFIRM0, 0), "bmhd1": (HF_CONFIRM0, 2),
         "bmhd2": (HF_CONFIRM0, 4), "bmhd3": (HF_CONFIRM0, 6),
         "pflash": (HF_CONFIRM1, 0), "dflash": (HF_CONFIRM1, 2), "dbg": (HF_CONFIRM1, 4)}

# The configuration words that the next boot validation compares. Each entry has
# the UCB name, the offset of the word in the UCB and the Chip attribute that
# holds the address of the live register. The word is read from the ORIG or the
# COPY, whichever _pair selected.
NEXT_BOOT_WORDS = (("pflash", 0x0C0, "proconpf"),
             ("dflash", 0x004, "procondf"),
             ("dbg", 0x000, "procondbg"))


def _pair(dap: Link, ucb_base, name, installed):
    """Judge one ORIG/COPY UCB pair the way the DMU installs it at the next reset.

    The DMU uses the ORIG if it is UNLOCKED or CONFIRMED, otherwise the COPY if
    it is. If neither is, the pair is ERRORED.

    A confirmation word that does not answer counts as CONFIRMED and
    read-protected when the live HF_CONFIRM field says CONFIRMED and protection
    is not disabled. Otherwise the word is unreadable. The DMU treats an
    unreadable word like an ERRORED one, because it fails the ECC.

    Returns a dict with the states of the ORIG and the COPY, the half in use
    ("orig", "copy" or None) and that half's address."""
    reg, bit = PROIN[name]
    prodis = LAYOUT.prodis.get(name)
    orig = ucb_base + LAYOUT.ucb_indices[name] * LAYOUT.ucb_size
    pair = orig_copy_addrs(LAYOUT, orig)
    out = {"name": name, "addr": orig}

    def field(shift):
        """Returns the live 2-bit PROIN state at bit `shift` of the confirm register, or None."""
        if installed[reg] is None:
            return None
        return PROIN_STATES[(installed[reg] >> shift) & 3]

    # Protection covers the ORIG and the COPY together. While the ORIG is valid,
    # the COPY is never evaluated and its field stays UNREAD, so the ORIG decides.
    protected = (prodis is not None and "CONFIRMED" in (field(bit), field(bit + 16))
                 and installed["protect"] is not None and not installed["protect"] & (1 << prodis))
    for half, shift in (("orig", bit), ("copy", bit + 16)):
        word = dap.try_read_word(pair[half][1])
        if word is not None:
            state = confirm_state(word)
        elif protected and field(shift) == "CONFIRMED":
            state = "CONFIRMED (read-protected)"
        elif protected:
            state = "read-protected"
        elif field(shift) in ("UNREAD", "ERRORED"):
            state = "unreadable"
        else:
            # The DMU installed this UCB at the last reset, but the word does not
            # answer now. Destructive debug entry is one way this happens. The
            # state is unknown.
            state = "unreadable (live %s)" % (field(shift) or "state unknown")
        out[half], out[half + "_word"] = state, word
    out["in_use"] = confirmation_in_use(out)
    out["in_use_addr"] = pair[out["in_use"]][0] if out["in_use"] else None
    return out


def _installed_state(dap: Link, chip):
    """Read the registers that _pair needs.

    Returns the live HF_CONFIRM0 and HF_CONFIRM1, keyed by their addresses, and
    the chip's hf_protect register under the key "protect"."""
    return {HF_CONFIRM0: dap.try_read_word(HF_CONFIRM0),
            HF_CONFIRM1: dap.try_read_word(HF_CONFIRM1),
            "protect": read_word_if_known(dap, chip.hf_protect)}


def read_ucbs(dap: Link, chip):
    """Read and judge every ORIG/COPY pair that the startup software evaluates.

    These are BMHD0..3, PFLASH, DFLASH and DBG. Each BMHD entry also gets the
    header it would boot from, and the first valid BMHD in the order 0..3 is
    marked "boot". "problems" lists what keeps the part from booting as
    configured, and "warnings" lists everything else worth knowing."""
    base = ucb_base_addr(chip)
    installed = _installed_state(dap, chip)
    out = []
    for name in LAYOUT.ucb_indices:
        entry = _pair(dap, base, name, installed)
        state = "ORIG %s, COPY %s" % (entry["orig"], entry["copy"])
        problems, warnings = [], []
        if entry["in_use"] is None and any(
                entry[half] == "read-protected" or entry[half].startswith("unreadable (")
                for half in ("orig", "copy")):
            state += " -> unknown"
            warnings.append("UCB_%s cannot be checked: its confirmation words do not "
                            "answer" % entry["name"].upper())
        elif entry["in_use"] is None:
            state += " -> ERRORED"
            # With ORIG and COPY both ERRORED, the startup software exits with an
            # error and the device does not boot.
            problems.append("UCB_%s ORIG and COPY are both errored or unreadable: the "
                            "device does not boot" % entry["name"].upper())
        else:
            state += " -> %s" % entry["in_use"].upper()
            if entry["in_use"] == "copy":
                warnings.append("UCB_%s ORIG is %s; the COPY is in use, reprogram the ORIG"
                                % (entry["name"].upper(), entry["orig"]))
        entry.update({"state": state, "bmhd": None,
                      "problems": problems, "warnings": warnings})
        if entry["name"].startswith("bmhd") and entry["in_use_addr"] is not None:
            header = read_words_or_zero(dap, entry["in_use_addr"], 16)
            entry["bmhd"] = parse_bmhd_tc3(header)
            entry["bmhd_valid"], entry["bmhd_problems"] = validate_bmhd_tc3(header, chip)
        out.append(entry)
    mark_boot([u for u in out if u["name"].startswith("bmhd")],
               "software does not start user code")
    return out


def next_boot(dap: Link, chip, ucbs):
    """Compare what the next reset installs from the UCBs with the live DMU registers.

    It works from the ORIG/COPY pairs that read_ucbs judged. Returns a list of
    (level, message) pairs."""
    pairs = {u["name"]: u for u in ucbs}
    at_next_reset, installed, notes = {}, {}, []
    for name, off, reg in NEXT_BOOT_WORDS:
        installed[name] = read_word_if_known(dap, getattr(chip, reg))
        entry = pairs[name]
        value = None
        if entry["in_use"] is None:
            notes.append(("warn", "UCB_%s has no readable valid ORIG or COPY; its next-boot "
                          "setting cannot be checked" % name.upper()))
        elif entry[entry["in_use"]].endswith("(read-protected)"):
            # A CONFIRMED UCB cannot change without its password. The next reset
            # therefore installs the same setting as the last one.
            value = installed[name]
            notes.append(("warn", "UCB_%s is CONFIRMED (read-protected); its current "
                          "setting stays at the next reset and is hard to undo"
                          % name.upper()))
        else:
            value = dap.try_read_word(entry["in_use_addr"] + off)
        at_next_reset[name] = value
    fields = (*FIELDS, ("dflash", DF_L, "DFLASH write protection"))
    out = notes + protection_report(at_next_reset, installed, fields, NO_PASSWORD, True)
    if at_next_reset["dbg"] is not None and at_next_reset["dbg"] & OCDSDIS:
        out.append(("warn", "after the next reset OCDS is disabled (OCDSDIS): no breakpoints "
                    "or core halt without the UCB_DBG password, so TC3xx PFLASH write/erase "
                    "runs without halting CPU0"))
    return out or [("ok", "no protection change pending at the next reset")]
