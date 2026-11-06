# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""AURIX TC2xx UCBs: one UCB per configuration with its copies inside it
(UCB_OTP and UCB_HSMCOTP in several sets), the BMHDs in PFLASH, the next
boot validation and the check of a UCB image before a write."""
from ..bmhd import parse_bmhd_tc2, validate_bmhd_tc2
from ..flash.tc2xx import LAYOUT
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

# The UCBs the startup software evaluates: (name, UCB index, number of
# configuration sets of 0x80 bytes, offsets of the configuration words, FPRO
# bit of the confirmed state, FPRO bit of "protection disabled" or None). Each
# word has its copy 0x10 further on, the password PW0..PW7 at +0x20 its copy
# at +0x40. UCB_IFX (4) and UCB_HSMCFG (7) hold Infineon production data.
EVALUATED_UCBS = (("pflash", 0, 1, (0x00, 0x04), 0, 1),
                  ("dflash", 1, 1, (0x00,), 2, 3),
                  ("hsmcotp", 2, 2, (0x00,), 4, None),
                  ("otp", 3, 8, (0x00, 0x04, 0x20, 0x24), 6, None),
                  ("dbg", 5, 1, (0x00,), 8, 9),
                  ("hsm", 6, 1, (0x00,), 10, None))

# The UCBs with a password PW0..PW7 at +0x20 (copy at +0x40).
PASSWORD_UCBS = ("UCB_PFLASH", "UCB_DFLASH", "UCB_DBG")

# FPRO: the confirmed state of each UCB and Disable Protection in effect.
FPRO = 0xF800201C

# The FLASH0 register each configuration word is installed into at reset.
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

# The UCBs tcprog writes, by index. An errored UCB_OTP or UCB_HSMCOTP set
# turns on every protection bit it holds (OTP for good), so those are not written.
WRITABLE_UCBS = {0: "pflash", 1: "dflash", 5: "dbg"}

# PROCONHSMCOTP: HSMBOOTEN (bit 0), DESTDBG (bits 12:11, 11 = destructive
# debug entry), S6ROM (bit 6), S16ROM and S17ROM (bits 16, 17).
HSMBOOTEN = 1 << 0
DESTDBG = 3 << 11
HSM_ROM = 1 << 6 | 3 << 16

# What read protection without a debug password means: (already in effect,
# after the next reset).
NO_PASSWORD = ("whether the startup software accepts the UCB_DBG password after a "
               "reset is not documented",
               "whether the startup software still accepts the UCB_DBG password then "
               "is not documented")


def read_bmhds(dap, chip):
    """The four TC2xx BMHDs in PFLASH, in the order the startup software checks
    them. -> [(name, addr, header bytes or None, valid, problems)]; None where
    a word does not answer (blank PFLASH fails the read ECC)."""
    out: list[tuple[str, int, bytes | None, bool, list[str]]] = []
    for name, addr, size in bmhd_blocks(chip):
        words = []
        for off in range(0, size, 4):
            word = dap.try_read_word(addr + off)
            if word is None:
                # After a failed read the link answers again only after the
                # connect sequence.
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


def _reconnecting_reader(dap):
    """read(addr) -> word or None; after a failed read the link answers again
    only after the connect sequence."""
    def read(addr):
        word = dap.try_read_word(addr)
        if word is None:
            dap.connect()
        return word
    return read


def _judge_ucb(read, name, addr, offsets, protected):
    """Judge one TC2xx UCB (or configuration set) at `addr`: the original of
    each word is used unless it fails the ECC, then its copy; a word failing in
    both, or a confirmation other than UNLOCKED or CONFIRMED, makes the UCB
    errored and the device does not boot. A read-protected UCB does not answer
    at all. -> entry dict; "config_words" holds the configuration words in use."""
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


def read_ucbs(dap, chip):
    """TC2xx (AURIX 1G): BMHD0..3 from PFLASH (STADABM | BMI|BMHDID | range |
    CRC), the first valid one marked "boot", then every UCB (and configuration
    set) the startup software evaluates. A header location that does not read
    is blank or unreadable."""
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
    """Every TC2xx UCB and configuration set the startup software evaluates,
    judged from read(addr); `fpro` is the live FPRO (None if unknown)."""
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


def check_image(dap, chip, image_word):
    """Judge the TC2xx UCBs as they will be after a write: image_word(addr) is
    the image's word at addr or None, the part answers for the rest. -> (problems,
    warnings) for the UCBs the image writes, plus the next boot validation of
    the result; a problem or a lockout refuses the write."""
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
    """{(ucb, offset): value} the next reset installs, from the sets read_ucbs
    judged: a single-set UCB if UNLOCKED or CONFIRMED; UCB_OTP and UCB_HSMCOTP
    from their first set if so, or-ed with every further CONFIRMED set. None
    where a UCB is errored or not readable."""
    out = {}
    for name, _index, _sets, offsets, _proin, _prodis in EVALUATED_UCBS:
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


def next_boot(dap, ucbs, written=True):
    """TC2xx: what the next reset installs compared with the live FLASH0
    registers. -> [(level, message)], level "ok" / "warn" / "lockout". With
    `written` False the UCBs are an image not written yet."""
    read = _reconnecting_reader(dap)
    at_next_reset = _next_values(ucbs)
    installed = {key: read(addr) for key, addr in INSTALLED_REGS.items()}
    for key in at_next_reset:
        # A read-protected (CONFIRMED) UCB cannot change without its password:
        # the next reset installs what the last one did.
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
