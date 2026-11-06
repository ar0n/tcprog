# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Exit codes, logging, progress output and the Fail exception, shared across tcprog."""
import sys
import time
from typing import Self

# tcprog uses the standard sysexits.h exit codes through os.EX_*:
#   EX_OK          0   success
#   EX_USAGE       64  bad arguments
#   EX_DATAERR     65  bad image
#   EX_UNAVAILABLE 69  no probe, no target, or the Python binding is missing
#   EX_CANTCREAT   73  the output file cannot be written
#   EX_IOERR       74  a transfer failed
#   EX_NOPERM      77  debug-locked, or a password was refused
# The three codes below have no sysexits equivalent. They are fixed so that a
# hardware-in-the-loop pipeline can act on them.
EX_CHECK = 80    # ident --check: the detected part is not the expected one
EX_VERIFY = 81   # read-back verification mismatch
EX_REFUSED = 82  # a destructive operation refused for safety, such as a UCB write without its flag

# Verbose logging is either on or off. main sets it once from -v/--verbose.
_VERBOSE_MODE = 0


def set_verbose(level: int) -> None:
    global _VERBOSE_MODE
    _VERBOSE_MODE = level


def log(msg: str, verbose: bool = False) -> None:
    """Write a diagnostic to stderr. With verbose=True it prints only under -v."""
    if verbose and not _VERBOSE_MODE:
        return
    sys.stderr.write(msg + "\n")


def report_error(msg: object, code: int) -> int:
    """Print an error to stderr and return its exit code.

    The line reads `tcprog: error: <msg>`, or `tcprog: refused: <msg>` for a
    safety refusal (EX_REFUSED). Returning the code lets a command end with
    `return report_error(...)`. Messages start lowercase, have no trailing
    period, and put a reason or hint after "; "."""
    sys.stderr.write("tcprog: %s: %s\n" % ("refused" if code == EX_REFUSED else "error", msg))
    return code


def warn(msg: object) -> None:
    """Print `tcprog: warning: <msg>` to stderr. The operation goes on."""
    sys.stderr.write("tcprog: warning: %s\n" % msg)


class Fail(Exception):
    """A fatal condition that carries an exit code.

    `debug_locked` marks a part that is debug-locked when no password was
    given. ident uses it to print its own report instead of a bare error."""
    def __init__(self, msg: str, code: int, debug_locked: bool = False) -> None:
        super().__init__(msg)
        self.code = code
        self.debug_locked = debug_locked


class Progress:
    """Show the progress of a long operation on stderr.

    On a terminal the progress is one line that is updated in place. Elsewhere,
    such as in CI logs, pipes and files, a plain line is printed at most every
    10 %. The current state is also printed when a step takes longer than
    `interval` seconds, which defaults to HEARTBEAT and is set with
    --progress-interval. Logs stay short this way, and a slow step does not look
    hung.

    The progress is shown with --progress, and enabled=False turns it off
    completely. Used as a context manager, it finishes the line on every exit
    path."""

    HEARTBEAT = 30.0

    def __init__(self, label: str, total: int, unit: str = "", enabled: bool = True,
                 interval: float | None = None) -> None:
        self.label, self.total, self.unit = label, max(total, 1), unit
        self.enabled = enabled
        self.tty = enabled and sys.stderr.isatty()
        self.interval = interval or self.HEARTBEAT
        self._last_time = time.monotonic()
        self._last_step = -1
        self._shown = False

    def update(self, done: int) -> None:
        if not self.enabled:
            return
        pct = min(100, int(done * 100 / self.total))
        text = "tcprog: %s %d/%d%s (%d%%)" % (self.label, done, self.total, self.unit, pct)
        if self.tty:
            sys.stderr.write("\r" + text)
            sys.stderr.flush()
            self._shown = True
            return
        now = time.monotonic()
        if pct // 10 > self._last_step or now - self._last_time >= self.interval:
            sys.stderr.write(text + "\n")
            sys.stderr.flush()
            self._last_step, self._last_time = pct // 10, now

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.finish()

    def finish(self) -> None:
        """End the line that is updated in place on a terminal. Plain lines need nothing."""
        if self.tty and self._shown:
            sys.stderr.write("\n")
            self._shown = False


def format_size(n: int) -> str:
    """Format a byte count for reports, such as 256 B, 27 KiB or 1.5 KiB."""
    if n < 1024:
        return "%d B" % n
    return ("%d KiB" % (n // 1024)) if not n % 1024 else ("%.1f KiB" % (n / 1024.0))
