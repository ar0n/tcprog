# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""Firmware images: loading them through bincopy, flat binaries and hexdumps."""
import os
import sys

import bincopy

_PARSE_ERRORS: tuple[type[Exception], ...]
try:
    from elftools.common.exceptions import ELFError  # bincopy reads ELF through pyelftools
    _PARSE_ERRORS = (bincopy.Error, ValueError, ELFError)
except ImportError:
    _PARSE_ERRORS = (bincopy.Error, ValueError)


class FirmwareSegment:
    __slots__ = ("addr", "data")

    def __init__(self, addr, data):
        self.addr = addr
        self.data = bytes(data)

    @property
    def end(self):
        return self.addr + len(self.data)

    def crop(self, lo, hi):
        """Returns the part of this segment between lo and hi as an (addr, bytes)
        pair, or None if the segment has no bytes there."""
        start, end = max(self.addr, lo), min(self.end, hi)
        if start >= end:
            return None
        return start, self.data[start - self.addr:end - self.addr]

    def __repr__(self):
        return "FirmwareSegment(0x%08X, %d bytes)" % (self.addr, len(self.data))


class FirmwareImage:
    __slots__ = ("segments",)

    def __init__(self, segments):
        self.segments = segments

    @property
    def total_bytes(self):
        return sum(len(segment.data) for segment in self.segments)

    @property
    def span(self):
        if not self.segments:
            return (0, 0)
        return (self.segments[0].addr, self.segments[-1].end)

    def covered(self, lo, hi):
        """Returns how many bytes between lo and hi the image holds."""
        return sum(len(piece[1]) for segment in self.segments
                   if (piece := segment.crop(lo, hi)) is not None)

    def bytes_at(self, addr, size):
        """Returns the image's size bytes from addr, or None if the image does not
        hold all of them."""
        out = bytearray(size)
        for segment in self.segments:
            piece = segment.crop(addr, addr + size)
            if piece is not None:
                start, data = piece
                out[start - addr:start - addr + len(data)] = data
        return bytes(out) if self.covered(addr, addr + size) == size else None


def load_image(path, fmt=None, address=None):
    """Load a firmware image and return it as a FirmwareImage.

    bincopy recognises the text formats SREC, Intel HEX and TI-TXT by their
    content. It cannot recognise a raw .bin, which also needs a load address, or
    an ELF file, which is binary. Those two are chosen by --format or by the file
    extension. An ELF file without an extension needs an explicit --format elf."""
    if fmt is None:
        ext = os.path.splitext(path)[1].lower()
        if ext == ".bin":
            fmt = "bin"
        elif ext == ".elf":
            fmt = "elf"
    if fmt == "bin" and address is None:
        raise ValueError("raw .bin image '%s' needs a load address; pass -a/--address" % path)
    binfile = bincopy.BinFile()
    try:
        if fmt == "bin":
            binfile.add_binary_file(path, address=address)
        elif fmt == "elf":
            binfile.add_elf_file(path)
        else:
            binfile.add_file(path)        # bincopy detects SREC, Intel HEX or TI-TXT
    except OSError as error:
        raise ValueError("cannot read image '%s'; %s"
                         % (path, (error.strerror or str(error)).lower()))
    except _PARSE_ERRORS as error:
        # bincopy raises its own errors for bad records. A binary file read as
        # text raises a ValueError, such as UnicodeDecodeError. pyelftools raises
        # ELFError for a file that is not ELF.
        reason = str(error).rstrip(".")
        if reason[:1].isupper() and not reason[1:2].isupper():
            reason = reason[0].lower() + reason[1:]
        raise ValueError("bad image '%s'; %s" % (path, reason))
    segments = [FirmwareSegment(segment.address, segment.data) for segment in binfile.segments]
    return FirmwareImage(segments)


def output_format(path):
    """Return the output format for a file name's extension. The default is bin."""
    if not path:
        return "bin"
    ext = os.path.splitext(path)[1].lower()
    if ext in (".hex", ".ihex", ".ihx"):
        return "hex"
    # SREC has no single extension. It is .srec, .mot, .sre, or .s followed by
    # digits, such as .s19 or .s37.
    if ext in (".srec", ".mot", ".sre") or (ext[:2] == ".s" and ext[2:].isdigit()):
        return "srec"
    return "bin"


def flat_binary(segments, start, end):
    """Lay out (addr, bytes) segments as one flat image from start up to end.

    Bytes that no segment covers are set to 0x00. Returns the image bytes and a
    list of the (lo, hi) spans that were filled."""
    out = bytearray(end - start)
    gaps, pos = [], start
    for addr, data in sorted(segments):
        out[addr - start:addr - start + len(data)] = data
        if addr > pos:
            gaps.append((pos, addr))
        pos = max(pos, addr + len(data))
    if pos < end:
        gaps.append((pos, end))
    return bytes(out), gaps


def hexdump(data, base):
    for off in range(0, len(data), 16):
        row = data[off:off + 16]
        hexs = " ".join("%02x" % b for b in row)
        text = "".join(chr(b) if 32 <= b < 127 else "." for b in row)
        sys.stdout.write("%08x  %-47s  %s\n" % (base + off, hexs, text))
