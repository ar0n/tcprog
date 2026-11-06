# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Code that the UCB checks of every family share.

This covers the confirmation codes, UCB names, the BMHD locations, helpers for
ORIG/COPY pairs and the next boot validation."""
import os

from ..bmhd import TC2_BMHD_SIZE
from ..flash import family_layout, tc2xx, tc3xx, tc4xx
from ..link import Link
from ..util import Fail

# The confirmation codes. 0x43211234 means UNLOCKED on all three families. Any
# value other than UNLOCKED or CONFIRMED counts as ERRORED, and that includes the
# erased value.
UNLOCKED, CONFIRMED, ERASED = 0x43211234, 0x57B5327F, 0x00000000

# Bits of the protection words that the next boot validation compares. TC2xx and
# TC3xx use the same bits. RPRO is bit 31 of the PFLASH and DFLASH words.
# DBGIFLCK and OCDSDIS are bits of the DBG word. DF_L is the DFLASH write
# protection, bit 0 of PROCONDF on TC3xx.
RPRO, DF_L, OCDSDIS, DBGIFLCK = 1 << 31, 1 << 0, 1 << 0, 1 << 1

FIELDS = (("pflash", RPRO, "PFLASH read protection"),
          ("dflash", RPRO, "DFLASH read protection"),
          ("dbg", DBGIFLCK, "debug lock (DBGIFLCK)"),
          ("dbg", OCDSDIS, "OCDS lock (OCDSDIS)"))

UNDO = " Do not reset; undo the UCB change first."


def ucb_name(chip, addr):
    """Returns the UCB_<name> of an address inside one of the chip's UCB windows."""
    layout = family_layout(chip.family)
    for window, (base, size) in enumerate(layout.ucb_ranges):
        if base <= addr < base + size:
            index = (addr - base) // layout.ucb_size
            return "UCB_" + layout.ucb_names.get(
                (window, index), layout.ucb_name_format.format(window=window, index=index))
    return "UCB_?"


def ucb_base_addr(chip):
    """Returns the base of the chip's first UCB range, which is where UCB index 0 sits."""
    ucb = chip.first_range("ucb")
    if ucb is None:
        raise Fail("no UCB region known for this target; pass -c/--chip or --device",
                   os.EX_USAGE)
    return ucb.base


def read_words_or_zero(dap: Link, addr, size):
    """Read `size` bytes from addr one word at a time.

    A word that does not answer reads as 0. The header checks then report the
    bad value, instead of the whole read failing."""
    return b"".join((dap.try_read_word(addr + off) or 0).to_bytes(4, "little")
                    for off in range(0, size, 4))


def bmhd_blocks(chip):
    """Returns the BMHD blocks tcprog knows for this chip as (name, addr, size) tuples.

    On TC4xx these are the four BMHD UCBs. On TC3xx they are the four BMHD ORIG
    UCBs followed by their four COPYs. On TC2xx they are BMHD0..3 in PFLASH."""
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
    """Returns "UNLOCKED" or "CONFIRMED" for those codes and "ERRORED" for any other word, 0 included."""
    if word == UNLOCKED:
        return "UNLOCKED"
    if word == CONFIRMED:
        return "CONFIRMED"
    return "ERRORED"


def is_unknown_confirmation(word):
    """Returns True for a confirmation word that is neither UNLOCKED, CONFIRMED nor erased."""
    return confirm_state(word) == "ERRORED" and word != ERASED


def orig_copy_addrs(layout, block):
    """Returns the addresses of the UCB whose ORIG is at `block`.

    The dict has the keys "orig" and "copy". Each value is a tuple of the UCB
    address and the address of its confirmation word."""
    copy = block + layout.copy_off
    return {"orig": (block, block + layout.confirm_off),
            "copy": (copy, copy + layout.copy_confirm_off)}


def confirmation_in_use(states):
    """Returns which half the startup software uses, "orig" or "copy", or None.

    The ORIG is used if it is UNLOCKED or CONFIRMED. Otherwise the COPY is used
    if it is. If neither is, the result is None."""
    return next((half for half in ("orig", "copy")
                 if states[half].startswith(("UNLOCKED", "CONFIRMED"))), None)


def mark_boot(bmhds, fallback):
    """Mark the BMHD that the part boots from.

    The startup code takes the first BMHD, in the order 0..3, whose UCB and
    header are both valid, and this entry gets "boot" set. If none is valid, the
    startup code does what `fallback` describes, and that is recorded as a
    problem on BMHD0."""
    boot = next((u for u in bmhds if u["bmhd"] is not None and u["bmhd_valid"]), None)
    if boot is not None:
        boot["boot"] = True
    else:
        bmhds[0]["problems"].append("no valid boot mode header in BMHD0..3: the startup "
                                    + fallback)


def protection_report(at_next_reset, installed, watched_bits, no_password_texts, written):
    """Run the part of the next boot validation that TC2xx and TC3xx share.

    `at_next_reset` and `installed` map "pflash", "dflash", "dbg" and so on to a
    protection word, or to None if it is not known. The first holds what the next
    reset installs, the second what is installed now. Every bit in
    `watched_bits` that changes between the two gives a warning.

    It then judges flash read protection. With DBGIFLCK set, debug opens only
    with the password. Without DBGIFLCK it is a lockout, and
    `no_password_texts` gives the reason. `written` is False when the UCBs come
    from an image that is not written yet. Returns a list of (level, message)
    pairs."""
    out = []
    for key, mask, label in watched_bits:
        if at_next_reset.get(key) is None or installed.get(key) is None:
            continue
        now, then = bool(installed[key] & mask), bool(at_next_reset[key] & mask)
        if now != then:
            out.append(("warn", "%s changes at the next reset: %s -> %s"
                        % (label, "on" if now else "off", "on" if then else "off")))

    def no_password_lock(state):
        """Returns True if read protection is on without a debug password, so debug stays locked."""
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


def read_word_if_known(dap: Link, addr):
    """Returns the word at addr, or None if it does not answer or the address is unknown."""
    return None if addr is None else dap.try_read_word(addr)
