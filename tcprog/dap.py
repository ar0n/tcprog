# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""DAP transport over an FTDI chip in MPSSE mode.

The ftdi1 module (libftdi1) is imported only when a probe is opened. That way
`list chips` and `write --dry-run` work without USB support installed.
"""
import time
from collections.abc import Sequence

from .link import BLOCK_SIZE, LinkError

DEFAULT_VID, DEFAULT_PID = 0x058B, 0x0043
_CMD_W, _CMD_R, _CMD_FLUSH = 0x19, 0x28, 0x87
_ADBUS_VAL, _ADBUS_DIR, _ACBUS_DIR = 0x80, 0xDB, 0xF7
# ACBUS1 drives nSRST, which is active low. IDLE keeps it released and IDLE_RESET
# asserts it.
_ACBUS_IDLE, _ACBUS_IDLE_RESET, _ACBUS_TX, _ACBUS_RX = 0x57, 0x55, 0x67, 0x57
CMD_WRITEREG, CMD_WRITEMEM, CMD_READMEM, CMD_DAPISC, CMD_READREG, CMD_SET_IO_CLIENT = 8, 9, 10, 17, 26, 28
REG_READ32 = 0x5
# SCU_CHIPID is read in the connect sequence. It is also read after a debug unlock
# to prove that the debug interface is open.
SCU_CHIPID = 0xF0036140
# Block reads. The low byte of a READMEM argument is (size & 0x3FC) | 1. For a
# 1024-byte read that is 0x400 & 0x3FC = 0, then | 1 = 1, the "IOADDR" selector.
# The reply to a block read is 1228 bytes long.
_REG_BLOCK, _RESP_BLOCK = 0x1, 1228


class DapError(LinkError):
    pass


def identity_locked(chipid):
    """Returns True if the identity register could not be read, which means the debug interface is closed."""
    return chipid is None or chipid in (0, 0xFFFFFFFF)


# Each telegram ends in a CRC-6 with the polynomial x^6 + x + 1. The register
# starts at 1 and takes the telegram bits in transmission order. The result is
# bit-reversed, and there is no final XOR.
_CRC6_POLY, _CRC6_INIT = 0x03, 0x01


def _crc6(bits):
    """Returns the 6-bit CRC of a bit sequence given in transmission order."""
    reg = _CRC6_INIT
    for bit in bits:
        feedback = ((reg >> 5) & 1) ^ bit
        reg = (reg << 1) & 0x3F
        if feedback:
            reg ^= _CRC6_POLY
    return int("{:06b}".format(reg)[::-1], 2)


def _telegram(cmd, arg, arglen):
    """Encode one DAP telegram.

    The fields go out LSB first in this order: a start bit of 1, cmd in 5 bits,
    arglen in 6 bits, arg in arglen bits and the CRC-6 in 6 bits. A telegram must
    not end on a 1, so a 0 is appended after a final 1. Zero bits are put in
    front to fill whole bytes.

    The stream is built as an integer whose bit i is the i-th bit on the wire,
    and it is sent as little-endian bytes."""
    stream, length = 0, 0
    for value, width in ((1, 1), (cmd, 5), (arglen, 6), (arg, arglen)):
        stream |= (value & ((1 << width) - 1)) << length
        length += width
    stream |= _crc6((stream >> i) & 1 for i in range(length)) << length
    length += 6
    if (stream >> (length - 1)) & 1:
        length += 1
    pad = -length % 8
    return (stream << pad).to_bytes((length + pad) // 8, "little")


def _readmem(addr, size_or_reg):
    return _telegram(CMD_READMEM, ((addr & 0xFFFFFFFF) << 8) | (size_or_reg & 0xFF), 40)


def _writemem_word(addr, value):
    """Encode a 4-byte write as a WRITEMEM header telegram and a 40-bit payload telegram.

    Bit 0 of the header's low byte is clear, which is what makes it a write. The
    payload is the bits `01`, then the 32 data bits LSB first, then six zero bits.
    """
    head = _telegram(CMD_WRITEMEM, ((addr & 0xFFFFFFFC) << 8) | 0x04, 40)
    payload = (0b10 | ((value & 0xFFFFFFFF) << 2)).to_bytes(5, "little")
    return head, payload


def _decode_words(reply: bytes, count: int) -> bytes | None:
    bits = [(b >> k) & 1 for b in reply for k in range(8)]
    off, out = 0, bytearray()
    for _ in range(count):
        while off < len(bits) and not bits[off]:
            off += 1
        if off >= len(bits):
            return None
        off += 1
        if off + 32 > len(bits):
            return None
        out += sum(bits[off + k] << k for k in range(32)).to_bytes(4, "little")
        off += 32
    return bytes(out)


_DAPISC16 = _telegram(CMD_DAPISC, 0x0F00, 16)
_DAPISC48 = _telegram(CMD_DAPISC, 0x4ABBAF530400, 48)
_SET_IO_CLIENT = _telegram(CMD_SET_IO_CLIENT, 1, 3)
_SEL_CONF = _telegram(CMD_WRITEREG, 0xC10, 16)
_READ_IOINFO = _telegram(CMD_READREG, 0x4B, 7)   # IOINFO
_IO_SELECT = ((_SET_IO_CLIENT, 3), (_SEL_CONF, 7))
_CONNECT = (
    *_IO_SELECT,
    (_readmem(SCU_CHIPID, REG_READ32), 16),
    *_IO_SELECT,
    (_readmem(0xAF400A00, 0x0D) + bytes(23), 26),
    (_DAPISC16, 5),
    (_DAPISC48, 5),
    (_SET_IO_CLIENT, 3),
    (_READ_IOINFO, 9),
)


# --- debug unlock (Cerberus key exchange) --------------------------------
# The startup software offers a debug password exchange at every reset. Writing
# CMD_KEY_EXCHANGE into the COMDATA mailbox opens it, and the next eight words
# are the 256-bit password. No status word reports whether the password was
# accepted, because a wrong password also has all eight words taken. Only a
# memory read that succeeds afterwards proves it. The window is short, so callers
# allow a retry, although the first attempt usually succeeds.
CMD_KEY_EXCHANGE = 0x76D6E24A
REG_COMDATA = 0x4
IOINFO_DIALOGUE = 0x00380080          # the startup software is waiting for the key
_OJCONF_503 = _telegram(CMD_WRITEREG, 0x503E, 20)
_OJCONF_HARR = _telegram(CMD_WRITEREG, 0x1303E, 20)   # requests a halt after reset


def _comdata_write(value):
    """Encode a WRITEREG telegram to COMDATA. Its argument is (value << 4) | register."""
    return _telegram(CMD_WRITEREG, ((value & 0xFFFFFFFF) << 4) | REG_COMDATA, 36)


def parse_password(text):
    """Parse 8 comma-separated values, decimal or 0x hex, into a list of 8 ints."""
    parts = [part.strip() for part in str(text).split(",") if part.strip()]
    if len(parts) != 8:
        raise ValueError("password: give exactly 8 comma-separated words, got %d"
                         % len(parts))
    return [int(part, 0) for part in parts]


def unlock_failure_text(dap, tries, not_reached_text=None):
    """Returns a diagnostic, without the `tcprog:` prefix, for a failed unlock.

    The text tells a refused password apart from a wrong boot mode or missed
    timing. `not_reached_text` is the family's reason when the dialogue never
    came up, used instead of the BSL hint."""
    reached = dap.reached_count
    if reached:
        return ("debug unlock failed after %d attempts; the startup dialogue was reached "
                "%d time(s) but the password was refused" % (tries, reached))
    if not_reached_text is not None:
        return ("debug unlock failed after %d attempts; the startup dialogue was never "
                "reached: %s" % (tries, not_reached_text))
    return ("debug unlock failed after %d attempts; the startup dialogue was never "
            "reached, so the part is likely strapped to BSL (DAP unlock needs flash boot)"
            % tries)


def parse_probe(text):
    """Parse 'VID:PID', 'VID:PID:SERIAL' or 'SERIAL' into a (vid, pid, serial) tuple."""
    if not text:
        return DEFAULT_VID, DEFAULT_PID, None
    parts = text.split(":")
    if len(parts) == 1:
        return DEFAULT_VID, DEFAULT_PID, parts[0] or None
    vid = int(parts[0], 16)
    pid = int(parts[1], 16)
    serial = parts[2] if len(parts) > 2 and parts[2] else None
    return vid, pid, serial


class Dap:
    def __init__(self, serial=None, vid=DEFAULT_VID, pid=DEFAULT_PID, hz=1_000_000,
                 reset_on_open=False):
        """Open the probe.

        The target keeps running unless reset_on_open is set. Then nSRST is held
        while the link is set up, and the first transfer releases it."""
        import ftdi1 as ftdi
        self._ftdi = ftdi
        self.reached_dialogue, self.reached_count = False, 0
        self.debug_unlocked = False               # set once a debug unlock succeeds on this link
        self.ctx = ftdi.new()
        if self.ctx is None:
            raise DapError("ftdi_new failed")
        if ftdi.set_interface(self.ctx, ftdi.INTERFACE_A) < 0:
            raise DapError("set_interface failed")
        status = ftdi.usb_open_desc(self.ctx, vid, pid, None, serial)
        if status < 0:
            raise DapError("cannot open %04x:%04x serial=%r: rc %d (%s)"
                           % (vid, pid, serial, status, ftdi.get_error_string(self.ctx)))
        for setup_call, call_args in ((ftdi.usb_reset, ()), (ftdi.set_latency_timer, (1,)),
                      (ftdi.set_bitmode, (0, ftdi.BITMODE_RESET)),
                      (ftdi.set_bitmode, (0, ftdi.BITMODE_MPSSE))):
            if setup_call(self.ctx, *call_args) < 0:
                raise DapError("ftdi setup failed")
        self._flush()
        div = max(0, round(60e6 / (2 * hz)) - 1)
        self._write_bytes(bytes((0x8A, 0x97, 0x8D)) + bytes((0x86, div & 0xFF, (div >> 8) & 0xFF))
                + bytes((0x80, _ADBUS_VAL, _ADBUS_DIR))
                + bytes((0x82, _ACBUS_IDLE_RESET if reset_on_open else _ACBUS_IDLE,
                         _ACBUS_DIR)))

    def _flush(self):
        ftdi = self._ftdi
        (ftdi.tcioflush if hasattr(ftdi, "tcioflush") else ftdi.usb_purge_buffers)(self.ctx)

    def _write_bytes(self, data):
        if self._ftdi.write_data(self.ctx, bytes(data)) != len(data):
            raise DapError("short write")

    def _read_bytes(self, n, timeout=2.0):
        out, deadline = bytearray(), time.time() + timeout
        while len(out) < n:
            count, buf = self._ftdi.read_data(self.ctx, n - len(out))
            if count < 0:
                raise DapError("read_data rc %d" % count)
            out += bytes(buf[:count])
            if count == 0 and time.time() > deadline:
                raise DapError("timeout: %d/%d bytes" % (len(out), n))
        return bytes(out)

    @staticmethod
    def _frame(tx, nrx):
        cmd = bytearray((0x82, _ACBUS_TX, _ACBUS_DIR))
        if tx:
            cmd += bytes((_CMD_W, (len(tx) - 1) & 0xFF, ((len(tx) - 1) >> 8) & 0xFF)) + tx
        cmd += bytes((0x82, _ACBUS_RX, _ACBUS_DIR))
        if nrx:
            cmd += bytes((_CMD_R, (nrx - 1) & 0xFF, ((nrx - 1) >> 8) & 0xFF))
        return cmd

    def exchange(self, tx, nrx):
        self._write_bytes(self._frame(tx, nrx) + bytes((_CMD_FLUSH,)))
        return self._read_bytes(nrx) if nrx else b""

    def connect(self) -> bool:
        """Run the connect sequence. Returns True if the link is up.

        The exchanges before the DAPISC pair answer with zeros, so the reply to
        the second DAPISC is the one that tells. A live link answers 0420180000
        (TC275, TC375). A loaded DAP line answers 052018fcff, which happens for
        example with an unpowered probe on the same header. The reply must
        therefore be non-zero and end in two zero bytes."""
        seen = [self.exchange(tx, nrx) for tx, nrx in _CONNECT]
        reply = seen[7]
        return any(reply) and not any(reply[-2:])

    def read_word(self, addr: int) -> int:
        for tx, nrx in _IO_SELECT:
            self.exchange(tx, nrx)
        resp = self.exchange(_readmem(addr, REG_READ32), 16)
        data = _decode_words(resp, 1)
        if data is None:
            raise DapError("no response for 0x%08X" % addr)
        return int.from_bytes(data, "little")

    def try_read_word(self, addr: int) -> int | None:
        try:
            return self.read_word(addr)
        except DapError:
            return None

    def read_word_retry(self, addr: int, tries: int = 2) -> int | None:
        """Like try_read_word, but re-sends the connect handshake before each retry.

        On TC4D7 a failed read leaves every later read unanswered until the
        handshake is sent again."""
        for attempt in range(tries):
            if attempt:
                self.connect()
            value = self.try_read_word(addr)
            if value is not None:
                return value
        return None

    def write_word(self, addr: int, value: int) -> None:
        """Write one 32-bit word (WRITEMEM)."""
        for tx, nrx in _IO_SELECT:
            self.exchange(tx, nrx)
        head, payload = _writemem_word(addr, value)
        self.exchange(head, 7)
        self.exchange(payload, 2)

    def pulse_reset(self):
        """Assert the target reset (nSRST) for 10 ms, then release it.

        On the miniWiggler V3, nSRST is ACBUS1 and active low. Writing 0x55
        asserts it and 0x57 releases it. The startup dialogue has to be entered
        within a couple of ms of the release, so a caller that needs the dialogue
        sends its batched telegrams right after this.
        """
        self._write_bytes(bytes((0x82, _ACBUS_IDLE_RESET, _ACBUS_DIR)))
        time.sleep(0.010)
        self._write_bytes(bytes((0x82, _ACBUS_IDLE, _ACBUS_DIR)))

    def _batched(self, steps):
        """Send all (telegram, nrx) steps in one USB transfer and split the replies.

        The key exchange has to go in the same transfer as the OJCONF write, with
        no poll between them. Otherwise the startup software finishes its COMDATA
        check and moves on before the words arrive.
        """
        transfer = bytearray()
        for tx, n in steps:
            transfer += self._frame(tx, n)
        transfer += bytes((_CMD_FLUSH,))
        self._write_bytes(transfer)
        raw = self._read_bytes(sum(n for _, n in steps))
        out, off = [], 0
        for _, n in steps:
            out.append(raw[off:off + n])
            off += n
        return out

    def _unlock_attempt(self, words, id_addr):
        """Make one unlock attempt. Returns (unlocked, identity) and sets self.reached_dialogue.

        The identity is read back from `id_addr`, the family's identity register.

        The startup software's COMDATA dialogue has to be entered within a couple
        of ms of the reset release. The reset therefore uses a short settle time,
        and the whole key exchange goes in one USB transfer, so there is no round
        trip between the OJCONF write and the key word.
        """
        self.pulse_reset()
        steps = [(_DAPISC16, 5), (_DAPISC48, 5), (_SET_IO_CLIENT, 3), (_READ_IOINFO, 9),
                 (_OJCONF_503, 7), (_comdata_write(CMD_KEY_EXCHANGE), 7)]
        steps += [(_READ_IOINFO, 9)] * 10
        out = self._batched(steps)

        def ioinfo_value(reply):
            words_read = _decode_words(reply, 1)
            return int.from_bytes(words_read, "little") if words_read else None

        self.reached_dialogue = any(ioinfo_value(reply) == IOINFO_DIALOGUE for reply in out[6:])
        if not self.reached_dialogue:
            return False, None                      # the dialogue window was never reached
        for word in words:
            self._batched([(_READ_IOINFO, 9), (_comdata_write(word), 7)])
        self._batched([(_SET_IO_CLIENT, 3), (_READ_IOINFO, 9)])
        identity = self.try_read_word(id_addr)
        return not identity_locked(identity), identity

    def halt_after_reset(self, pc_reg, tries=3):
        """Reset with a Halt-After-Reset request.

        The startup software then stops CPU0 at the first instruction of the user
        code, before the application runs. This needs a debug interface that is
        open after the reset. Returns the halted PC, which is read twice from
        `pc_reg` and must match, or None if CPU0 did not stay halted."""
        for _ in range(tries):
            self.pulse_reset()
            self._batched([(_DAPISC16, 5), (_DAPISC48, 5), (_SET_IO_CLIENT, 3), (_READ_IOINFO, 9),
                           (_OJCONF_HARR, 7), (_READ_IOINFO, 9)])
            time.sleep(0.2)
            self.connect()
            first = self.read_word_retry(pc_reg)
            if first is not None and first == self.read_word_retry(pc_reg):
                return first
        return None

    # Each unlock attempt has to catch a short window after the reset, and an attempt
    # can miss it even with the right password. On TC3xx more than half of the
    # attempts can miss, so the same number of attempts applies to every family and
    # leaves room for that.
    UNLOCK_TRIES = 32

    def unlock(self, words, id_addr=SCU_CHIPID, tries=UNLOCK_TRIES, on_attempt=None):
        """Retry the key exchange until it unlocks.

        Returns (unlocked, (id_addr, value), tries), where (id_addr, value) is
        the identity as read back from `id_addr` after the exchange. `id_addr`
        is the family's identity register: SCU_CHIPID on TC2xx and TC3xx,
        CBS_JTAGID on TC4xx. A correct password usually
        unlocks on the first attempt. Now and then the startup window is missed
        and a second attempt is needed.

        `on_attempt(k, reached, error)` is called once per attempt. error is a
        string when the transport failed, and None otherwise.
        """
        self.reached_count = 0
        for k in range(1, tries + 1):
            try:
                ok, identity = self._unlock_attempt(words, id_addr)
            except DapError as error:
                if on_attempt:
                    on_attempt(k, False, str(error))
                continue
            reached = self.reached_dialogue
            if reached:
                self.reached_count += 1
            if on_attempt:
                on_attempt(k, reached, None)
            if ok:
                self.debug_unlocked = True
                return True, (id_addr, identity), k
        return False, (id_addr, None), tries

    BLOCK_SIZE = BLOCK_SIZE
    BLOCKS_PER_TRANSFER = 16                              # the most blocks in one USB transfer

    def read_block(self, addr: int) -> bytes:
        """Read 1024 bytes from a 1 KiB-aligned address."""
        if addr & (self.BLOCK_SIZE - 1):
            raise DapError("block read must be 1KiB-aligned: 0x%08X" % addr)
        for tx, nrx in _IO_SELECT:
            self.exchange(tx, nrx)
        resp = self.exchange(_readmem(addr, _REG_BLOCK), _RESP_BLOCK)
        data = _decode_words(resp, self.BLOCK_SIZE // 4)
        if data is None or not any(resp):
            raise DapError("no response for block 0x%08X" % addr)
        return data

    def read_blocks(self, addrs: Sequence[int]) -> bytes:
        """Read several 1 KiB blocks in one USB transfer.

        Each block read is preceded by its own IO select telegrams."""
        steps = []
        for block_addr in addrs:
            if block_addr & (self.BLOCK_SIZE - 1):
                raise DapError("block read must be 1KiB-aligned: 0x%08X" % block_addr)
            steps += list(_IO_SELECT)
            steps.append((_readmem(block_addr, _REG_BLOCK), _RESP_BLOCK))
        out = self._batched(steps)
        data = bytearray()
        for reply, (_, n) in zip(out, steps):
            if n != _RESP_BLOCK:
                continue
            words = _decode_words(reply, self.BLOCK_SIZE // 4)
            if words is None or not any(reply):
                raise DapError("no response in batched block read")
            data += words
        return bytes(data)

    def close(self):
        if self.ctx is not None:
            self._ftdi.set_bitmode(self.ctx, 0, self._ftdi.BITMODE_RESET)
            self._ftdi.usb_close(self.ctx)
            self._ftdi.free(self.ctx)
            self.ctx = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
