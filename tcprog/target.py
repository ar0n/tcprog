# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The connection to the part: open the link, read its identity, unlock debug,
detect it, halt CPU0 for flash work, lift flash protection, reset afterwards.

The link is the DAP over the probe's FTDI chip. The flash drivers, flash reads
and UCB reads use only its memory calls (read_word, try_read_word,
read_word_retry, read_block, read_blocks, write_word, connect); opening the
link, debug unlock, halt-after-reset and the reset afterwards are the
transport-specific steps, and they all live here."""
import glob
import os

from . import preflight
from .chips import chip_by_identity, id_addrs, load_device_file, lookup_chip
from .dap import Dap, DapError, identity_locked, parse_password, parse_probe, unlock_failure_text
from .flash import family_layout, flash_driver, identity_kind, is_driven_family
from .util import Fail, log, warn


def resolve_chip(args):
    """The target from --device (a TOML/JSON file) or --chip (a built-in name), or
    None when neither is given or with `-c auto`, so the caller may still detect
    it from the identity register. Raises Fail on a bad file or name."""
    if getattr(args, "device", None):
        try:
            return load_device_file(args.device)
        except (OSError, ValueError, KeyError) as error:   # TOMLDecodeError is a ValueError
            raise Fail("cannot load device file %s: %s" % (args.device, error), os.EX_USAGE)
    if args.chip and args.chip.lower() != "auto":
        chip = lookup_chip(args.chip)
        if chip is None:
            raise Fail("unknown chip %r (see `tcprog list chips`)" % args.chip, os.EX_USAGE)
        return chip
    return None


# USB IDs of the probes tcprog drives: FTDI MPSSE chips and the Infineon DAS
# probes (miniWiggler, the lite kits' on-board debuggers).
PROBE_KINDS = {
    (0x0403, 0x6010): "Generic FT2232 (MPSSE)",
    (0x0403, 0x6011): "Generic FT4232 (MPSSE)",
    (0x0403, 0x6014): "Generic FT232H (MPSSE)",
    (0x058b, 0x0043): "Infineon DAS (miniWiggler / on-board)",
}


def find_probes():
    """The attached probes of PROBE_KINDS, from Linux sysfs (empty elsewhere).
    -> [{vid, pid, serial, product, kind, access}], access False when this user
    may not open the USB device (no udev rule)."""
    def attr(dev_dir, name):
        try:
            with open(dev_dir + name) as handle:
                return handle.read().strip()
        except OSError:
            return None

    probes = []
    for dev_dir in sorted(glob.glob("/sys/bus/usb/devices/*/")):
        vendor, product = attr(dev_dir, "idVendor"), attr(dev_dir, "idProduct")
        if not vendor or not product:
            continue
        vid, pid = int(vendor, 16), int(product, 16)
        if (vid, pid) not in PROBE_KINDS:
            continue
        bus, dev = attr(dev_dir, "busnum"), attr(dev_dir, "devnum")
        node = "/dev/bus/usb/%03d/%03d" % (int(bus), int(dev)) if bus and dev else None
        probes.append({"vid": vid, "pid": pid, "serial": attr(dev_dir, "serial"),
                       "product": attr(dev_dir, "product"), "kind": PROBE_KINDS[(vid, pid)],
                       "access": node is None or os.access(node, os.R_OK | os.W_OK)})
    return probes


def open_link(args):
    """Open the probe and bring the DAP link up. -> Dap (caller uses `with`).
    Without a serial, more than one matching probe is refused rather than
    opening whichever comes first. Raises Fail on any error, with the right
    exit code."""
    vid, pid, serial = parse_probe(args.probe)
    matching = [p for p in find_probes() if (p["vid"], p["pid"]) == (vid, pid)
                and (serial is None or p["serial"] == serial)]
    if serial is None and len(matching) > 1:
        raise Fail("%d probes match %04x:%04x (%s); pass -p %04x:%04x:SERIAL"
                   % (len(matching), vid, pid, ", ".join(p["serial"] or "?" for p in matching),
                      vid, pid), os.EX_USAGE)
    reset = args.connect_under_reset
    dap = _open_dap(matching, serial, vid, pid, args.speed, reset)
    if dap.connect():
        return dap
    dap.close()
    chip = resolve_chip(args)
    if not reset and chip is not None and chip.reset_if_no_answer:
        warn("target did not answer; resetting it and retrying")
        reset = True
        dap = _open_dap(matching, serial, vid, pid, args.speed, reset)
        if dap.connect():
            return dap
        dap.close()
    message = ("target did not answer; check the cable and power, and that the part "
               "is not strapped to BSL")
    if not reset:
        message += ", or retry with --connect-under-reset"
    raise Fail(message, os.EX_UNAVAILABLE)


def _open_dap(matching, serial, vid, pid, speed_khz, reset):
    """Open the probe; with reset, nSRST is held until the first transfer."""
    try:
        return Dap(serial, vid, pid, speed_khz * 1000, reset_on_open=reset)
    except DapError as error:
        if any(not p["access"] for p in matching):
            raise Fail("%s; no access to the probe's USB device, install the udev rule "
                       "udev/60-tcprog.rules" % error, os.EX_NOPERM)
        raise Fail(str(error), os.EX_UNAVAILABLE)
    except ImportError:
        raise Fail("the DAP needs the 'ftdi1' (libftdi1) Python binding", os.EX_UNAVAILABLE)


def read_identity(dap, chip=None):
    """Read the identity register: the known chip's first, then each other one in
    the DB (SCU_CHIPID on TC2xx/TC3xx, CBS_JTAGID on TC4xx), so a part of another
    family than -c names is still identified instead of looking debug-locked.
    -> (addr, value), value None if none answered (then addr is the first
    register tried)."""
    addrs = id_addrs()
    if chip is not None and chip.id_addr:
        addrs = [chip.id_addr] + [addr for addr in addrs if addr != chip.id_addr]
    for addr in addrs:
        value = dap.read_word_retry(addr)
        if not identity_locked(value):
            return addr, value
    return addrs[0], None


def prepare_target(dap, args, chip=None, halt=False, spans=None):
    """Read the identity register; if the part is debug-locked, unlock with
    --debug-unlock-pw; warn if the part is detected as another database entry
    than the named one; for a flash operation (`spans` given: the (lo, hi) it
    touches) refuse unless the silicon's family matches the chip and every span
    lies in the memory map of this exact variant; optionally halt CPU0 at reset
    (halt=True); then disable flash protection if asked. -> (id_addr,
    id_value). Raises Fail (locked=True when no password was given)."""
    identity = read_identity(dap, chip)
    addr, id_value = debug_unlock(dap, args, chip, identity)
    if chip is not None:
        warn_other_part(args, chip, addr, id_value)
    if spans is not None:
        preflight.refuse_other_family(chip, addr, id_value, named_part(args))
        preflight.refuse_outside_variant(chip.for_identity(addr, id_value), spans)
    if halt:
        halt_cpu(dap, args, chip, identity_locked(identity[1]))
    disable_flash_protection(dap, args, chip)
    return addr, id_value


def debug_unlock(dap, args, chip, identity):
    """Unlock the debug interface if the identity read (addr, value) shows it is
    locked. -> (id_addr, id_value) as read after the unlock."""
    addr, id_value = identity
    if not identity_locked(id_value):
        return addr, id_value
    if chip is not None and chip.family == "tc4xx":
        raise Fail("debug-locked; debug unlock is not supported on TC4xx", os.EX_NOPERM,
                   debug_locked=not args.debug_unlock_pw)
    if not args.debug_unlock_pw:
        raise Fail("debug-locked (DBGIFLCK); pass --debug-unlock-pw to unlock",
                   os.EX_NOPERM, debug_locked=True)
    try:
        words = parse_password(args.debug_unlock_pw)
    except ValueError as error:
        raise Fail(str(error), os.EX_USAGE)
    log("tcprog: debug-locked, trying debug unlock (up to %d attempts)" % dap.UNLOCK_TRIES,
        verbose=True)
    ok, identity, tries = dap.unlock(words, on_attempt=_log_unlock_attempt)
    if not ok:
        raise Fail(unlock_failure_text(dap, tries), os.EX_NOPERM)
    log("tcprog: unlocked after %d attempt%s" % (tries, "" if tries == 1 else "s"), verbose=True)
    return identity


def warn_other_part(args, chip, id_addr, id_value):
    """Warn when the connected part is detected as another database entry than
    the one -c or --device names; the named one is still used."""
    found = None if id_value is None else chip_by_identity(id_addr, id_value)
    if found is None or found.name == chip.name:
        return
    warn("%s but the connected part is detected as %s (%s 0x%08X)"
         % (named_part(args), found.name, identity_kind(id_addr).upper(), id_value))


def named_part(args):
    """The part as the user named it: "-c tc4d7" or "--device prod.toml"."""
    if getattr(args, "device", None):
        return "--device %s" % args.device
    return "-c %s" % args.chip


def _log_unlock_attempt(attempt, reached, error):
    """dap.unlock(on_attempt=...) callback: log each try under -v."""
    if error is not None:
        log("  attempt %d: error: %s" % (attempt, error), verbose=True)
    else:
        log("  attempt %d: %s" % (attempt, "reached dialogue" if reached else "missed window"),
            verbose=True)


def detected_chip(id_addr, id_value, verbose=True):
    """The database entry for the connected part, as its identity register
    describes it (reduced-flash variant included), logged. -> Chip or None."""
    chip = chip_by_identity(id_addr, id_value)
    if chip is not None:
        chip = chip.for_identity(id_addr, id_value)
        log("tcprog: detected %s (%s 0x%08X, PFLASH %d KiB)"
            % (chip.name, identity_kind(id_addr).upper(), id_value,
               sum(r.size for r in chip.noncached_ranges("pflash")) // 1024),
            verbose=verbose)
    return chip


def detect_chip(dap, args):
    """-c auto: identify the connected part (unlocking debug if needed). Raises
    Fail if the database does not recognise it."""
    id_addr, id_value = debug_unlock(dap, args, None, read_identity(dap))
    chip = detected_chip(id_addr, id_value, verbose=False)
    if chip is None:
        raise Fail("cannot detect the connected part (identity 0x%08X at 0x%08X); pass "
                   "-c/--chip" % (id_value, id_addr), os.EX_USAGE)
    return chip


def halt_cpu(dap, args, chip, was_locked, effect=None):
    """TC3xx: PFLASH program/erase can be refused (PROER) once the application
    has started, so reset with Halt-After-Reset and keep CPU0 at its first
    instruction during the flash operation. `effect` says what happens without
    the halt. A part unlocked before this run is locked again by that reset; then
    it is unlocked again (Fail without --debug-unlock-pw), without the halt.
    Where the application does not start after a debug unlock (TC2xx), a part
    that was locked, or whose reset would lock it, is left as it is.
    -> True if the application is stopped (CPU0 halted, or not started after
    the unlock)."""
    effect = effect or "PFLASH program/erase may be refused while the application runs"
    flash = flash_driver(dap, chip)
    if not flash.APP_RUNS_AFTER_DEBUG_UNLOCK and (was_locked or flash.reset_locks_debug()):
        log("tcprog: not halting CPU0; the application does not run after a debug unlock",
            verbose=True)
        return True
    if was_locked:
        warn("not halting CPU0: the part was debug-locked and a halt-after-reset would lock "
             "it again; %s" % effect)
        return False
    pc = dap.halt_after_reset(family_layout(chip.family).cpu0_pc_reg)
    if pc is None:
        warn("could not halt CPU0 at reset; %s" % effect)
        identity = read_identity(dap, chip)
        if identity_locked(identity[1]):
            debug_unlock(dap, args, chip, identity)
        return False
    log("tcprog: CPU0 halted at reset (PC 0x%08X)" % pc, verbose=True)
    return True


def apply_after_option(dap, args, restart_application):
    """--after, once the operation is done. `restart_application` is set when the
    operation stopped the application or rewrote the flash it runs from: write
    and erase set it whenever they asked for the halt (even if the halt failed,
    so new firmware still starts), read only when the application was stopped.
    Then reset (default) restarts it; no-reset / halt leave CPU0 as it is."""
    if restart_application and args.after == "reset":
        try:
            dap.pulse_reset()
        except DapError as error:
            warn("could not reset the target afterwards (%s); CPU0 may still be halted, reset "
                 "or power-cycle it" % error)
            return
        log("tcprog: reset, application restarted", verbose=True)


def disable_flash_protection(dap, args, chip):
    """--pflash-unlock-pw / --dflash-unlock-pw: Disable Protection with that
    flash's password (or the debug password when given without a value). On
    TC4xx one UCB_RTC_FLASH password covers both."""
    wanted = [(flash_kind, value) for flash_kind, value in (("pflash", args.pflash_unlock_pw),
                                                  ("dflash", args.dflash_unlock_pw))
              if value is not None]
    if not wanted:
        return
    if chip is None:
        raise Fail("flash unlock needs the target; pass -c/--chip", os.EX_USAGE)
    if not is_driven_family(chip.family):
        raise Fail("flash unlock is not supported on %s yet" % chip.family,
                   os.EX_UNAVAILABLE)
    flash = flash_driver(dap, chip)
    done = set()
    for flash_kind, value in wanted:
        text = value or args.debug_unlock_pw
        if not text:
            raise Fail("--%s-unlock-pw needs a value; there is no --debug-unlock-pw to reuse"
                       % flash_kind, os.EX_USAGE)
        try:
            words = parse_password(text)
        except ValueError as error:
            raise Fail(str(error), os.EX_USAGE)
        if flash_kind not in flash.profile.disable_protection_keys:
            raise Fail("flash unlock is not supported on %s yet" % chip.family,
                       os.EX_UNAVAILABLE)
        key = flash.profile.disable_protection_keys[flash_kind]
        if key in done:
            continue
        try:
            already = flash.disable_protection(flash_kind, words)
        except DapError as error:
            raise Fail(str(error), os.EX_NOPERM)
        done.add(key)
        if not already:
            log("tcprog: %s protection disabled" % flash_kind.upper(), verbose=True)
