# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The connection to the part.

This module opens the link, reads the part's identity, unlocks the debug
interface, detects the part, halts CPU0 for flash work, lifts flash protection
and resets the part afterwards.

The link is the DAP over the probe's FTDI chip. The flash drivers, flash reads
and UCB reads use only its memory calls: read_word, try_read_word,
read_word_retry, read_block, read_blocks, write_word and connect. The steps that
depend on the transport are opening the link, the debug unlock,
halt-after-reset and the reset afterwards, and they all live here."""
import glob
import os

from . import preflight
from .chips import chip_by_identity, id_addrs, load_device_file, lookup_chip
from .dap import Dap, identity_locked, parse_password, parse_probe, unlock_failure_text
from .family import family_layout, identity_kind, is_supported_family
from .family.base import OSTATE_OEN, OSTATE_WDTSUS, WDT_SR_DS
from .flash import flash_driver
from .link import LinkError
from .util import Fail, log, warn


def resolve_chip(args):
    """Return the target named by --device or --chip.

    --device names a TOML file, --chip a built-in part. Returns None when
    neither is given or with `-c auto`, so that the caller can still detect the
    part from its identity register. Raises Fail on a bad file or name."""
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


# USB IDs of the probes tcprog drives. These are FTDI MPSSE chips and the
# Infineon DAS probes, which include the miniWiggler and the on-board debuggers
# of the lite kits.
PROBE_KINDS = {
    (0x0403, 0x6010): "Generic FT2232 (MPSSE)",
    (0x0403, 0x6011): "Generic FT4232 (MPSSE)",
    (0x0403, 0x6014): "Generic FT232H (MPSSE)",
    (0x058b, 0x0043): "Infineon DAS (miniWiggler / on-board)",
}


def find_probes():
    """List the attached probes of the kinds in PROBE_KINDS.

    The list comes from Linux sysfs and is empty on other systems. Returns one
    dict per probe with the keys vid, pid, serial, product, kind and access.
    access is False when this user may not open the USB device, which usually
    means the udev rule is missing."""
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
    """Open the probe and bring the DAP link up.

    Returns the Dap, which the caller uses in a `with` block. When no serial is
    given and more than one probe matches, the call is refused instead of
    opening whichever probe comes first. Raises Fail with the matching exit code
    on any error."""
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
    """Open the probe. With reset set, nSRST is held until the first transfer."""
    try:
        return Dap(serial, vid, pid, speed_khz * 1000, reset_on_open=reset)
    except LinkError as error:
        if any(not p["access"] for p in matching):
            raise Fail("%s; no access to the probe's USB device, install the udev rule "
                       "udev/60-tcprog.rules" % error, os.EX_NOPERM)
        raise Fail(str(error), os.EX_UNAVAILABLE)
    except ImportError:
        raise Fail("the DAP needs the 'ftdi1' (libftdi1) Python binding", os.EX_UNAVAILABLE)


def read_identity(dap, chip=None):
    """Read the part's identity register.

    The register of the known chip is tried first, then every other identity
    register in the device database. TC2xx and TC3xx use SCU_CHIPID, TC4xx uses
    CBS_JTAGID. Trying all of them means a part of another family than the one
    -c names is still identified, instead of looking debug-locked.

    Returns (addr, value). If no register answered, value is None and addr is
    the first register tried."""
    addrs = id_addrs()
    if chip is not None and chip.id_addr:
        addrs = [chip.id_addr] + [addr for addr in addrs if addr != chip.id_addr]
    for addr in addrs:
        value = dap.read_word_retry(addr)
        if not identity_locked(value):
            return addr, value
    return addrs[0], None


def prepare_target(dap, args, chip=None, halt=False, spans=None, was_locked=False):
    """Bring the connected part into the state an operation needs.

    The steps run in this order:
    1. Read the identity register.
    2. If the part is debug-locked, unlock it with --debug-unlock-pw.
    3. Warn if the part is detected as another database entry than the named one.
    4. For a flash operation, refuse unless the silicon's family matches the
       chip and every span lies in the memory map of this exact variant.
       `spans` holds the (lo, hi) address pairs the operation touches and is
       given only for flash operations.
    5. With halt=True, halt CPU0 at reset. was_locked is True when an earlier
       step of this run (detect_chip) already unlocked the part; the halt then
       treats it as locked.
    6. Disable flash protection if an unlock password was given.

    Returns (id_addr, id_value). Raises Fail, with debug_locked=True when the
    part is locked and no password was given."""
    identity = read_identity(dap, chip)
    addr, id_value = debug_unlock(dap, args, chip, identity)
    if chip is not None:
        warn_other_part(args, chip, addr, id_value)
    if spans is not None:
        preflight.refuse_other_family(chip, addr, id_value, named_part(args))
        preflight.refuse_outside_variant(chip.for_identity(addr, id_value), spans)
    if halt:
        halt_cpu(dap, args, chip, was_locked or identity_locked(identity[1]))
    disable_flash_protection(dap, args, chip)
    return addr, id_value


def debug_lock_name(chip):
    """Returns the name of the setting that locks the debug interface on the chip's
    family, DBGIFLCK when the family is not known."""
    if chip is not None and is_supported_family(chip.family):
        return family_layout(chip.family).debug_lock_name
    return "DBGIFLCK"


def debug_unlock(dap, args, chip, identity):
    """Unlock the debug interface if the identity read shows that it is locked.

    `identity` is the (addr, value) pair from read_identity. Returns the
    (id_addr, id_value) pair as read after the unlock."""
    addr, id_value = identity
    if not identity_locked(id_value):
        return addr, id_value
    if not args.debug_unlock_pw:
        raise Fail("debug-locked (%s); pass --debug-unlock-pw to unlock" % debug_lock_name(chip),
                   os.EX_NOPERM, debug_locked=True)
    try:
        words = parse_password(args.debug_unlock_pw)
    except ValueError as error:
        raise Fail(str(error), os.EX_USAGE)
    log("tcprog: debug-locked, trying debug unlock (up to %d attempts)" % dap.UNLOCK_TRIES,
        verbose=True)
    ok, identity, tries = dap.unlock(words, id_addr=addr, on_attempt=_log_unlock_attempt)
    if not ok:
        not_reached_text = None
        if chip is not None and is_supported_family(chip.family):
            not_reached_text = family_layout(chip.family).unlock_not_reached_text
        raise Fail(unlock_failure_text(dap, tries, not_reached_text), os.EX_NOPERM)
    log("tcprog: unlocked after %d attempt%s" % (tries, "" if tries == 1 else "s"), verbose=True)
    return identity


def warn_other_part(args, chip, id_addr, id_value):
    """Warn when the connected part is detected as another database entry than
    the one -c or --device names. The named entry is still used."""
    found = None if id_value is None else chip_by_identity(id_addr, id_value)
    if found is None or found.name == chip.name:
        return
    warn("%s but the connected part is detected as %s (%s 0x%08X)"
         % (named_part(args), found.name, (identity_kind(id_addr) or "identity").upper(), id_value))


def named_part(args):
    """Return the part as the user named it, such as "-c tc4d7" or "--device prod.toml"."""
    if getattr(args, "device", None):
        return "--device %s" % args.device
    return "-c %s" % args.chip


def _log_unlock_attempt(attempt, reached, error):
    """Log each unlock attempt under -v. This is the on_attempt callback of dap.unlock."""
    if error is not None:
        log("  attempt %d: error: %s" % (attempt, error), verbose=True)
    else:
        log("  attempt %d: %s" % (attempt, "reached dialogue" if reached else "missed window"),
            verbose=True)


def detected_chip(id_addr, id_value, verbose=True):
    """Look up and log the database entry for the connected part.

    The entry follows the identity register, so a variant with reduced flash
    gets its own memory map. Returns the Chip, or None if the database does not
    know the part."""
    chip = chip_by_identity(id_addr, id_value)
    if chip is not None:
        chip = chip.for_identity(id_addr, id_value)
        log("tcprog: detected %s (%s 0x%08X, PFLASH %d KiB)"
            % (chip.name, (identity_kind(id_addr) or "identity").upper(), id_value,
               sum(r.size for r in chip.noncached_ranges("pflash")) // 1024),
            verbose=verbose)
    return chip


def detect_chip(dap, args):
    """Identify the connected part for `-c auto`, unlocking debug if needed.

    Returns (chip, was_locked), where was_locked is True if the part was
    debug-locked before this call. Raises Fail if the database does not
    recognise the part."""
    identity = read_identity(dap)
    id_addr, id_value = debug_unlock(dap, args, None, identity)
    chip = detected_chip(id_addr, id_value, verbose=False)
    if chip is None:
        raise Fail("cannot detect the connected part (identity 0x%08X at 0x%08X); pass "
                   "-c/--chip" % (id_value, id_addr), os.EX_USAGE)
    return chip, identity_locked(identity[1])


def halt_cpu(dap, args, chip, was_locked, effect=None):
    """Stop the application before a flash operation.

    On TC3xx, PFLASH program and erase can be refused with PROER
    once the application has started. This function therefore resets the part
    with Halt-After-Reset, which keeps CPU0 at its first instruction for the
    whole flash operation. `effect` is the warning text that says what happens
    without the halt.

    That reset locks a part again that was unlocked before this run. The part is
    then unlocked once more, without the halt, and Fail is raised if no
    --debug-unlock-pw was given.

    On TC2xx the application does not start after a debug unlock. A part there
    that was locked, or whose reset would lock it, is left as it is.

    Returns True if the application is stopped, either because CPU0 is halted or
    because it never started after the unlock."""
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
    warn_running_watchdogs(dap, family_layout(chip.family))
    return True


def warn_running_watchdogs(dap, layout):
    """Warn when a watchdog keeps counting while CPU0 is halted.

    The watchdogs are enabled after a reset, and nothing services them while CPU0
    is halted. They stop only while OCDS is enabled and WDTSUS is clear, which is
    the state the halt-after-reset leaves. If a watchdog runs anyway, it resets the
    part when it expires, which can cut off the flash operation. The check only
    reads, and it is skipped when a register does not answer."""
    if layout.ocds_state_reg is None:
        return
    ostate = dap.try_read_word(layout.ocds_state_reg)
    if ostate is None or (ostate & OSTATE_OEN and not ostate & OSTATE_WDTSUS):
        return
    running = []
    for name, status_reg in layout.watchdog_status_regs.items():
        status = dap.try_read_word(status_reg)
        if status is not None and not status & WDT_SR_DS:
            running.append(name)
    if running:
        reason = "WDTSUS is set" if ostate & OSTATE_OEN else "OCDS is not enabled"
        warn("the %s watchdog%s %s not suspended while CPU0 is halted (%s, CBS_OSTATE "
             "0x%08X); a watchdog reset can cut off the flash operation"
             % (" and ".join(running), "s" if len(running) > 1 else "",
                "are" if len(running) > 1 else "is", reason, ostate))


def apply_after_option(dap, args, restart_application):
    """Carry out --after once the operation is done.

    `restart_application` is set when the operation stopped the application or
    rewrote the flash it runs from. Write and erase set it whenever they asked
    for the halt, even if the halt failed, so that new firmware still starts.
    Read sets it only when the application was stopped. With the default
    `--after reset` the part is reset and the application restarts. With
    no-reset or halt, CPU0 stays as it is."""
    if restart_application and args.after == "reset":
        try:
            dap.pulse_reset()
        except LinkError as error:
            warn("could not reset the target afterwards (%s); CPU0 may still be halted, reset "
                 "or power-cycle it" % error)
            return
        log("tcprog: reset, application restarted", verbose=True)


def disable_flash_protection(dap, args, chip):
    """Lift flash protection for --pflash-unlock-pw and --dflash-unlock-pw.

    Each option sends the Disable Protection command with that flash's
    password. An option given without a value reuses the debug password. On
    TC4xx a single UCB_RTC_FLASH password covers both PFLASH and DFLASH."""
    wanted = [(flash_kind, value) for flash_kind, value in (("pflash", args.pflash_unlock_pw),
                                                  ("dflash", args.dflash_unlock_pw))
              if value is not None]
    if not wanted:
        return
    if chip is None:
        raise Fail("flash unlock needs the target; pass -c/--chip", os.EX_USAGE)
    if not is_supported_family(chip.family):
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
        key = flash.profile.disable_protection_keys[flash_kind]
        if key in done:
            continue
        try:
            already = flash.disable_protection(flash_kind, words)
        except LinkError as error:
            raise Fail(str(error), os.EX_NOPERM)
        done.add(key)
        if not already:
            log("tcprog: %s protection disabled" % flash_kind.upper(), verbose=True)
