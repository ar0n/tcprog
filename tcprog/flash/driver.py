# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""DmuFlash sends the flash command sequences over DAP for every family.

The family modules supply the register profile and decide how to wait for a command
to complete."""
import contextlib
import os
import time
from collections.abc import Callable, Iterable, Sequence

from ..chips import Chip, noncached_alias
from ..family.base import (
    DFLASH_PAGE,
    PFLASH_PAGE,
    FamilyLayout,
    SectorRun,
    Span,
    is_dflash,
    is_pflash,
    is_ucb,
)
from ..link import Link, LinkError
from ..util import Fail, log
from .base import (
    CMD_ERASE_LSR_C4,
    CMD_VERIFY_ERASED_LSR_C4,
    CMD_VERIFY_ERASED_PAGE_C4,
    CMD_VERIFY_ERASED_WL_C4,
    CMD_WRITE_BURST_C4,
    CMD_WRITE_PAGE_C4,
    ERASE_MAX_DFLASH,
    ERASE_MAX_PFLASH,
    OnProgress,
    ProtectionRefused,
    VerifyRejected,
)


class DmuFlash:
    """Sends the flash command sequences over a link.

    On TC3xx the commands go to the DMU, and on TC4xx to its host command interface
    (HCI). This class writes to flash and can destroy data. The family's layout
    supplies the register profile: the command base, the status and error
    registers, the EVER and PVER bits and the burst sizes. A subclass decides how a
    command starts and how to wait for it to complete. The chip names the
    hf_protect register.

    Erase and Verify Erased are separate methods, and each accepts only its own
    command byte. Every rejected command is followed by Reset to Read."""
    # The fourth bytes that each kind of sequence may send. The Erase byte (0x50)
    # differs from the Verify Erased bytes by one nibble, so it is in neither list.
    WRITE_PAGE, WRITE_BURST = CMD_WRITE_PAGE_C4, CMD_WRITE_BURST_C4
    WRITE_CMDS: tuple[int, ...] = (WRITE_PAGE, WRITE_BURST)
    VERIFY_ERASED_CMDS: tuple[int, ...] = (CMD_VERIFY_ERASED_LSR_C4, CMD_VERIFY_ERASED_WL_C4,
                          CMD_VERIFY_ERASED_PAGE_C4)

    def __init__(self, dap: Link, chip: Chip, layout: FamilyLayout) -> None:
        self.dap = dap
        self.chip = chip
        self.layout = layout
        self.profile = self.layout.profile
        # The (lo, hi) spans this driver has erased and programmed so far. The
        # report uses them when an operation stops part way. `unchanged` holds the
        # logical sectors a write left alone because they already held the
        # image's data.
        self.erased: list[Span] = []
        self.programmed: list[Span] = []
        self.unchanged: list[Span] = []
        # The erase or program command that is being sent or waited for, as
        # (what, lo, hi). The flash controller finishes a command once it has
        # started, so a stop in that window can still leave the range erased or
        # programmed.
        self.in_flight: tuple[str, int, int] | None = None

    # Whether the application starts again after a debug unlock. This is not
    # known on TC3xx and TC4xx, so tcprog assumes a running application there.
    APP_RUNS_AFTER_DEBUG_UNLOCK = True

    def reset_locks_debug(self) -> bool:
        """Returns True if a reset leaves the debug interface locked.

        Returns False where that cannot be told in advance."""
        return False

    @staticmethod
    def _record(spans: list[Span], lo: int, hi: int) -> None:
        if spans and spans[-1][1] == lo:
            spans[-1] = (spans[-1][0], hi)
        else:
            spans.append((lo, hi))

    def done_so_far_text(self) -> str:
        """Returns what was erased and programmed so far, worded for an error
        message."""
        parts = ["%s %s" % (what, ", ".join("0x%08X..0x%08X" % span for span in spans))
                 for what, spans in (("erased", self.erased), ("programmed", self.programmed))
                 if spans]
        if self.in_flight:
            what, lo, hi = self.in_flight
            parts.append("0x%08X..0x%08X may be %s too (its command had started)"
                         % (lo, hi, what))
        return "; ".join(parts) if parts else "nothing was erased or programmed"

    def stop_failure(self, error: BaseException, command: str) -> Fail:
        """Returns the Fail to raise when a command stops part way.

        `command` is "write" or "erase". The stop comes from a flash or transport
        error, or from Ctrl-C, which exits with 130. If the link still answers,
        this sends Reset to Read first. The message says what was already done. On
        Ctrl-C nothing else runs afterwards, not even the --after reset."""
        with contextlib.suppress(LinkError):
            self.reset_to_read()
        if isinstance(error, KeyboardInterrupt):
            return Fail("%s interrupted; %s" % (command, self.done_so_far_text()), 130)
        hint = ""
        if isinstance(error, ProtectionRefused) and error.flash_kind:
            hint = "; pass --%s-unlock-pw" % error.flash_kind
        return Fail("%s failed: %s; %s%s" % (command, error, self.done_so_far_text(), hint), os.EX_IOERR)

    def _cmd(self, offset: int, value: int) -> None:
        self.dap.write_word(self.profile.cmd_base | offset, value)

    def clear_status(self) -> None:
        self._cmd(0x5554, 0xFA)

    def reset_to_read(self) -> None:
        self._cmd(0x5554, 0xF0)

    def clear_errors(self) -> None:
        """Clears the flash controller's error latches, so the next verify starts
        from a clean state. A family without an error-clear register overrides
        this."""
        if self.profile.clr_err_reg is None or self.profile.clr_err_all is None:
            raise LinkError("%s has no error-clear register" % self.layout.name)
        self.dap.write_word(self.profile.clr_err_reg, self.profile.clr_err_all)

    def _leave_error_mode(self) -> None:
        """Sends Reset to Read and then clears the error latches.

        A rejected command leaves the command interpreter in error mode until Reset
        to Read. Until then, every later sequence fails with SQER."""
        self.reset_to_read()
        self.clear_errors()

    def _poll_status(self, done: Callable[[int], object], waiting_for: str, timeout: float,
                     on_tick: Callable[[int], None] | None = None) -> None:
        """Polls the status register until done(status) is true.

        on_tick(status) runs after each poll that is not done yet, and it may
        raise. Raises LinkError if the register stops answering or `timeout`
        seconds pass."""
        deadline = time.monotonic() + timeout
        while True:
            status = self.dap.try_read_word(self.profile.status_reg)
            if status is None:
                raise LinkError("flash status register unreadable during flash op")
            if done(status):
                return
            if on_tick:
                on_tick(status)
            if time.monotonic() > deadline:
                raise LinkError("%s past %.1fs (status=0x%08X)" % (waiting_for, timeout, status))

    # Subclasses override these to start a command and wait for it the way their
    # family needs.
    def _begin_cmd(self) -> None:
        pass

    def _wait_cmd_done(self, addr: int, timeout: float = 5.0) -> None:
        raise NotImplementedError

    def _wait_page_mode(self, page_addr: int) -> None:
        """Waits for the page mode bit after Enter Page Mode, where the profile
        names one. A sequence or protection error ends the wait early."""
        if self.profile.page_mode_bits is None:
            return
        pflash_bit, dflash_bit = self.profile.page_mode_bits
        bit = pflash_bit if is_pflash(page_addr) else dflash_bit

        def fail_early(_status: int) -> None:
            self.check_errors("enter page mode at 0x%08X" % page_addr)
        self._poll_status(lambda status: status & bit, "page mode not entered", 1.0, fail_early)

    def _wait_protection_done(self) -> None:
        pass

    def check_errors(self, operation: str, fail_mask: int = 0, addr: int | None = None) -> None:
        """Raises if the last command was rejected or failed a check in fail_mask.

        A reject shows as OPER, SQER or PROER. fail_mask is PVER after a write and
        EVER after an erase. A rejected command leaves the interpreter in error
        mode, so this sends Reset to Read before it raises. SQER and PROER mean the
        command never started, so nothing is left in flight. PROER at `addr` raises
        ProtectionRefused."""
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
        raise LinkError("%s failed (%s=0x%08X)" % (operation, self.profile.err_name, err))

    def _enter_page_mode(self, page_addr: int) -> None:
        page_addr = noncached_alias(page_addr)
        if is_pflash(page_addr):
            self._cmd(0x5554, 0x50)                 # program flash
        elif is_dflash(page_addr, self.layout):
            self._cmd(0x5554, 0x5D)                 # data flash
        else:
            raise LinkError("0x%08X is not a programmable flash page" % page_addr)

    def _program_group(self, addr: int, data: bytes, cycle4: int, group_kind: str) -> None:
        """Programs one aligned page with Write Page, or one burst with Write Burst.

        The data must fill the whole group. After a short load, TC3xx programs
        stale data from the buffer and TC4xx refuses the command."""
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

    def program(self, addr: int, data: bytes, on_progress: OnProgress | None = None) -> None:
        """Programs `data` at `addr`, padded with 0xFF to whole pages.

        A Write Burst is used only where the data covers the whole aligned burst,
        so no page outside the data gets programmed. Everywhere else the pages are
        written one at a time. After each page or burst, on_progress receives the
        number of data bytes done."""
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
            is_burst = not (base + off) % burst and off + burst <= len(buf)
            group = burst if is_burst else page
            self.in_flight = ("programmed", base + off, base + off + group)
            if is_burst:
                self._program_group(base + off, buf[off:off + group], self.WRITE_BURST, "burst")
            else:
                self._program_group(base + off, buf[off:off + group], self.WRITE_PAGE, "page")
            self.in_flight = None
            self._record(self.programmed, base + off, base + off + group)
            off += group
            if on_progress:
                on_progress(max(0, min(off - pad_front, len(data))))

    def _erase_sectors(self, sector_addr: int, count: int) -> None:
        self._cmd(0xAA50, noncached_alias(sector_addr))
        self._cmd(0xAA58, count)
        self._cmd(0xAAA8, 0x80)
        self._cmd(0xAAA8, CMD_ERASE_LSR_C4)

    def erase_sector_run(self, first: int, count: int, sector_size: int) -> None:
        """Erases `count` logical sectors of `sector_size` bytes from `first`.

        The range is split into commands that each stay within ERASE_MAX_* and one
        bank. Each command is waited for and then checked for errors, including
        EVER, the erase verify error."""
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
            self._wait_cmd_done(addr, 10.0)
            self.check_errors("erase %d logical sector(s) at 0x%08X" % (sectors_in_command, addr), self.profile.ever,
                              addr)
            self.in_flight = None
            self._record(self.erased, addr, stop)
            addr = stop

    def erase_sector_runs(self, plan: Iterable[SectorRun]) -> None:
        """Erases every range of an erase plan. Each range is a (first, count,
        logical sector size) tuple.

        Clear Status and the error clear come first, so no flag left from an
        earlier command is read as a result of this erase."""
        self.clear_status()
        self.clear_errors()
        for first, count, sector in plan:
            log("tcprog: erasing %d logical sector(s) from 0x%08X" % (count, first), verbose=True)
            self.erase_sector_run(first, count, sector)

    def disable_protection(self, flash_kind: str, words: Sequence[int]) -> bool:
        """Sends Disable Protection for "pflash" or "dflash" with the 8-word
        password.

        Returns True if the protection was already disabled, and False if this call
        disabled it. Raises LinkError if the password is refused. After a refusal
        the flash controller refuses every further attempt until the next reset."""
        protect = self.chip.hf_protect
        if protect is None:
            raise LinkError("%s has no hf_protect register in its device file; add "
                           "base = \"%s\" to it, or hf_protect" % (self.chip.name,
                                                                  self.chip.family))
        selector, bit = self.profile.disable_protection_keys[flash_kind]
        if self.dap.read_word(protect) & bit:
            return True
        # An earlier rejected command may have left the interpreter in error mode.
        # In that mode the sequence below fails with SQER before the password is
        # even checked.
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
            raise LinkError("%s protection: password refused (%s=0x%08X, protect=0x%08X); "
                           "a reset is needed before trying again"
                           % (flash_kind.upper(), self.profile.err_name, err, status))
        return False

    def verify_erased_sectors(self, sector_addr: int, count: int) -> bool:
        """Blank-checks `count` logical sectors from sector_addr.

        The flash state machine does the check, so the array is not read. The
        command is Verify Erased Logical Sector Range (0x80, 0x5F), not Erase, so
        the data stays as it is. Returns True if the whole range is blank, which
        means EVER in the error register stayed clear, and False if any cell is
        programmed. Raises LinkError on a transport fault, and on a sequence or
        protection error, because those give no answer about the range."""
        return self._verify_erased(sector_addr, count, CMD_VERIFY_ERASED_LSR_C4)

    def verify_erased_wordline(self, wordline_addr: int) -> bool:
        """Blank-checks one wordline with Verify Erased WL (0x80, 0x58). It works
        like verify_erased_sectors."""
        return self._verify_erased(wordline_addr, 0, CMD_VERIFY_ERASED_WL_C4)

    def verify_erased_page(self, page_addr: int) -> bool:
        """Blank-checks one page with Verify Erased Page (0x80, 0x56). It works
        like verify_erased_sectors.

        Erased PFLASH fails the read ECC, and erased DFLASH reads as ordinary data.
        This check tells an erased page from a programmed one without reading
        it."""
        return self._verify_erased(page_addr, 0, CMD_VERIFY_ERASED_PAGE_C4)

    def _verify_erased(self, addr: int, count: int, cycle4: int) -> bool:
        # Only the Verify Erased bytes get through. The Erase byte differs from
        # them by one nibble, so any other value is refused before it is sent.
        if cycle4 not in self.VERIFY_ERASED_CMDS:
            raise ValueError("not a Verify Erased command: 0x%02X" % cycle4)
        profile = self.profile
        addr = noncached_alias(addr)
        self._begin_cmd()
        self.clear_errors()
        self._cmd(0xAA50, addr)
        self._cmd(0xAA58, count)
        self._cmd(0xAAA8, 0x80)
        self._cmd(0xAAA8, cycle4)
        self._wait_cmd_done(addr)
        err = self.dap.read_word(profile.err_reg)
        if err & profile.reject_mask:              # OPER, SQER or PROER
            self._leave_error_mode()
            raise VerifyRejected("verify-erased rejected (%s=0x%08X)" % (profile.err_name, err))
        blank = not (err & profile.ever)
        self.clear_errors()
        return blank
