# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""AURIX TC2xx UCBs, BMHDs and the next boot validation.

On TC2xx each configuration has one UCB, and the copies of its words sit inside
that UCB. UCB_OTP and UCB_HSMCOTP hold several configuration sets. The BMHDs are
in PFLASH. This module also checks a UCB image before tcprog writes it."""
from ..bmhd import parse_bmhd_tc2, validate_bmhd_tc2
from ..flash.tc2xx import LAYOUT
from ..link import Link
from .common import (
    DBGIFLCK,
    ERASED,
    FIELDS,
    RPRO,
    UNDO,
    bmhd_blocks,
    confirm_state,
    is_unknown_confirmation,
    mark_boot,
    protection_report,
    ucb_base_addr,
)

# The UCBs that the startup software evaluates. Each entry has these fields:
#   - the UCB name;
#   - the UCB index;
#   - the number of configuration sets in the UCB, each 0x80 bytes long;
#   - the offsets of the configuration words in a set;
#   - the FPRO bit that shows the UCB is confirmed;
#   - the FPRO bit that shows its protection is disabled, or None if there is none.
# Each configuration word has its copy 0x10 bytes further on. The password
# PW0..PW7 sits at +0x20 and its copy at +0x40. UCB_IFX (index 4) and UCB_HSMCFG
# (index 7) hold Infineon production data and are not listed.
EVALUATED_UCBS = (("pflash", 0, 1, (0x00, 0x04), 0, 1),
                  ("dflash", 1, 1, (0x00,), 2, 3),
                  ("hsmcotp", 2, 2, (0x00,), 4, None),
                  ("otp", 3, 8, (0x00, 0x04, 0x20, 0x24), 6, None),
                  ("dbg", 5, 1, (0x00,), 8, 9),
                  ("hsm", 6, 1, (0x00,), 10, None))

# The UCBs that hold a password PW0..PW7 at +0x20, with its copy at +0x40.
PASSWORD_UCBS = ("UCB_PFLASH", "UCB_DFLASH", "UCB_DBG")

# The FPRO register shows which UCBs are confirmed and where Disable Protection
# is in effect.
FPRO = 0xF800201C

# The FLASH0 register that each configuration word is installed into at reset.
INSTALLED_REGS = {("pflash", 0x00): 0xF8002020, ("pflash", 0x04): 0xF8002024,
        ("dflash", 0x00): 0xF8002030, ("hsmcotp", 0x00): 0xF8002034,
        ("otp", 0x00): 0xF8002038, ("otp", 0x04): 0xF800203C,
        ("otp", 0x20): 0xF8002048, ("otp", 0x24): 0xF800204C,
        ("dbg", 0x00): 0xF8002058, ("hsm", 0x00): 0xF800205C}

REGISTER_NAMES = {("pflash", 0x00): "PROCONP0", ("pflash", 0x04): "PROCONP1",
         ("dflash", 0x00): "PROCOND", ("hsmcotp", 0x00): "PROCONHSMCOTP",
         ("otp", 0x00): "PROCONOTP0", ("otp", 0x04): "PROCONOTP1",
         ("otp", 0x20): "PROCONWOP0", ("otp", 0x24): "PROCONWOP1",
         ("dbg", 0x00): "PROCONDBG", ("hsm", 0x00): "PROCONHSM"}

# The UCBs that tcprog writes, by index. An errored UCB_OTP or UCB_HSMCOTP set
# turns on every protection bit it holds, and for OTP that is permanent. tcprog
# therefore does not write those two.
WRITABLE_UCBS = {0: "pflash", 1: "dflash", 5: "dbg"}

# Bits of PROCONHSMCOTP. HSMBOOTEN is bit 0. DESTDBG is bits 12:11, and the
# value 11 selects destructive debug entry. S6ROM is bit 6, S16ROM and S17ROM are
# bits 16 and 17.
HSMBOOTEN = 1 << 0
DESTDBG = 3 << 11
HSM_ROM = 1 << 6 | 3 << 16

# What flash read protection without a debug password means for the user. The
# first text applies when it is already in effect, the second when it takes
# effect at the next reset.
NO_PASSWORD = ("whether the startup software accepts the UCB_DBG password after a "
               "reset is not documented",
               "whether the startup software still accepts the UCB_DBG password then "
               "is not documented")


def read_bmhds(dap: Link, chip):
    """Read the four BMHDs in PFLASH in the order the startup software checks them.

    Returns a list of (name, addr, header, valid, problems) tuples. The header
    is None when one of its words does not answer, which is what blank PFLASH
    does because it fails the read ECC."""
    out: list[tuple[str, int, bytes | None, bool, list[str]]] = []
    for name, addr, size in bmhd_blocks(chip):
        words = []
        for off in range(0, size, 4):
            word = dap.try_read_word(addr + off)
            if word is None:
                # After a failed read, the link answers again only once the
                # connect sequence has been sent.
                dap.connect()
                break
            words.append(word)
        if len(words) < size // 4:
            out.append((name, addr, None, False, []))
            continue
        header = b"".join(word.to_bytes(4, "little") for word in words)
        ok, problems = validate_bmhd_tc2(header, chip)
        out.append((name, addr, header, ok, problems))
    return out


def _reconnecting_reader(dap: Link):
    """Returns a function read(addr) that returns the word at addr, or None.

    After a failed read, the link answers again only once the connect sequence
    has been sent, so the function sends it after every failure."""
    def read(addr):
        word = dap.try_read_word(addr)
        if word is None:
            dap.connect()
        return word
    return read


def _judge_ucb(read, name, addr, offsets, protected):
    """Judge one TC2xx UCB, or one configuration set, at `addr`.

    The startup software uses the original of each word unless it fails the ECC,
    and then uses its copy. If a word fails in both places, or the confirmation
    is neither UNLOCKED nor CONFIRMED, the UCB is errored and the device does not
    boot. A read-protected UCB does not answer at all.

    Returns an entry dict. Its "config_words" holds the configuration words the
    startup software would use."""
    orig, copy = read(addr + 0x70), read(addr + 0x78)
    source = "orig" if orig is not None else "copy" if copy is not None else None
    problems, warnings, config_words = [], [], {}
    if source is None and protected:
        state = "CONFIRMED (read-protected)"
    elif source is None:
        state = "unreadable -> ERRORED"
        problems.append("%s confirmation and its copy do not answer: errored, the device "
                        "does not boot" % name)
    else:
        confirmation = orig if source == "orig" else copy
        if confirmation == ERASED:
            state = "ERASED (errored)"
        elif is_unknown_confirmation(confirmation):
            state = "0x%08X (errored)" % confirmation
        else:
            state = confirm_state(confirmation)
        if state not in ("UNLOCKED", "CONFIRMED"):
            problems.append("%s is %s: the device does not boot" % (name, state))
        if source == "copy":
            warnings.append("%s confirmation does not answer; its copy is in use" % name)
        elif copy is not None and copy != orig:
            warnings.append("%s confirmation 0x%08X and its copy 0x%08X differ; the "
                            "original is used" % (name, orig, copy))
        if state == "UNLOCKED" and read(addr + 0x74) not in (0, None):
            warnings.append("%s: the word after the confirmation is not 0, so confirming "
                            "it by over-programming would leave an ECC error" % name)
    if source is not None:
        password_offsets = [(0x20 + 4 * k, 0x40 + 4 * k) for k in range(8)] if name in PASSWORD_UCBS else []
        for off, copy_off in [(off, off + 0x10) for off in offsets] + password_offsets:
            word, copy_word = read(addr + off), read(addr + copy_off)
            if word is None and copy_word is None:
                problems.append("%s +0x%02X and its copy do not answer: errored, the device "
                                "does not boot" % (name, off))
            elif word is None:
                warnings.append("%s +0x%02X does not answer; its copy is in use" % (name, off))
            elif copy_word is not None and word != copy_word:
                warnings.append("%s +0x%02X 0x%08X and its copy 0x%08X differ; the original "
                                "is used" % (name, off, word, copy_word))
            if off in offsets:
                config_words[off] = word if word is not None else copy_word
    def word_state(word):
        if word is None:
            return "read-protected" if protected else "unreadable"
        return "ERASED" if word == ERASED else confirm_state(word)
    return {"addr": addr, "state": state, "orig": word_state(orig), "copy": word_state(copy),
            "orig_word": orig, "copy_word": copy, "in_use": source, "bmhd": None,
            "config_words": config_words,
            "problems": problems, "warnings": warnings}


def read_ucbs(dap: Link, chip):
    """Read and judge the BMHDs and UCBs of a TC2xx (AURIX 1G) part.

    BMHD0..3 come first, read from PFLASH, and the first valid one is marked
    "boot". A header location that does not read is reported as blank or
    unreadable. After them come every UCB and configuration set that the startup
    software evaluates."""
    base = ucb_base_addr(chip)
    out = []
    for name, addr, header, ok, problems in read_bmhds(dap, chip):
        out.append({"name": name, "addr": addr,
                    "state": "in PFLASH" if header is not None
                    else "in PFLASH, blank or unreadable",
                    "orig": None, "copy": None, "orig_word": None, "copy_word": None,
                    "in_use": None, "bmhd": None if header is None else parse_bmhd_tc2(header),
                    "bmhd_valid": ok, "bmhd_problems": problems, "problems": []})
    mark_boot(out, "software starts the Generic Bootstrap Loader if HSM boot and Boot "
                    "Mode Lock are off, else it waits in an endless loop")
    read = _reconnecting_reader(dap)
    return out + _ucb_entries(read, base, read(FPRO))


def _ucb_entries(read, base, fpro):
    """Judge every UCB and configuration set that the startup software evaluates.

    The words come from read(addr). `fpro` is the live FPRO register, or None if
    it is unknown."""
    out = []
    for name, index, sets, offsets, proin, prodis in EVALUATED_UCBS:
        protected = (fpro is not None and prodis is not None
                     and fpro >> proin & 1 and not fpro >> prodis & 1)
        for n in range(sets):
            label = "UCB_%s" % name.upper() + (" set %d" % n if sets > 1 else "")
            entry = _judge_ucb(read, label, base + index * LAYOUT.ucb_size + n * 0x80,
                             offsets, protected)
            entry.update({"name": name + ("%d" % n if sets > 1 else ""), "ucb": name,
                          "set": n, "confirmed_before": bool(fpro is not None
                                                             and fpro >> proin & 1)})
            out.append(entry)
    return out


def check_image(dap: Link, chip, image_word):
    """Judge the TC2xx UCBs as they will be after a write.

    image_word(addr) returns the image's word at addr, or None where the image
    has no data. The part supplies the words the image leaves out.

    Returns (problems, warnings) for the UCBs that the image writes, plus the
    result of the next boot validation. A problem or a lockout makes the caller
    refuse the write."""
    base = ucb_base_addr(chip)
    read = _reconnecting_reader(dap)

    def word_after_write(addr):
        word = image_word(addr)
        return word if word is not None else read(addr)

    written_ucbs = {name for index, name in WRITABLE_UCBS.items()
               if any(image_word(base + index * LAYOUT.ucb_size + off) is not None
                      for off in range(0, LAYOUT.ucb_size, 4))}
    entries = _ucb_entries(word_after_write, base, read(FPRO))
    problems, warnings = [], []
    for entry in entries:
        if entry["ucb"] not in written_ucbs:
            continue
        problems += entry["problems"]
        warnings += entry["warnings"]
        if entry["state"] == "CONFIRMED":
            problems.append("the image confirms UCB_%s; tcprog writes TC2xx UCBs only "
                            "UNLOCKED" % entry["ucb"].upper())
    for level, message in next_boot(dap, entries, written=False):
        if level == "lockout":
            problems.append(message)
        elif level == "warn":
            warnings.append(message)
    return problems, warnings


def _next_values(ucbs):
    """Work out the configuration words that the next reset installs.

    It uses the sets that read_ucbs judged. A UCB with a single set counts if it
    is UNLOCKED or CONFIRMED. UCB_OTP and UCB_HSMCOTP take their first set if it
    is UNLOCKED or CONFIRMED, OR-ed with every later CONFIRMED set. Returns a
    dict that maps (ucb, offset) to the value, or to None where a UCB is errored
    or cannot be read."""
    out = {}
    for name, _, _, offsets, _, _ in EVALUATED_UCBS:
        entries = [u for u in ucbs if u.get("ucb") == name]
        for off in offsets:
            value = None
            first = entries[0]
            if first["state"] in ("UNLOCKED", "CONFIRMED") and all(
                    u["state"] in ("UNLOCKED", "CONFIRMED") for u in entries):
                value = first["config_words"].get(off)
                for later in entries[1:]:
                    if later["state"] == "CONFIRMED" and value is not None:
                        extra = later["config_words"].get(off)
                        value = None if extra is None else value | extra
            out[(name, off)] = value
    return out


def next_boot(dap: Link, ucbs, written=True):
    """Compare what the next reset installs with the live FLASH0 registers.

    `written` is False when the UCBs come from an image that is not written yet.
    Returns a list of (level, message) pairs, where level is "ok", "warn" or
    "lockout"."""
    read = _reconnecting_reader(dap)
    at_next_reset = _next_values(ucbs)
    installed = {key: read(addr) for key, addr in INSTALLED_REGS.items()}
    for key in at_next_reset:
        # A CONFIRMED UCB is read-protected and cannot change without its
        # password, so the next reset installs what the last one did.
        if at_next_reset[key] is None and any(u.get("ucb") == key[0] and
                                    u["state"] == "CONFIRMED (read-protected)" for u in ucbs):
            at_next_reset[key] = installed[key]

    def shared_words(state):
        return {"pflash": state[("pflash", 0x00)], "dflash": state[("dflash", 0x00)],
                "dbg": state[("dbg", 0x00)], "hsmcotp": state[("hsmcotp", 0x00)],
                "hsm": state[("hsm", 0x00)]}
    out = protection_report(
        shared_words(at_next_reset), shared_words(installed),
        (*FIELDS, ("hsmcotp", HSMBOOTEN, "HSM boot (HSMBOOTEN)"),
         ("hsm", DBGIFLCK, "HSM debug lock (PROCONHSM.DBGIFLCK)")),
        NO_PASSWORD, written)
    for key in (("pflash", 0x00), ("pflash", 0x04)):
        if None not in (at_next_reset[key], installed[key]) and (at_next_reset[key] ^ installed[key]) & ~RPRO:
            out.append(("warn", "%s sector write locks change at the next reset: 0x%08X -> "
                        "0x%08X" % (REGISTER_NAMES[key], installed[key] & ~RPRO, at_next_reset[key] & ~RPRO)))
    for key in (("otp", 0x00), ("otp", 0x04), ("otp", 0x20), ("otp", 0x24)):
        if None not in (at_next_reset[key], installed[key]) and at_next_reset[key] & ~installed[key]:
            out.append(("warn", "%s gains bits 0x%08X at the next reset: those sectors become "
                        "%s for good" % (REGISTER_NAMES[key], at_next_reset[key] & ~installed[key],
                                         "read-only (OTP)" if key[1] < 0x20
                                         else "write-page-once")))
    hsmcotp, hsmcotp_now = at_next_reset[("hsmcotp", 0x00)], installed[("hsmcotp", 0x00)]
    if None not in (hsmcotp, hsmcotp_now):
        if hsmcotp & ~hsmcotp_now & HSM_ROM:
            out.append(("warn", "PROCONHSMCOTP makes HSM code sectors read-only (OTP) for good "
                        "at the next reset"))
        if hsmcotp & DESTDBG == DESTDBG and hsmcotp_now & DESTDBG != DESTDBG:
            out.append(("warn", "destructive debug entry (DESTDBG) at the next reset: opening "
                        "debug with the password then disables CAN and FlexRay on this device "
                        "for good"))
        if hsmcotp & HSMBOOTEN and not hsmcotp_now & HSMBOOTEN:
            out.append(("warn", "HSM boot is enabled at the next reset: without HSM firmware "
                        "in the HSM code sectors the device does not boot"))
    for u in ucbs:
        if u.get("ucb") and u["state"] == "CONFIRMED" and not u["confirmed_before"]:
            effect = {"otp": "it can never be changed again",
                      "hsmcotp": "it can never be changed again",
                      "hsm": "only the HSM can change it"}.get(u["ucb"],
                                                              "it is changed only with its "
                                                              "password")
            out.append(("warn", "UCB_%s%s becomes CONFIRMED at the next reset: %s"
                        % (u["ucb"].upper(), " set %d" % u["set"] if u["name"] != u["ucb"]
                           else "", effect)))
    hsm = at_next_reset[("hsm", 0x00)]
    if None not in (hsmcotp, hsm) and hsmcotp & HSMBOOTEN and hsm & DBGIFLCK:
        out.append(("lockout", "after the next reset the HSM keeps the debug interface "
                    "locked (PROCONHSM.DBGIFLCK with HSM boot on); no password opens it, "
                    "only HSM firmware." + (UNDO if written else "")))
    return out or [("ok", "no protection change pending at the next reset")]
