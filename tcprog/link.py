# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The memory calls that the flash, read and UCB code make on a link.

The DAP link (`dap.Dap`) provides them. Code typed with `Link` uses only these
calls, so another transport that provides them can take the DAP's place."""
from collections.abc import Sequence
from typing import Protocol

# The size of one block read (`read_block`, `read_blocks`).
BLOCK_SIZE = 1024


class LinkError(RuntimeError):
    """A read, write or flash command over the link failed."""


class Link(Protocol):
    # The most blocks that one `read_blocks` call takes.
    BLOCKS_PER_TRANSFER: int

    def connect(self) -> bool:
        """Run the connect sequence. Returns True if the link is up."""
        ...

    def read_word(self, addr: int) -> int:
        """Read one 32-bit word. Raises LinkError when it gets no answer."""
        ...

    def try_read_word(self, addr: int) -> int | None:
        """Read one 32-bit word, or return None when it gets no answer."""
        ...

    def read_word_retry(self, addr: int, tries: int = 2) -> int | None:
        """Like try_read_word, but connects again before each retry."""
        ...

    def read_block(self, addr: int) -> bytes:
        """Read BLOCK_SIZE bytes from a BLOCK_SIZE-aligned address."""
        ...

    def read_blocks(self, addrs: Sequence[int]) -> bytes:
        """Read several BLOCK_SIZE-aligned blocks, in order."""
        ...

    def write_word(self, addr: int, value: int) -> None:
        """Write one 32-bit word."""
        ...
