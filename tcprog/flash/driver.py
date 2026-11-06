# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""DmuFlash: the flash command sequences over DAP, shared by every family;
the family modules give the register profile and how a command completes."""
import contextlib
import os
import time

from ..chips import noncached_alias
from ..dap import DapError
from ..util import Fail, log
from .base import (
    CMD_ERASE_LSR_C4,
    CMD_VERIFY_ERASED_LSR_C4,
    CMD_VERIFY_ERASED_PAGE_C4,
    CMD_VERIFY_ERASED_WL_C4,
    CMD_WRITE_BURST_C4,
    CMD_WRITE_PAGE_C4,
    DFLASH_PAGE,
    ERASE_MAX_DFLASH,
    ERASE_MAX_PFLASH,
    PFLASH_PAGE,
    ProtectionRefused,
    VerifyRejected,
    is_dflash,
    is_pflash,
    is_ucb,
)


class DmuFlash:
    """The flash command sequences of the TC3xx DMU and the TC4xx HCI over a Dap.
    Writes to flash; destructive. The family's layout gives the register
    profile (command base, status/error map, EVER/PVER bits, burst sizes); a
    subclass gives how a command starts and how its completion is awaited. The
    chip names the hf_protect register.

    Erase and Verify Erased are separate methods, each accepting only its own
    command byte, and every rejected command is followed by Reset to Read."""
    # The 4th-cycle bytes each sequence may send. Erase (0x50) is one nibble
    # from the Verify Erased bytes, so it is in neither list.
    WRITE_PAGE, WRITE_BURST = CMD_WRITE_PAGE_C4, CMD_WRITE_BURST_C4
    WRITE_CMDS: tuple[int, ...] = (WRITE_PAGE, WRITE_BURST)
    VERIFY_ERASED_CMDS: tuple[int, ...] = (CMD_VERIFY_ERASED_LSR_C4, CMD_VERIFY_ERASED_WL_C4,
                          CMD_VERIFY_ERASED_PAGE_C4)

    def __init__(self, dap, chip, layout):
        self.dap = dap
        self.chip = chip
        self.layout = layout
        self.profile = self.layout.profile
        # [(lo, hi)] this driver has erased and programmed so far, for the
        # report when an operation stops part way, and the logical sectors a
        # write left alone because they already held the image's data.
        self.erased, self.programmed, self.unchanged = [], [], []
        # The erase or program command being sent or waited for: (what, lo, hi).
        # The flash controller finishes a command it has started, so a stop in
        # that window can leave the range erased or programmed.
        self.in_flight = None

    # Whether the application starts again after a debug unlock; not known on
    # TC3xx and TC4xx, so a running application is assumed there.
    APP_RUNS_AFTER_DEBUG_UNLOCK = True

    def reset_locks_debug(self):
        """True if a reset leaves the debug interface locked; False where that
        cannot be told in advance."""
        return False

    @staticmethod
    def _record(spans, lo, hi):
        if spans and spans[-1][1] == lo:
            spans[-1] = (spans[-1][0], hi)
        else:
            spans.append((lo, hi))

    def done_so_far_text(self):
        """What was erased and programmed so far, for an error message."""
        parts = ["%s %s" % (what, ", ".join("0x%08X..0x%08X" % span for span in spans))
                 for what, spans in (("erased", self.erased), ("programmed", self.programmed))
                 if spans]
        if self.in_flight:
            what, lo, hi = self.in_flight
            parts.append("0x%08X..0x%08X may be %s too (its command had started)"
                         % (lo, hi, what))
        return "; ".join(parts) if parts else "nothing was erased or programmed"

    def stop_failure(self, error, command):
        """The Fail to raise when `what` ("write", "erase") stops part way on a
        flash or transport error, or on Ctrl-C (exit 130): Reset to Read if the
        link still answers, and say what was already done. On Ctrl-C nothing else
        runs, not even the --after reset."""
        with contextlib.suppress(DapError):
            self.reset_to_read()
        if isinstance(error, KeyboardInterrupt):
            return Fail("%s interrupted; %s" % (command, self.done_so_far_text()), 130)
        hint = ""
        if isinstance(error, ProtectionRefused) and error.flash_kind:
            hint = "; pass --%s-unlock-pw" % error.flash_kind
        return Fail("%s failed: %s; %s%s" % (command, error, self.done_so_far_text(), hint), os.EX_IOERR)

    def _cmd(self, offset, value):
        self.dap.write_word(self.profile.cmd_base | offset, value)

    def clear_status(self):
        self._cmd(0x5554, 0xFA)

    def reset_to_read(self):
        self._cmd(0x5554, 0xF0)

    def clear_errors(self):
        """Clear the DMU error latches so a following verify reads clean."""
        self.dap.write_word(self.profile.clr_err_reg, self.profile.clr_err_all)

    def _leave_error_mode(self):
        """A rejected command leaves the command interpreter in error mode until
        Reset to Read; without it every later sequence fails with SQER. Then
        clear the error latches."""
        self.reset_to_read()
        self.clear_errors()

    def _poll_status(self, done, waiting_for, timeout, on_tick=None):
        """Poll the status register until done(status) is true. on_tick(status)
        runs after each miss (it may raise). Raises DapError if the register
        stops answering or `timeout` seconds pass."""
        deadline = time.monotonic() + timeout
        while True:
            status = self.dap.try_read_word(self.profile.status_reg)
            if status is None:
                raise DapError("flash status register unreadable during flash op")
            if done(status):
                return
            if on_tick:
                on_tick(status)
            if time.monotonic() > deadline:
                raise DapError("%s past %.1fs (status=0x%08X)" % (waiting_for, timeout, status))

    # How a family starts a command and waits for it (subclasses).
    def _begin_cmd(self):
        pass

    def _wait_cmd_done(self, addr, timeout=5.0):
        raise NotImplementedError

    def _wait_page_mode(self, page_addr):
        pass

    def _wait_protection_done(self):
        pass

    def check_errors(self, operation, fail_mask=0, addr=None):
        """Raise if the last command was rejected (OPER/SQER/PROER) or failed one
        of fail_mask (PVER after a write, EVER after an erase). A rejected command
        leaves the interpreter in ERROR MODE, so Reset to Read before raising.
        SQER and PROER mean the command did not start, so nothing is in flight;
        PROER at `addr` raises ProtectionRefused."""
        err = self.dap.read_word(self.profile.err_reg)
        if not err & (self.profile.reject_mask | fail_mask):
            return
        self._leave_error_mode()
        if err & self.profile.refused_mask:
            self.in_flight = None
        if err & self.profile.proer:
            flash_kind = None
            if addr is not None and is_pflash(noncached_alias(addr)):
                flash_kind = "pflash"
            elif (addr is not None and is_dflash(noncached_alias(addr), self.layout)
                  and not is_ucb(noncached_alias(addr), self.layout)):
                flash_kind = "dflash"
            raise ProtectionRefused("%s refused, the range is protected (%s=0x%08X)"
                                    % (operation, self.profile.err_name, err), flash_kind)
        raise DapError("%s failed (%s=0x%08X)" % (operation, self.profile.err_name, err))

    def _enter_page_mode(self, page_addr):
        page_addr = noncached_alias(page_addr)
        if is_pflash(page_addr):
            self._cmd(0x5554, 0x50)                 # program flash
        elif is_dflash(page_addr, self.layout):
            self._cmd(0x5554, 0x5D)                 # data flash
        else:
            raise DapError("0x%08X is not a programmable flash page" % page_addr)

    def _program_group(self, addr, data, cycle4, group_kind):
        """Program one aligned page or burst with Write Page / Write Burst. The
        data must fill the group: with a short load TC3xx programs stale buffer
        data and TC4xx refuses the command."""
        if cycle4 not in self.WRITE_CMDS:
            raise ValueError("not a Write Page/Burst command: 0x%02X" % cycle4)
        self._begin_cmd()
        self._enter_page_mode(addr)
        self._wait_page_mode(addr)
        self._begin_cmd()
        for off in range(0, len(data), 8):
            chunk = data[off:off + 8].ljust(8, b"\xFF")
            self._cmd(self.profile.load_lo, int.from_bytes(chunk[0:4], "little"))
            self._cmd(self.profile.load_hi, int.from_bytes(chunk[4:8], "little"))
        self._begin_cmd()
        self._cmd(0xAA50, noncached_alias(addr))
        self._cmd(0xAA58, 0x00)
        self._cmd(0xAAA8, 0xA0)
        self._cmd(0xAAA8, cycle4)
        self._wait_cmd_done(addr)
        self.check_errors("program %s 0x%08X" % (group_kind, addr), self.profile.pver, addr)

    def program(self, addr, data, on_progress=None):
        """Program `data` at `addr`, padded with 0xFF to whole pages. A Write
        Burst only where the data covers the whole aligned burst, so no page
        outside the data is programmed; single pages elsewhere.
        on_progress(bytes_of_data_done) is called after each page or burst."""
        dflash = is_dflash(addr, self.layout)
        page = DFLASH_PAGE if dflash else PFLASH_PAGE
        burst = self.profile.dflash_burst if dflash else self.profile.pflash_burst
        base = addr & ~(page - 1)
        pad_front = addr - base
        buf = b"\xFF" * pad_front + data
        if len(buf) % page:
            buf += b"\xFF" * (page - len(buf) % page)
        off = 0
        while off < len(buf):
            start = off
            group = burst if not (base + off) % burst and off + burst <= len(buf) else page
            self.in_flight = ("programmed", base + off, base + off + group)
            if not (base + off) % burst and off + burst <= len(buf):
                self._program_group(base + off, buf[off:off + burst], self.WRITE_BURST,
                                    "burst")
                off += burst
            else:
                self._program_group(base + off, buf[off:off + page], self.WRITE_PAGE,
                                    "page")
                off += page
            self.in_flight = None
            self._record(self.programmed, base + start, base + off)
            if on_progress:
                on_progress(max(0, min(off - pad_front, len(data))))

    def _erase_sectors(self, sector_addr, count):
        self._cmd(0xAA50, noncached_alias(sector_addr))
        self._cmd(0xAA58, count)
        self._cmd(0xAAA8, 0x80)
        self._cmd(0xAAA8, CMD_ERASE_LSR_C4)

    def erase_sector_run(self, first, count, sector_size, timeout=10.0):
        """Erase `count` logical sectors of size `sector` from `first`, split
        into commands that stay within ERASE_MAX_* and one bank, each waited for
        and error-checked (EVER = erase verify error)."""
        if is_pflash(first):
            max_per_command = ERASE_MAX_PFLASH
        elif is_ucb(first, self.layout):
            max_per_command = self.layout.ucb_size           # one UCB per command
        else:
            max_per_command = ERASE_MAX_DFLASH
        addr, end = first, first + count * sector_size
        while addr < end:
            stop = min((addr // max_per_command + 1) * max_per_command, end)
            sectors_in_command = (stop - addr) // sector_size
            self.in_flight = ("erased", addr, stop)
            self._begin_cmd()
            self._erase_sectors(addr, sectors_in_command)
            self._wait_cmd_done(addr, timeout)
            self.check_errors("erase %d logical sector(s) at 0x%08X" % (sectors_in_command, addr), self.profile.ever,
                              addr)
            self.in_flight = None
            self._record(self.erased, addr, stop)
            addr = stop

    def erase_sector_runs(self, plan):
        """Erase every (first, count, logical sector size) range of an erase plan."""
        for first, count, sector in plan:
            log("tcprog: erasing %d logical sector(s) from 0x%08X" % (count, first), verbose=True)
            self.erase_sector_run(first, count, sector)

    def disable_protection(self, flash_kind, words):
        """Disable Protection for "pflash" or "dflash" with the 8-word password.
        -> True if it was already disabled, False if this call disabled it.
        Raises DapError if the password is refused; the DMU then refuses every
        further attempt until the next reset."""
        protect = self.chip.hf_protect
        if protect is None:
            raise DapError("%s has no hf_protect register in its device file; add "
                           "base = \"%s\" to it, or hf_protect" % (self.chip.name,
                                                                  self.chip.family))
        selector, bit = self.profile.disable_protection_keys[flash_kind]
        if self.dap.read_word(protect) & bit:
            return True
        # A previously rejected command may have left error mode behind; in it
        # the sequence below fails with SQER before the password is checked.
        self._leave_error_mode()
        self._begin_cmd()
        self._cmd(0x553C, selector)
        for word in words:
            self._cmd(0x553C, word & 0xFFFFFFFF)
        self._wait_protection_done()
        err = self.dap.read_word(self.profile.err_reg)
        status = self.dap.read_word(protect)
        if err & self.profile.reject_mask or not status & bit:
            self._leave_error_mode()
            raise DapError("%s protection: password refused (%s=0x%08X, protect=0x%08X); "
                           "a reset is needed before trying again"
                           % (flash_kind.upper(), self.profile.err_name, err, status))
        return False

    def verify_erased_sectors(self, sector_addr, count):
        """Blank-check [sector_addr, +count sectors) with the flash state machine
        instead of reading the array. Non-destructive: issues Verify Erased
        Logical Sector Range (0x80, 0x5F), NOT Erase. Returns True if the range
        is fully blank (the error register's EVER stayed clear), False if any
        cell is programmed. Raises DapError on a transport fault or a sequence/
        protection error (which is not a blank/not-blank answer)."""
        return self._verify_erased(sector_addr, count, CMD_VERIFY_ERASED_LSR_C4)

    def verify_erased_wordline(self, wordline_addr):
        """Blank-check one wordline (Verify Erased WL, 0x80, 0x58), like
        verify_erased_sectors."""
        return self._verify_erased(wordline_addr, 0, CMD_VERIFY_ERASED_WL_C4)

    def verify_erased_page(self, page_addr):
        """Blank-check one page (Verify Erased Page, 0x80, 0x56), like
        verify_erased_sectors. Erased PFLASH fails the read ECC and erased DFLASH
        reads as data, so this is how to tell an erased page from a programmed
        one without reading it."""
        return self._verify_erased(page_addr, 0, CMD_VERIFY_ERASED_PAGE_C4)

    def _verify_erased(self, addr, count, cycle4):
        # Accepts the Verify Erased commands only: the Erase byte differs from
        # them by one nibble, so any other value is refused before it is sent.
        if cycle4 not in self.VERIFY_ERASED_CMDS:
            raise ValueError("not a Verify Erased command: 0x%02X" % cycle4)
        p = self.profile
        addr = noncached_alias(addr)
        self._begin_cmd()
        self.clear_errors()
        self._cmd(0xAA50, addr)
        self._cmd(0xAA58, count)
        self._cmd(0xAAA8, 0x80)
        self._cmd(0xAAA8, cycle4)
        self._wait_cmd_done(addr)
        err = self.dap.read_word(p.err_reg)
        if err & p.reject_mask:              # OPER / SQER / PROER
            self._leave_error_mode()
            raise VerifyRejected("verify-erased rejected (%s=0x%08X)" % (p.err_name, err))
        blank = not (err & p.ever)
        self.clear_errors()
        return blank
