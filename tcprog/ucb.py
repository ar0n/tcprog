# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The UCBs and boot mode headers the startup software evaluates, read and judged
per family, and the TC2xx/TC3xx next boot validation. Read-only."""
import os

from .flash import LAYOUT_TC2XX, LAYOUT_TC3XX, LAYOUT_TC4XX, driven_layout
from .bmhd import (TC2_BMHD_SIZE, parse_bmhd_tc2, parse_bmhd_tc3, parse_bmhd_tc4,
                   validate_bmhd_tc2, validate_bmhd_tc3, validate_bmhd_tc4)
from .util import Fail

# 0x43211234 is UNLOCKED on all three families; any value other than
# UNLOCKED/CONFIRMED, erased included, is ERRORED.
_UNLOCKED, _CONFIRMED, _ERASED = 0x43211234, 0x57B5327F, 0x00000000

def ucb_name(chip, addr):
    """UCB_<name> for an address in one of the chip's UCB windows."""
    layout = driven_layout(chip.family)
    for window, (base, size) in enumerate(layout.ucb_windows):
        if base <= addr < base + size:
            index = (addr - base) // layout.ucb_size
            return "UCB_" + layout.ucb_names.get(
                (window, index), layout.ucb_unnamed.format(window=window, index=index))
    return "UCB_?"


def _ucb_base(chip):
    """Base of the chip's first UCB range, where UCB index 0 sits."""
    ucb = chip.first("ucb")
    if ucb is None:
        raise Fail("no UCB region known for this target; pass -c/--chip or --device",
                   os.EX_USAGE)
    return ucb.base


def _read_header(dap, addr, size):
    """`size` bytes from addr, word by word; a word that does not answer reads
    as 0, so the header checks report it instead of the read failing."""
    return b"".join((dap.try_read_word(addr + off) or 0).to_bytes(4, "little")
                    for off in range(0, size, 4))


def bmhd_blocks(chip):
    """The BMHD blocks tcprog knows for this chip, in address order.
    -> [(name, addr, size)]. TC4xx: the four BMHD UCBs; TC3xx: the four BMHD
    ORIG UCBs, then their four COPYs; TC2xx: BMHD0..3 in PFLASH."""
    if chip.family == "tc4xx":
        layout = LAYOUT_TC4XX
        base = layout.ucb_windows[0][0]
        return [(name, base + index * layout.ucb_size, layout.ucb_size)
                for name, index in layout.ucbs.items()]
    if chip.family == "tc2xx":
        return [("bmhd%d" % n, addr, TC2_BMHD_SIZE)
                for n, addr in enumerate(LAYOUT_TC2XX.pflash_bmhds)]
    layout = LAYOUT_TC3XX
    base = _ucb_base(chip)
    names = [name for name in layout.ucbs if name.startswith("bmhd")]
    return ([(name + "_orig", base + layout.ucbs[name] * layout.ucb_size, layout.ucb_size)
             for name in names] +
            [(name + "_copy", base + layout.ucbs[name] * layout.ucb_size + layout.copy_off,
              layout.ucb_size) for name in names])


def _confirm_state(word):
    """UNLOCKED / CONFIRMED, else ERRORED (the erased value 0 included)."""
    if word == _UNLOCKED:
        return "UNLOCKED"
    if word == _CONFIRMED:
        return "CONFIRMED"
    return "ERRORED"


def confirm_unknown(word):
    """True for a confirmation word that is neither UNLOCKED, CONFIRMED nor erased."""
    return _confirm_state(word) == "ERRORED" and word != _ERASED


def _orig_copy(layout, block):
    """{"orig"/"copy": (UCB address, confirmation word address)} for the UCB
    whose ORIG is at `block`."""
    copy = block + layout.copy_off
    return {"orig": (block, block + layout.confirm_off),
            "copy": (copy, copy + layout.copy_confirm_off)}


def _source(states):
    """The confirmation in use: ORIG if UNLOCKED or CONFIRMED, else COPY if so,
    else None."""
    return next((which for which in ("orig", "copy")
                 if states[which].startswith(("UNLOCKED", "CONFIRMED"))), None)


def _mark_boot(bmhds, fallback):
    """Mark the first BMHD, in order 0..3, whose UCB and header are valid as
    "boot"; with none, the startup code does `fallback`, a problem on BMHD0."""
    boot = next((u for u in bmhds if u["bmhd"] is not None and u["bmhd_ok"]), None)
    if boot is not None:
        boot["boot"] = True
    else:
        bmhds[0]["problems"].append("no valid boot mode header in BMHD0..3: the startup "
                                    + fallback)


def _read_ucbs_tc4(dap, chip):
    """TC4xx: the four BMHD UCBs (UCB_RTC_BMHD0..3) as the startup firmware
    evaluates them. Each is a single UCB with an ORIG and a COPY confirmation
    code: ORIG decides if it is UNLOCKED or CONFIRMED, else COPY does, else the
    UCB is ERRORED and skipped. The first BMHD in order 0..3 whose state and
    header are valid is marked "boot"; with none, the firmware falls back
    instead of starting the user code. Entries carry "problems" and "warnings"
    like the TC3xx ones."""
    out = []
    for name, block, _ in bmhd_blocks(chip):
        pair = _orig_copy(LAYOUT_TC4XX, block)
        codes, words = {}, {}
        for which in ("orig", "copy"):
            words[which] = dap.read_word_retry(pair[which][1])
            codes[which] = ("unreadable" if words[which] is None
                            else _confirm_state(words[which]))
        source = _source(codes)
        ucb = codes[source] if source else "ERRORED"
        entry = {"name": name, "addr": block,
                 "state": "ORIG %s, COPY %s -> %s" % (codes["orig"], codes["copy"], ucb),
                 "orig": codes["orig"], "copy": codes["copy"], "orig_word": words["orig"],
                 "copy_word": words["copy"], "source": source,
                 "bmhd": None, "problems": [], "warnings": []}
        if source is None:
            entry["state"] += " (not evaluated)"
        else:
            if source == "copy":
                entry["warnings"].append("UCB_RTC_%s ORIG confirmation code is %s; the COPY "
                                         "code is in use, reprogram the UCB"
                                         % (name.upper(), codes["orig"]))
            header = _read_header(dap, pair[source][0], 16)
            entry["bmhd"] = parse_bmhd_tc4(header)
            entry["bmhd_ok"], entry["bmhd_problems"] = validate_bmhd_tc4(header, block, chip)
        out.append(entry)
    _mark_boot(out, "firmware falls back instead of starting the user code")
    return out


def read_bmhds_tc2(dap, chip):
    """The four TC2xx BMHDs in PFLASH, in the order the startup software checks
    them. -> [(name, addr, header bytes or None, valid, problems)]; None where
    a word does not answer (blank PFLASH fails the read ECC)."""
    out = []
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


# TC2xx UCBs the startup software evaluates: (name, UCB index, number of
# configuration sets of 0x80 bytes, offsets of the configuration words, FPRO
# bit of the confirmed state, FPRO bit of "protection disabled" or None). Each
# word has its copy 0x10 further on, the password PW0..PW7 at +0x20 its copy
# at +0x40. UCB_IFX (4) and UCB_HSMCFG (7) hold Infineon production data.
_TC2_UCBS = (("pflash", 0, 1, (0x00, 0x04), 0, 1),
             ("dflash", 1, 1, (0x00,), 2, 3),
             ("hsmcotp", 2, 2, (0x00,), 4, None),
             ("otp", 3, 8, (0x00, 0x04, 0x20, 0x24), 6, None),
             ("dbg", 5, 1, (0x00,), 8, 9),
             ("hsm", 6, 1, (0x00,), 10, None))
# The UCBs with a password PW0..PW7 at +0x20 (copy at +0x40).
_TC2_PW_NAMES = ("UCB_PFLASH", "UCB_DFLASH", "UCB_DBG")
_TC2_FPRO = 0xF800201C
# The FLASH0 register each configuration word is installed into at reset.
_TC2_LIVE = {("pflash", 0x00): 0xF8002020, ("pflash", 0x04): 0xF8002024,
             ("dflash", 0x00): 0xF8002030, ("hsmcotp", 0x00): 0xF8002034,
             ("otp", 0x00): 0xF8002038, ("otp", 0x04): 0xF800203C,
             ("otp", 0x20): 0xF8002048, ("otp", 0x24): 0xF800204C,
             ("dbg", 0x00): 0xF8002058, ("hsm", 0x00): 0xF800205C}
_TC2_LABEL = {("pflash", 0x00): "PROCONP0", ("pflash", 0x04): "PROCONP1",
              ("dflash", 0x00): "PROCOND", ("hsmcotp", 0x00): "PROCONHSMCOTP",
              ("otp", 0x00): "PROCONOTP0", ("otp", 0x04): "PROCONOTP1",
              ("otp", 0x20): "PROCONWOP0", ("otp", 0x24): "PROCONWOP1",
              ("dbg", 0x00): "PROCONDBG", ("hsm", 0x00): "PROCONHSM"}


def _tc2_reader(dap):
    """read(addr) -> word or None; after a failed read the link answers again
    only after the connect sequence."""
    def read(addr):
        word = dap.try_read_word(addr)
        if word is None:
            dap.connect()
        return word
    return read


def _tc2_set(read, name, addr, offsets, protected):
    """Judge one TC2xx UCB (or configuration set) at `addr`: the original of
    each word is used unless it fails the ECC, then its copy; a word failing in
    both, or a confirmation other than UNLOCKED or CONFIRMED, makes the UCB
    errored and the device does not boot. A read-protected UCB does not answer
    at all. -> entry dict; "values" holds the configuration words in use."""
    orig, copy = read(addr + 0x70), read(addr + 0x78)
    source = "orig" if orig is not None else "copy" if copy is not None else None
    problems, warnings, values = [], [], {}
    if source is None and protected:
        state = "CONFIRMED (read-protected)"
    elif source is None:
        state = "unreadable -> ERRORED"
        problems.append("%s confirmation and its copy do not answer: errored, the device "
                        "does not boot" % name)
    else:
        word = orig if source == "orig" else copy
        state = "ERASED (errored)" if word == _ERASED else (
            "0x%08X (errored)" % word if confirm_unknown(word) else _confirm_state(word))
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
        pw = [(0x20 + 4 * k, 0x40 + 4 * k) for k in range(8)] if name in _TC2_PW_NAMES else []
        for off, copy_off in [(off, off + 0x10) for off in offsets] + pw:
            first, second = read(addr + off), read(addr + copy_off)
            if first is None and second is None:
                problems.append("%s +0x%02X and its copy do not answer: errored, the device "
                                "does not boot" % (name, off))
            elif first is None:
                warnings.append("%s +0x%02X does not answer; its copy is in use" % (name, off))
            elif second is not None and first != second:
                warnings.append("%s +0x%02X 0x%08X and its copy 0x%08X differ; the original "
                                "is used" % (name, off, first, second))
            if off in offsets:
                values[off] = first if first is not None else second
    def word_state(word):
        if word is None:
            return "read-protected" if protected else "unreadable"
        return "ERASED" if word == _ERASED else _confirm_state(word)
    return {"addr": addr, "state": state, "orig": word_state(orig), "copy": word_state(copy),
            "orig_word": orig, "copy_word": copy, "source": source, "bmhd": None,
            "values": values,
            "problems": problems, "warnings": warnings}


def _read_ucbs_tc2(dap, chip):
    """TC2xx (AURIX 1G): BMHD0..3 from PFLASH (STADABM | BMI|BMHDID | range |
    CRC), the first valid one marked "boot", then every UCB (and configuration
    set) the startup software evaluates. A header location that does not read
    is blank or unreadable."""
    base = _ucb_base(chip)
    out = []
    for name, addr, header, ok, problems in read_bmhds_tc2(dap, chip):
        out.append({"name": name, "addr": addr,
                    "state": "in PFLASH" if header is not None
                    else "in PFLASH, blank or unreadable",
                    "orig": None, "copy": None, "orig_word": None, "copy_word": None,
                    "source": None, "bmhd": None if header is None else parse_bmhd_tc2(header),
                    "bmhd_ok": ok, "bmhd_problems": problems, "problems": []})
    _mark_boot(out, "software starts the Generic Bootstrap Loader if HSM boot and Boot "
                    "Mode Lock are off, else it waits in an endless loop")
    read = _tc2_reader(dap)
    return out + _tc2_ucb_entries(read, base, read(_TC2_FPRO))


def _tc2_ucb_entries(read, base, fpro):
    """Every TC2xx UCB and configuration set the startup software evaluates,
    judged from read(addr); `fpro` is the live FPRO (None if unknown)."""
    out = []
    for name, index, sets, offsets, proin, prodis in _TC2_UCBS:
        protected = (fpro is not None and prodis is not None
                     and fpro >> proin & 1 and not fpro >> prodis & 1)
        for n in range(sets):
            label = "UCB_%s" % name.upper() + (" set %d" % n if sets > 1 else "")
            entry = _tc2_set(read, label, base + index * LAYOUT_TC2XX.ucb_size + n * 0x80,
                             offsets, protected)
            entry.update({"name": name + ("%d" % n if sets > 1 else ""), "ucb": name,
                          "set": n, "confirmed_before": bool(fpro is not None
                                                             and fpro >> proin & 1)})
            out.append(entry)
    return out


# The TC2xx UCBs tcprog writes, by index. An errored UCB_OTP or UCB_HSMCOTP set
# turns on every protection bit it holds (OTP for good), so those are not written.
TC2_WRITABLE_UCBS = {0: "pflash", 1: "dflash", 5: "dbg"}


def check_ucb_image_tc2(dap, chip, image_word):
    """Judge the TC2xx UCBs as they will be after a write: image_word(addr) is
    the image's word at addr or None, the part answers for the rest. -> (problems,
    warnings) for the UCBs the image writes, plus the next boot validation of
    the result; a problem or a lockout refuses the write."""
    base = _ucb_base(chip)
    read = _tc2_reader(dap)

    def merged(addr):
        word = image_word(addr)
        return word if word is not None else read(addr)

    written = {name for index, name in TC2_WRITABLE_UCBS.items()
               if any(image_word(base + index * LAYOUT_TC2XX.ucb_size + off) is not None
                      for off in range(0, LAYOUT_TC2XX.ucb_size, 4))}
    entries = _tc2_ucb_entries(merged, base, read(_TC2_FPRO))
    problems, warnings = [], []
    for entry in entries:
        if entry["ucb"] not in written:
            continue
        problems += entry["problems"]
        warnings += entry["warnings"]
        if entry["state"] == "CONFIRMED":
            problems.append("the image confirms UCB_%s; tcprog writes TC2xx UCBs only "
                            "UNLOCKED" % entry["ucb"].upper())
    for level, message in _next_boot_tc2(dap, entries, written=False):
        if level == "lockout":
            problems.append(message)
        elif level == "warn":
            warnings.append(message)
    return problems, warnings


_TC2_HSMBOOTEN = 1 << 0
_TC2_DESTDBG = 3 << 11
# PROCONHSMCOTP S6ROM (bit 6), S16ROM and S17ROM (bits 16, 17).
_TC2_HSM_ROM = 1 << 6 | 3 << 16


def _tc2_next(ucbs):
    """{(ucb, offset): value} the next reset installs, from the sets read_ucbs
    judged: a single-set UCB if UNLOCKED or CONFIRMED; UCB_OTP and UCB_HSMCOTP
    from their first set if so, or-ed with every further CONFIRMED set. None
    where a UCB is errored or not readable."""
    out = {}
    for name, _index, sets, offsets, _proin, _prodis in _TC2_UCBS:
        entries = [u for u in ucbs if u.get("ucb") == name]
        for off in offsets:
            value = None
            first = entries[0]
            if first["state"] in ("UNLOCKED", "CONFIRMED") and all(
                    u["state"] in ("UNLOCKED", "CONFIRMED") for u in entries):
                value = first["values"].get(off)
                for later in entries[1:]:
                    if later["state"] == "CONFIRMED" and value is not None:
                        extra = later["values"].get(off)
                        value = None if extra is None else value | extra
            out[(name, off)] = value
    return out


# Protection words compared at the next reset, the same bits on TC2xx and
# TC3xx: RPRO (bit 31) of the PFLASH and DFLASH words, DBGIFLCK and OCDSDIS of
# the DBG word; DFLASH write protection (TC3xx PROCONDF bit 0).
_RPRO, _DF_L, _OCDSDIS, _DBGIFLCK = 1 << 31, 1 << 0, 1 << 0, 1 << 1
_FIELDS = (("pflash", _RPRO, "PFLASH read protection"),
           ("dflash", _RPRO, "DFLASH read protection"),
           ("dbg", _DBGIFLCK, "debug lock (DBGIFLCK)"),
           ("dbg", _OCDSDIS, "OCDS lock (OCDSDIS)"))
_UNDO = " Do not reset; undo the UCB change first."
# What read protection without a debug password means: (already in effect,
# after the next reset).
_TC3_NO_PASSWORD = ("after a reset only application software can open debug, not tcprog",
                    "only application software can open it again, not tcprog")
_TC2_NO_PASSWORD = ("whether the startup software accepts the UCB_DBG password after a "
                    "reset is not documented",
                    "whether the startup software still accepts the UCB_DBG password then "
                    "is not documented")


def _protection_report(nxt, live, fields, no_password, written):
    """The next boot validation both families share. nxt/live: {"pflash",
    "dflash", "dbg", ...: protection word or None} as the next reset installs
    it and as installed now. Lists every field of `fields` that changes, and
    judges flash read protection: with DBGIFLCK it opens only with the
    password; without it, a LOCKOUT (`no_password` says why; `written` False
    for an image not written yet). -> [(level, message)]"""
    out = []
    for key, mask, label in fields:
        if nxt.get(key) is None or live.get(key) is None:
            continue
        now, then = bool(live[key] & mask), bool(nxt[key] & mask)
        if now != then:
            out.append(("warn", "%s changes at the next reset: %s -> %s"
                        % (label, "on" if now else "off", "on" if then else "off")))

    def no_password_lock(state):
        """Read protection on and no debug password: debug stays locked."""
        return bool((state["pflash"] | state["dflash"]) & _RPRO
                    and not state["dbg"] & _DBGIFLCK)

    if None in (nxt["pflash"], nxt["dflash"], nxt["dbg"]):
        return out
    already = None not in (live["pflash"], live["dflash"], live["dbg"]) \
        and no_password_lock(live)
    if no_password_lock(nxt) and already:
        out.append(("warn", "flash read protection with no debug password is already in "
                    "effect: %s" % no_password[0]))
    elif no_password_lock(nxt):
        out.append(("lockout", "after the next reset flash read protection keeps debug "
                    "locked and no debug password is configured: %s.%s"
                    % (no_password[1], _UNDO if written else "")))
    elif (nxt["pflash"] | nxt["dflash"]) & _RPRO:
        out.append(("warn", "after the next reset debug opens only with the UCB_DBG "
                    "password (--debug-unlock-pw)"))
    return out


def _next_boot_tc2(dap, ucbs, written=True):
    """TC2xx: what the next reset installs compared with the live FLASH0
    registers. -> [(level, message)], level "ok" / "warn" / "lockout". With
    `written` False the UCBs are an image not written yet."""
    read = _tc2_reader(dap)
    nxt = _tc2_next(ucbs)
    live = {key: read(addr) for key, addr in _TC2_LIVE.items()}
    for key in nxt:
        # A read-protected (CONFIRMED) UCB cannot change without its password:
        # the next reset installs what the last one did.
        if nxt[key] is None and any(u.get("ucb") == key[0] and
                                    u["state"] == "CONFIRMED (read-protected)" for u in ucbs):
            nxt[key] = live[key]

    def common(state):
        return {"pflash": state[("pflash", 0x00)], "dflash": state[("dflash", 0x00)],
                "dbg": state[("dbg", 0x00)], "hsmcotp": state[("hsmcotp", 0x00)],
                "hsm": state[("hsm", 0x00)]}
    out = _protection_report(
        common(nxt), common(live),
        _FIELDS + (("hsmcotp", _TC2_HSMBOOTEN, "HSM boot (HSMBOOTEN)"),
                   ("hsm", _DBGIFLCK, "HSM debug lock (PROCONHSM.DBGIFLCK)")),
        _TC2_NO_PASSWORD, written)
    for key in (("pflash", 0x00), ("pflash", 0x04)):
        if None not in (nxt[key], live[key]) and (nxt[key] ^ live[key]) & ~_RPRO:
            out.append(("warn", "%s sector write locks change at the next reset: 0x%08X -> "
                        "0x%08X" % (_TC2_LABEL[key], live[key] & ~_RPRO, nxt[key] & ~_RPRO)))
    for key in (("otp", 0x00), ("otp", 0x04), ("otp", 0x20), ("otp", 0x24)):
        if None not in (nxt[key], live[key]) and nxt[key] & ~live[key]:
            out.append(("warn", "%s gains bits 0x%08X at the next reset: those sectors become "
                        "%s for good" % (_TC2_LABEL[key], nxt[key] & ~live[key],
                                         "read-only (OTP)" if key[1] < 0x20
                                         else "write-page-once")))
    hsmcotp, hsmcotp_live = nxt[("hsmcotp", 0x00)], live[("hsmcotp", 0x00)]
    if None not in (hsmcotp, hsmcotp_live):
        if hsmcotp & ~hsmcotp_live & _TC2_HSM_ROM:
            out.append(("warn", "PROCONHSMCOTP makes HSM code sectors read-only (OTP) for good "
                        "at the next reset"))
        if hsmcotp & _TC2_DESTDBG == _TC2_DESTDBG and hsmcotp_live & _TC2_DESTDBG != _TC2_DESTDBG:
            out.append(("warn", "destructive debug entry (DESTDBG) at the next reset: opening "
                        "debug with the password then disables CAN and FlexRay on this device "
                        "for good"))
        if hsmcotp & _TC2_HSMBOOTEN and not hsmcotp_live & _TC2_HSMBOOTEN:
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
    hsm = nxt[("hsm", 0x00)]
    if None not in (hsmcotp, hsm) and hsmcotp & _TC2_HSMBOOTEN and hsm & _DBGIFLCK:
        out.append(("lockout", "after the next reset the HSM keeps the debug interface "
                    "locked (PROCONHSM.DBGIFLCK with HSM boot on); no password opens it, "
                    "only HSM firmware." + (_UNDO if written else "")))
    return out or [("ok", "no protection change pending at the next reset")]


# TC3xx confirmation states installed at the last reset, 2-bit PROIN fields:
# HF_CONFIRM0 holds BMHDx ORIG at bit 2x and COPY at 16 + 2x; HF_CONFIRM1 holds
# PFLASH, DFLASH and DBG ORIG at bits 0/2/4 and COPY at 16/18/20.
HF_CONFIRM0, HF_CONFIRM1 = 0xF8040020, 0xF8040024
_PROIN = ("UNREAD", "UNLOCKED", "CONFIRMED", "ERRORED")
# Per pair: (confirm register, ORIG field bit). A CONFIRMED PFLASH/DFLASH/DBG
# UCB is read-protected; BMHD UCBs stay readable.
_TC3_PROIN = {"bmhd0": (HF_CONFIRM0, 0), "bmhd1": (HF_CONFIRM0, 2),
              "bmhd2": (HF_CONFIRM0, 4), "bmhd3": (HF_CONFIRM0, 6),
              "pflash": (HF_CONFIRM1, 0), "dflash": (HF_CONFIRM1, 2), "dbg": (HF_CONFIRM1, 4)}


def _try_read(dap, addr):
    """The word at addr, or None if it does not answer or the address is unknown."""
    return None if addr is None else dap.try_read_word(addr)


def _tc3_pair(dap, ucb_base, name, live):
    """Judge one ORIG/COPY UCB pair the way the DMU installs it at the next
    reset: ORIG if UNLOCKED or CONFIRMED, else COPY if so, else ERRORED.

    A confirmation word that does not answer is CONFIRMED (read-protected) when
    the live HF_CONFIRM field says so and protection is not disabled; otherwise
    it is unreadable, which the DMU treats like ERRORED (uncorrectable ECC).
    -> dict with orig/copy states, source ("orig", "copy", None) and its address."""
    reg, bit = _TC3_PROIN[name]
    prodis = LAYOUT_TC3XX.prodis.get(name)
    orig = ucb_base + LAYOUT_TC3XX.ucbs[name] * LAYOUT_TC3XX.ucb_size
    pair = _orig_copy(LAYOUT_TC3XX, orig)
    out = {"name": name, "addr": orig}

    def field(shift):
        """The live 2-bit PROIN state at `shift` of the confirm register, or None."""
        if live[reg] is None:
            return None
        return _PROIN[(live[reg] >> shift) & 3]

    # Protection covers ORIG and COPY together. While the ORIG is valid the
    # COPY is never evaluated and its field stays UNREAD, so the ORIG decides.
    protected = (prodis is not None and "CONFIRMED" in (field(bit), field(bit + 16))
                 and live["protect"] is not None and not live["protect"] & (1 << prodis))
    for which, shift in (("orig", bit), ("copy", bit + 16)):
        word = dap.try_read_word(pair[which][1])
        if word is not None:
            state = _confirm_state(word)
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
    out["source"] = _source(out)
    out["block"] = pair[out["source"]][0] if out["source"] else None
    return out


def _tc3_live(dap, chip):
    """The live HF_CONFIRM0/1 and the chip's hf_protect ("protect")."""
    return {HF_CONFIRM0: dap.try_read_word(HF_CONFIRM0),
            HF_CONFIRM1: dap.try_read_word(HF_CONFIRM1),
            "protect": _try_read(dap, chip.hf_protect)}


def _read_ucbs_tc3(dap, chip):
    """TC3xx: every ORIG/COPY pair the startup software evaluates (BMHD0..3,
    PFLASH, DFLASH, DBG), each with the BMHD header it would use. The first
    valid BMHD, in order 0..3, is marked "boot". Pairs carry "problems" (the
    part will not boot as configured) and "warnings"."""
    base = _ucb_base(chip)
    live = _tc3_live(dap, chip)
    out = []
    for name in LAYOUT_TC3XX.ucbs:
        entry = _tc3_pair(dap, base, name, live)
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
            header = _read_header(dap, entry["block"], 16)
            entry["bmhd"] = parse_bmhd_tc3(header)
            entry["bmhd_ok"], entry["bmhd_problems"] = validate_bmhd_tc3(header, chip)
        out.append(entry)
    _mark_boot([u for u in out if u["name"].startswith("bmhd")],
               "software does not start user code")
    return out


# TC3xx next-boot check: (name, offset of the config word in the UCB, the
# chip attribute holding the live register). The word is read from whichever
# of ORIG/COPY _tc3_pair selects.
_TC3_NEXT_BOOT = (("pflash", 0x0C0, "proconpf"),
                  ("dflash", 0x004, "procondf"),
                  ("dbg", 0x000, "procondbg"))


def next_boot_report(dap, chip, ucbs):
    """TC2xx/TC3xx: compare the protection the UCBs will install at the next
    reset with the live registers, using the UCBs read_ucbs judged. -> list of
    (level, message), level "ok" / "warn" / "lockout". Read-only. Empty for
    TC4xx."""
    if chip.family == "tc2xx":
        return _next_boot_tc2(dap, ucbs)
    if chip.family != "tc3xx":
        return []
    pairs = {u["name"]: u for u in ucbs}
    nxt, live, notes = {}, {}, []
    for name, off, reg in _TC3_NEXT_BOOT:
        live[name] = _try_read(dap, getattr(chip, reg))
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
    out = notes + _protection_report(nxt, live, _FIELDS + (("dflash", _DF_L,
                                                             "DFLASH write protection"),),
                                     _TC3_NO_PASSWORD, True)
    if nxt["dbg"] is not None and nxt["dbg"] & _OCDSDIS:
        out.append(("warn", "after the next reset OCDS is disabled (OCDSDIS): no breakpoints "
                    "or core halt without the UCB_DBG password, so TC3xx PFLASH write/erase "
                    "runs without halting CPU0"))
    return out or [("ok", "no protection change pending at the next reset")]


def read_ucbs(dap, chip):
    """Read and judge the UCBs the startup software evaluates. -> list of dicts
    with the same keys on every family: name, addr, state, orig, copy,
    orig_word, copy_word, source, bmhd, bmhd_ok, bmhd_problems, boot, and
    "problems" (`ucb verify` fails on them) and "warnings". On TC4xx only the
    BMHD blocks are read."""
    if chip.family == "tc4xx":
        entries = _read_ucbs_tc4(dap, chip)
    elif chip.family == "tc2xx":
        entries = _read_ucbs_tc2(dap, chip)
    else:
        entries = _read_ucbs_tc3(dap, chip)
    for entry in entries:
        for key, empty in (("bmhd_ok", None), ("bmhd_problems", []), ("boot", False),
                           ("problems", []), ("warnings", [])):
            entry.setdefault(key, empty)
    return entries
