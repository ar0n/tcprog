# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""What the UCB checks of every family share: confirmation codes, UCB
names, BMHD locations, ORIG/COPY helpers and the next boot evaluation."""
import os

from ..bmhd import TC2_BMHD_SIZE
from ..flash import family_layout, tc2xx, tc3xx, tc4xx
from ..util import Fail

# 0x43211234 is UNLOCKED on all three families; any value other than
# UNLOCKED/CONFIRMED, erased included, is ERRORED.
UNLOCKED, CONFIRMED, ERASED = 0x43211234, 0x57B5327F, 0x00000000

# Protection words compared at the next reset, the same bits on TC2xx and
# TC3xx: RPRO (bit 31) of the PFLASH and DFLASH words, DBGIFLCK and OCDSDIS of
# the DBG word; DFLASH write protection (TC3xx PROCONDF bit 0).
RPRO, DF_L, OCDSDIS, DBGIFLCK = 1 << 31, 1 << 0, 1 << 0, 1 << 1

FIELDS = (("pflash", RPRO, "PFLASH read protection"),
          ("dflash", RPRO, "DFLASH read protection"),
          ("dbg", DBGIFLCK, "debug lock (DBGIFLCK)"),
          ("dbg", OCDSDIS, "OCDS lock (OCDSDIS)"))

UNDO = " Do not reset; undo the UCB change first."


def ucb_name(chip, addr):
    """UCB_<name> for an address in one of the chip's UCB windows."""
    layout = family_layout(chip.family)
    for window, (base, size) in enumerate(layout.ucb_ranges):
        if base <= addr < base + size:
            index = (addr - base) // layout.ucb_size
            return "UCB_" + layout.ucb_names.get(
                (window, index), layout.ucb_name_format.format(window=window, index=index))
    return "UCB_?"


def ucb_base_addr(chip):
    """Base of the chip's first UCB range, where UCB index 0 sits."""
    ucb = chip.first_range("ucb")
    if ucb is None:
        raise Fail("no UCB region known for this target; pass -c/--chip or --device",
                   os.EX_USAGE)
    return ucb.base


def read_words_or_zero(dap, addr, size):
    """`size` bytes from addr, word by word; a word that does not answer reads
    as 0, so the header checks report it instead of the read failing."""
    return b"".join((dap.try_read_word(addr + off) or 0).to_bytes(4, "little")
                    for off in range(0, size, 4))


def bmhd_blocks(chip):
    """The BMHD blocks tcprog knows for this chip, in address order.
    -> [(name, addr, size)]. TC4xx: the four BMHD UCBs; TC3xx: the four BMHD
    ORIG UCBs, then their four COPYs; TC2xx: BMHD0..3 in PFLASH."""
    if chip.family == "tc4xx":
        layout = tc4xx.LAYOUT
        base = layout.ucb_ranges[0][0]
        return [(name, base + index * layout.ucb_size, layout.ucb_size)
                for name, index in layout.ucb_indices.items()]
    if chip.family == "tc2xx":
        return [("bmhd%d" % n, addr, TC2_BMHD_SIZE)
                for n, addr in enumerate(tc2xx.LAYOUT.pflash_bmhd_addrs)]
    layout = tc3xx.LAYOUT
    base = ucb_base_addr(chip)
    names = [name for name in layout.ucb_indices if name.startswith("bmhd")]
    return ([(name + "_orig", base + layout.ucb_indices[name] * layout.ucb_size, layout.ucb_size)
             for name in names] +
            [(name + "_copy", base + layout.ucb_indices[name] * layout.ucb_size + layout.copy_off,
              layout.ucb_size) for name in names])


def confirm_state(word):
    """UNLOCKED / CONFIRMED, else ERRORED (the erased value 0 included)."""
    if word == UNLOCKED:
        return "UNLOCKED"
    if word == CONFIRMED:
        return "CONFIRMED"
    return "ERRORED"


def is_unknown_confirmation(word):
    """True for a confirmation word that is neither UNLOCKED, CONFIRMED nor erased."""
    return confirm_state(word) == "ERRORED" and word != ERASED


def orig_copy_addrs(layout, block):
    """{"orig"/"copy": (UCB address, confirmation word address)} for the UCB
    whose ORIG is at `block`."""
    copy = block + layout.copy_off
    return {"orig": (block, block + layout.confirm_off),
            "copy": (copy, copy + layout.copy_confirm_off)}


def confirmation_in_use(states):
    """The confirmation in use: ORIG if UNLOCKED or CONFIRMED, else COPY if so,
    else None."""
    return next((half for half in ("orig", "copy")
                 if states[half].startswith(("UNLOCKED", "CONFIRMED"))), None)


def mark_boot(bmhds, fallback):
    """Mark the first BMHD, in order 0..3, whose UCB and header are valid as
    "boot"; with none, the startup code does `fallback`, a problem on BMHD0."""
    boot = next((u for u in bmhds if u["bmhd"] is not None and u["bmhd_valid"]), None)
    if boot is not None:
        boot["boot"] = True
    else:
        bmhds[0]["problems"].append("no valid boot mode header in BMHD0..3: the startup "
                                    + fallback)


def protection_report(at_next_reset, installed, watched_bits, no_password_texts, written):
    """The next boot validation both families share. nxt/live: {"pflash",
    "dflash", "dbg", ...: protection word or None} as the next reset installs
    it and as installed now. Lists every field of `fields` that changes, and
    judges flash read protection: with DBGIFLCK it opens only with the
    password; without it, a LOCKOUT (`no_password` says why; `written` False
    for an image not written yet). -> [(level, message)]"""
    out = []
    for key, mask, label in watched_bits:
        if at_next_reset.get(key) is None or installed.get(key) is None:
            continue
        now, then = bool(installed[key] & mask), bool(at_next_reset[key] & mask)
        if now != then:
            out.append(("warn", "%s changes at the next reset: %s -> %s"
                        % (label, "on" if now else "off", "on" if then else "off")))

    def no_password_lock(state):
        """Read protection on and no debug password: debug stays locked."""
        return bool((state["pflash"] | state["dflash"]) & RPRO
                    and not state["dbg"] & DBGIFLCK)

    if None in (at_next_reset["pflash"], at_next_reset["dflash"], at_next_reset["dbg"]):
        return out
    already = None not in (installed["pflash"], installed["dflash"], installed["dbg"]) \
        and no_password_lock(installed)
    if no_password_lock(at_next_reset) and already:
        out.append(("warn", "flash read protection with no debug password is already in "
                    "effect: %s" % no_password_texts[0]))
    elif no_password_lock(at_next_reset):
        out.append(("lockout", "after the next reset flash read protection keeps debug "
                    "locked and no debug password is configured: %s.%s"
                    % (no_password_texts[1], UNDO if written else "")))
    elif (at_next_reset["pflash"] | at_next_reset["dflash"]) & RPRO:
        out.append(("warn", "after the next reset debug opens only with the UCB_DBG "
                    "password (--debug-unlock-pw)"))
    return out


def read_word_if_known(dap, addr):
    """The word at addr, or None if it does not answer or the address is unknown."""
    return None if addr is None else dap.try_read_word(addr)
