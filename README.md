# tcprog - AURIX TC2xx/TC3xx/TC4xx flash programmer

> **Work in progress.** Under active development and not yet stable.

A flash programmer for Infineon AURIX, for DAP probes based on FTDI chips: the
miniWiggler or other FTDI-based probes. It identifies the part, reads, writes and
erases flash, and reads and checks the UCBs and boot mode headers, across three
AURIX generations (TC2xx / 1G, TC3xx / 2G and TC4xx / 3G). It is **not** a
debugger or emulator.

## Install

Python 3.11 or newer. A Python package: run it from a source checkout with
`python -m tcprog` (or the `./tcprog-cli` launcher), or `pip install .` for a
`tcprog` command.

- **bincopy** (required) parses firmware images.
- **ftdi1**, the libftdi1 Python binding, is needed for the DAP transport. It is
  not on PyPI; install your distribution's libftdi1 Python bindings.
  `list` and `--dry-run` work without it.
- The user needs access to the probe's USB device (`058b:0043` for Infineon DAS
  probes). `udev/60-tcprog.rules` grants it to the logged-in user and the `plugdev`
  group: copy it to `/etc/udev/rules.d/`, then `udevadm control --reload` and
  `udevadm trigger` (as root). `list probes` marks a probe without access, and
  opening one fails with exit 77 and a pointer to the rule.

```
python -m tcprog --help
python -m tcprog list probes         # attached FTDI/DAP probes
python -m tcprog list chips          # supported parts for --chip
python -m tcprog ident -p 058b:0043:<serial>
python -m tcprog write --dry-run -c tc375 app.srec
python -m tcprog write -c tc375 -p 058b:0043:<serial> app.srec
```

## Commands

Every command except `list` accepts the [common options](#common-options),
before or after the command (`tcprog -c tc375 -p 058b:0043:<serial> ucb`).
`--progress` (on `read` and `write`) shows progress on stderr: on a terminal as
one line updated in place, otherwise (CI logs, pipes) as a plain line every 10 %,
plus the current state when a step takes longer than 30 s, so a slow step does not
look hung. `--progress-interval SECS` changes those 30 s and turns `--progress` on.
`-v` logs each step (reading, blank-check, erase, programming, verifying) as a
line of its own instead.

### list

Lists attached FTDI/DAP probes, or the parts `--chip` accepts.

| Option | Meaning |
|---|---|
| `probes` | attached FTDI/DAP probes (marked when the user has no access) |
| `chips [NAME]` | supported parts for `--chip`; with a NAME, that part's memory map |
| `--json` | the list as JSON on stdout |

### ident

Reads the identity register and reports the part: chip name, step, HSM flag
and PFLASH/DFLASH sizes. The chip name is matched in the device database, which
holds series-level identity values (the CHID field of `SCU_CHIPID`) for TC21x,
TC22x, TC23x, TC26x, TC27x, TC29x, TC32x, TC33x/TC33xEXT, TC35x, TC36x,
TC37x/TC37xEXT and TC38x, and the TC4D7 JTAG ID; other parts (TC39x, TC49x)
are not recognised automatically, so pass `-c`. TC2xx and TC3xx use
`SCU_CHIPID` (its CHTEC field tells the generations apart); TC4xx has no
`SCU_CHIPID`, so it reads `CBS_JTAGID` (`0xFA180080`) and reports the JTAG part
number and version instead of the HSM flag. It reports identity only, not
protection state. With an unlock option it also lifts the protection and leaves
it lifted until the next reset.

| Option | Meaning |
|---|---|
| `--check NAME` | exit 80 unless the detected chip matches `NAME` |
| `--fields LIST` | comma-separated subset of fields to print |
| `--json` | result as JSON on stdout |

### read

Dumps a range or a whole region to a file (bin/srec/hex) or as a hexdump. Reads
are 1 KiB blocks, 16 per USB transfer. Reading erased PFLASH raises an
ECC error and can wedge the target, so it warns when a range falls outside a
known address range. A plain read covers exactly the requested range. A bin
file is one flat run of bytes, so whatever lies between the data (blank flash with
`--skip-blank`, the gaps between several ranges) is filled with 0x00, and a
warning says how much; srec and hex keep only the data.
`--skip-blank` reads a mostly blank device and keeps only the programmed data:
on TC3xx/TC4xx PFLASH, DFLASH and UCBs the flash controller's blank-check finds
the programmed logical sectors, wordlines and pages, and only those are read; a
programmed UCB is read whole. A whole TC4D7 PFLASH takes about 13 s, a TC375
PFLASH about 4 s. Blank DFLASH reads as
0x00, so this is also what tells blank DFLASH from programmed zeros. On TC2xx
DFLASH0 the blank-check works per 8 KiB logical sector and a programmed sector
is read whole. On TC2xx PFLASH the blank-check stops a running application, so
tcprog halts CPU0 at reset, checks each logical sector, reads the programmed ones
(a 1 KiB block that does not answer page by page) and resets the target
afterwards. A debug-locked TC2xx is not halted: after the debug unlock its
application does not run until the next reset. Where CPU0 cannot be halted it reads every block that way with the
application running, which is much slower. Elsewhere (TC2xx UCBs, RAM) it
keeps the blocks that answer.

| Option | Meaning |
|---|---|
| `--addr`, `--length` | range to read |
| `--region NAME[,NAME]` | read whole address ranges: a range of the device file (`pflash0`, `dflash0`, `dflash1`, `ucb0`, ...) or a kind (`pflash`: every PFLASH bank, `dflash`: DFLASH0, `ucb`: every UCB block) |
| `-o`, `--output FILE` | output file (bin/srec/hex by extension); omit to hexdump |
| `--format FMT` | override the output format |
| `--skip-blank`, `--sparse` | read only the programmed data, skipping blank flash |
| `--json` | result summary as JSON on stdout |
| `--progress` | show a progress line |
| `--progress-interval SECS` | off a terminal, also print the current state when a step takes longer than SECS (default 30); turns on `--progress` |

### ucb

Reads the User Configuration Blocks: each UCB's confirmation state (CONFIRMED /
UNLOCKED / ERASED, which counts as errored) and the boot mode header (BMHD)
contents and CRC. `verify` exits 81 if a confirmation word is unrecognized or a
BMHD is invalid; `export` dumps the raw BMHD UCBs: all four, and on TC3xx their
COPYs too (in a bin file the 2 KiB between ORIGs and COPYs is 0x00, with a
warning); on TC2xx the BMHD locations in PFLASH that hold data. It judges the
BMHDs as the startup software does and marks the one it boots from (TC2xx: BMHD0..3
at `0xA0000000`, `0xA0020000`, `0xA000FFE0`, `0xA001FFE0`):
`verify` fails if none of BMHD0..3 is valid, on TC3xx also if a PFLASH,
DFLASH or DBG UCB has neither a valid ORIG nor COPY, and on TC2xx if any UCB
the startup software evaluates (PFLASH, DFLASH, HSMCOTP and OTP with every
configuration set, DBG, HSM) is errored: a confirmation other than UNLOCKED or
CONFIRMED, or a word that fails the ECC in the original and its copy. On TC2xx
and TC3xx it also prints a **Next boot validation** (see
[Protection](#protection-and-unlocking)).

| Option | Meaning |
|---|---|
| `decode` / `verify` / `export` | action (default `decode`) |
| `-o`, `--output FILE` | `export`: output file |
| `--format FMT` | `export`: output format (default: from the `-o` extension) |
| `--json` | `decode`/`verify` result as JSON on stdout |

In the JSON, each UCB has `orig` and `copy` (`{"state": ..., "word": "0x..."}`, or
`null` where the UCB has no such code) and `in_use` (`"orig"`, `"copy"` or `null`).
`state` is one of `unlocked`, `confirmed`, `errored`, `erased`, `unknown`,
`read_protected` or `unreadable`; `word` is `null` when the code did not answer.

### write

Programs an image (requires `-c/--chip`, or `-c auto` to detect the part): erases the covered logical sectors (PFLASH and
DFLASH), programs it, then verifies by reading back. Programming uses the flash
controller's Write Burst (PFLASH 256 B on TC3xx, 512 B on TC4xx; DFLASH 32 B)
wherever the image covers a whole aligned burst, and single pages elsewhere. It runs the
memory-map allowlist and the UCB gate, shows the range, regions (UCBs by name)
and logical sector count, and asks before touching flash.

On TC3xx, PFLASH program/erase can be refused while the application runs. For
PFLASH, `write` and `erase` therefore reset the part with a halt-after-reset
request, keep CPU0 at its first instruction during the operation, and reset again
afterwards so the application restarts (`--after` chooses).

| Option | Meaning |
|---|---|
| `FIRMWARE` | image to write (`.elf` / `.hex` / `.srec` / `.bin`) |
| `-a`, `--address ADDR` | load address for a raw `.bin` |
| `--format FMT` | override the image format |
| `--erase covered\|changed` | `covered` (default): erase and program every logical sector the image covers; `changed`: compare first (blank-check and read) and leave the logical sectors that already hold exactly the image's data alone, neither erased nor programmed |
| `--no-verify` | skip read-back verification |
| `--after reset\|no-reset\|halt` | if CPU0 was halted for the operation: restart the application (default) or leave CPU0 halted |
| `--enable-ucb-write` | allow writing a UCB region |
| `-n`, `--dry-run` | parse and plan, touch nothing |
| `-y`, `--yes` | answer yes to the confirmation prompt |
| `--json` | result summary as JSON on stdout: erase mode, erased, programmed and unchanged ranges, bytes, verify, `--after`, milliseconds |
| `--progress` | show a progress line |
| `--progress-interval SECS` | off a terminal, also print the current state when a step takes longer than SECS (default 30); turns on `--progress` |

### erase

Erases the logical sectors covering a range (requires `-c/--chip`): PFLASH
16 KiB; DFLASH 4 KiB on TC3xx, 2 KiB on TC4xx. The UCBs are erase-protected (see
"Protected ranges").
Ranges are split so that one flash command never exceeds the controller's limits
(512 KB PFLASH / 256 KB DFLASH, inside one bank), and every command's error flags
are checked, so a rejected erase fails with an error instead of reporting
success. Asks before erasing.

| Option | Meaning |
|---|---|
| `--addr`, `--length` | range to erase, rounded out to whole logical sectors |
| `--region NAME[,NAME]` | erase whole address ranges, named as for `read` (needs `--allow-erase-all`) |
| `--allow-erase-all` | allow erasing a whole region |
| `--enable-ucb-write` | allow erasing a UCB (only in a device file that does not mark it `erase_protected`) |
| `--after reset\|no-reset\|halt` | if CPU0 was halted for the operation: restart the application (default) or leave CPU0 halted |
| `-y`, `--yes` | answer yes to the confirmation prompt |
| `--json` | result summary as JSON on stdout: erased ranges, logical sector count, milliseconds |

### Common options

Accepted by `ident`, `read`, `ucb`, `write` and `erase`:

| Option | Meaning | Default / env |
|---|---|---|
| `-c`, `--chip NAME` | target part or family (e.g. `tc375`, `tc37x`), or `auto` to detect the connected part; `ident`, `read` and `ucb` detect it when `-c` is left out, `write` and `erase` only with `-c auto` | `TCPROG_CHIP` |
| `--device FILE` | custom device file (TOML) instead of a built-in part; its address ranges act as the write allowlist | |
| `-p`, `--probe ID` | FTDI probe as `VID:PID` or `VID:PID:SERIAL` | `TCPROG_PROBE` |
| `--speed KHZ` | DAP clock in kHz | 1000 |
| `--connect-under-reset` | reset the target while attaching; without it the target keeps running | off |
| `--debug-unlock-pw PW` | 256-bit debug password: 8 comma-separated words (dec or `0x` hex), e.g. `1,2,3,4,5,6,7,8` | `TCPROG_DEBUG_UNLOCK_PW` |
| `--pflash-unlock-pw [PW]` | lift PFLASH protection; without a value the debug password is used | `TCPROG_PFLASH_UNLOCK_PW` |
| `--dflash-unlock-pw [PW]` | lift DFLASH protection; without a value the debug password is used | `TCPROG_DFLASH_UNLOCK_PW` |
| `-q`, `--quiet` | only print errors | |
| `-v`, `--verbose` | more detail | |

## Protection and unlocking

- `--debug-unlock-pw` opens a debug-locked part with the 256-bit debug password
  (Cerberus key exchange at startup). Tested on TC2xx and TC3xx; on TC4xx it sends
  the same exchange but is untested. It takes exactly 8
  comma-separated words (e.g. `1,2,3,4,5,6,7,8` or `0x00000000,0x11111111,...`)
  and makes up to 32 attempts: an attempt can miss the short window after the reset
  even with the right password, and on TC3xx that happens often.
- `--pflash-unlock-pw` / `--dflash-unlock-pw` lift flash protection with the
  "Disable Protection" command before the operation. Given without a value they
  reuse the debug password. On TC2xx and TC3xx PFLASH and DFLASH have separate
  passwords (UCB_PFlash / UCB_DFlash, UCB_PFLASH / UCB_DFLASH); on TC4xx one
  UCB_RTC_FLASH password lifts the global read and write protection of both. A
  wrong password is refused, and the flash then refuses every retry until the
  next reset.
- An unlock lasts until the next reset. Attaching leaves the target running, so
  later commands do not need the password again; `--connect-under-reset` resets
  the part while attaching.
- On TC3xx, flash **read** protection (PFLASH or DFLASH) also keeps the debug
  interface locked at startup, and only a configured debug password (UCB_DBG)
  opens it again from the debugger side. Set the debug password before enabling
  read protection, or only application software running on the part can open
  debug again, and tcprog cannot reach it. TC4xx does not tie debug access to
  flash read protection.
- UCB changes take effect at the next reset. On TC2xx and TC3xx, `tcprog ucb`
  prints a **Next boot validation** that compares what the UCBs will install
  (PFLASH/DFLASH read protection, DFLASH write protection, the debug lock; on
  TC2xx also the PFLASH sector locks, OTP and write-once bits, HSM boot,
  destructive debug entry and newly confirmed UCBs) with the live registers,
  lists pending changes, and flags a LOCKOUT (which also fails `ucb verify`)
  when read protection would come up with no debug password, or on TC2xx when
  the HSM would keep debug locked.
  Run it after changing UCBs and before resetting: a protection written by
  mistake can still be undone while the part is running.

## Safety

- `--dry-run` parses and plans, touching nothing.
- `write`, `erase` and `read --skip-blank` read the target's identity first and refuse
  (exit 82) unless the connected silicon is the family `-c` or `--device` names,
  since the flash registers differ per family.
- `write` and `erase` show the range, regions (UCBs by name) and logical sector count and
  ask before touching flash.
- `--enable-ucb-write` is required for any write or erase that lands in a UCB
  region; without it the operation is refused (exit 82). A wrong UCB can lock you out of the
  part or stop it booting. A CONFIRMED UCB can only be changed with its password
  (Disable Protection, then erase and reprogram); without the password, and for
  UCBs that have no password such as the OTP sets, it is permanent.
- TC2xx has a single UCB per configuration: between its erase and the end of
  programming it is errored, and a reset then stops the part booting for good.
  So on TC2xx tcprog writes only UCB_PFLASH, UCB_DFLASH and UCB_DBG, each as a
  whole 1 KiB UCB, in a write with no other segments (no halt, no reset), and
  only UNLOCKED. After connecting and before the erase it judges the UCBs as
  the image leaves them, like `ucb verify`, and refuses an errored UCB or a
  next boot lockout. If the write stops part way, the message says so: do not
  reset or power off, write the UCB again.
- A device-file range marked `write_protected = true` is never programmed or
  erased, and one marked `erase_protected = true` is never left erased: `erase` refuses it,
  and a write must fill every logical sector of it that it erases. Refusals exit 82 and
  no option lifts them. The built-in UCB ranges are erase-protected. See
  "Protected ranges" below.
- BMHD validation follows the boot mode header checks documented for the startup
  software (SSW) in the user manuals, to catch a header that would not boot.
- TC2xx keeps its BMHDs in PFLASH, in logical sectors that also hold code. After
  connecting, `erase` refuses a logical sector that holds a valid BMHD, and
  `write` refuses to erase one unless the image puts a valid BMHD at the same
  address.

## Exit codes

A command that succeeds prints nothing unless `-v` is given. Diagnostics go to
stderr as one line each: `tcprog: error: ...` when the command fails,
`tcprog: refused: ...` when a safety check stops it (exit 82), and
`tcprog: warning: ...` when it goes on. A reason or hint follows after `; `. When a
write or erase stops part way (a flash or transport error, or Ctrl-C), the message
lists the ranges already erased and programmed. Without `-p` serial, more than one
matching probe is refused (exit 64) instead of opening the first one.

| Code | Name | Meaning |
|------|------|---------|
| 0  | `EX_OK`          | success |
| 64 | `EX_USAGE`       | bad arguments / missing option |
| 65 | `EX_DATAERR`     | bad or unreadable image, or bad output format |
| 69 | `EX_UNAVAILABLE` | no probe/target found, `ftdi1` binding missing, or not supported for this part |
| 73 | `EX_CANTCREAT`   | cannot write the output file |
| 74 | `EX_IOERR`       | transfer or flash operation failed |
| 77 | `EX_NOPERM`      | debug-locked and no / wrong `--debug-unlock-pw`, a flash-protection password was refused, or no access to the probe's USB device |
| 80 | `EX_CHECK`       | `ident --check`: detected part != expected |
| 81 | `EX_VERIFY`      | read-back verification mismatch, or `ucb verify` found a problem |
| 82 | `EX_REFUSED`     | a destructive op refused for safety (e.g. UCB write without `--enable-ucb-write`) |
| 130 | interrupted     | Ctrl-C stops at once: a write or erase sends Reset to Read and says what was already erased or programmed; no `--after` reset, so a halted CPU0 stays halted |

## Device database

Each part is a TOML file in `tcprog/devices/`: the memory map as an explicit
**list of address ranges** (the AURIX map has gaps: PFLASH, hole, DFLASH0, hole, UCB,
hole, CFS, DF1/HSM), plus protection and watchdog registers. Values shared by a
whole family live in `tcprog/devices/family/<family>.toml`, including the base
memory map; a part file names it with `base = "tc3xx"` and overrides what differs.
A part inherits the family's ranges, overrides keys of one by giving them under
the same name (`dflash0 = { size = 0x18000 }` keeps the family's kind and base),
and removes one with `name = false`; the cached PFLASH
alias at `0x8...` is added for every PFLASH range. `tcprog list chips NAME` shows
the resulting map. A custom `--device` file works the same way; without `base` it
lists every range itself, so a write can touch exactly those. `--chip` selects one
by name or part-number alias (e.g. `tc397`, `tc275`). Automatic detection
works for parts whose identity value is in the database (see [ident](#ident)).

For example, to drop the family's `dflash1`:

```toml
[memory]
dflash1 = false
```

### Protected ranges

A range in a device file can carry one of two flags; `read` ignores both, and no
option lifts them:

- `write_protected = true`: the range is never changed. `write` refuses image
  data in it and any logical sector it would erase there; `erase` refuses it.
- `erase_protected = true`: `erase` refuses the range, and `write` may rewrite it
  only with logical sectors the image fills completely, so no part of it is left erased.
  The built-in device files set it on every UCB range: an erased UCB, or one with
  an erased confirmation code, can lock you out of the part or stop it booting.

`write_protected` is the full lock; `erase_protected` alone still allows a
complete rewrite. A flagged range may lie inside another range, so a production device file can
keep the boot loader, the UCBs or the HSM DFLASH out of reach while the rest
stays writable. Based on the family map, it only lists what changes:

```toml
name = "tc37x-prod"
base = "tc3xx"

[memory]
bootloader = { kind = "pflash", base = 0xA0000000, size = 0x20000, write_protected = true }
ucb0       = { write_protected = true }
dflash1    = { write_protected = true }
```

The protection also covers the cached alias of a PFLASH range (`0x80000000` for
`0xA0000000`).

`--region` takes these names too (`--region bootloader`). A UCB write still needs
`--enable-ucb-write` as well.

Coverage: TC2xx `tc21x/tc22x/tc23x/tc26x/tc27x/tc29x`; TC3xx `tc32x`,
`tc33x` (incl. TC33xEXT), `tc35x/tc36x`, `tc37x` (=tc375, incl. TC37xEXT),
`tc38x/tc39x`; TC4xx `tc4dx` (TC4D7, TC4D9) and `tc49x` (TC497, TC499). The TC21x and TC22x entries assume the
TC23x register map, and `tc21x` lists no UCB block. `tc49x` lists only UCB0 (the
UCB1 size is not public), so `write` and `erase` refuse it; `read` works.

On TC35x and TC36x, PFLASH is two 2 MB banks with a reserved gap at
`0xA0200000`, so the database lists them as two address ranges (PF1 at
`0xA0300000`). `read --region pflash` and `erase --region pflash` work bank by bank.

Reduced-flash TC3xx variants (for example the 3 MB TC356TD-48F, the 4 MB TC377TX-64F
or the 8 MB TC387TP-128F) have less PFLASH than their family entry. A part file
lists their bank layouts by the PFLASH size code in `SCU_CHIPID` (FSIZE), and
after connecting tcprog uses the layout of the connected part: `write` and
`erase` refuse addresses outside it before touching the flash, and
`read --region` reads only its banks. A size the file has no layout for is
refused for PFLASH. The 8 MB TC387TP comes in two bank layouts with the same
CHIPID; tcprog uses only the ranges both have. A TC3xx part without HSM
(`SCU_CHIPID.SEC` clear, for example the TC333L) has no DF1, so its `dflash1` range
is dropped.

## Tested hardware

| Board | MCU | Probe | Tested |
|---|---|---|---|
| AURIX TC375 lite Kit (`KIT_A2G_TC375_LITE`) | SAK-TC375TP-96F300W, AA step | miniWiggler V3.1 | `ident`, debug unlock, `read`, `ucb` (incl. next boot validation), `erase`, `write` (reflashed firmware boots), UCB rewrite, DFLASH protection unlock |
| AURIX TC4D7 lite Kit (`KIT_A3G_TC4D7_LITE`) | TC4D7 | miniWiggler V3.1 | `ident`, `read` (incl. `--skip-blank`), `ucb`, `erase`, `write`, PFLASH/DFLASH protection unlock |
| AURIX TC275 lite Kit | TC275 | miniWiggler V3.1, on-board debugger | `ident`, `read` (incl. `--skip-blank`), `ucb`, PFLASH `erase` and `write` of one logical sector of the application (reflashed firmware runs) |

Other parts in the device database are untested on silicon.

## Not supported yet

- **ASC BSL transport.** Not implemented; tcprog talks to the target over DAP only.
- **TC2xx, partly.** `write` and `erase` cover PFLASH and DFLASH0 of `tc23x`,
  `tc26x`, `tc27x` and `tc29x`. Refused on TC2xx: UCB erases, UCB writes other
  than UCB_PFLASH, UCB_DFLASH and UCB_DBG (see Protection), the HSM's DFLASH1,
  and PFLASH on `tc21x` and `tc22x` (their logical sector layout and flash
  registers are not in the sources). `--erase changed` works on TC2xx; on
  DFLASH0 it counts a logical sector as changed unless the image fills it. TC2xx PFLASH logical sectors grow from 16 KiB to 256 KiB within a
  bank, and BMHD0 shares the first one with the application (see the BMHD guard
  under Protection).
- **TC4xx debug lock and unlock.** tcprog cannot lock a TC4xx: the debug lock is in
  UCB1, which only the CSRM can program. `--debug-unlock-pw` sends the same key
  exchange as on TC2xx/TC3xx, but it has not been tried on a locked TC4xx (see
  [TC4xx](#tc4xx)). Without `-c`, a debug-locked TC4xx cannot be told from a TC3xx.
- **Halting a debug-locked TC3xx** for PFLASH operations: the halt-after-reset
  would lock it again, so it is skipped with a warning.
- **TC3xx DFLASH in complement-sensing mode** (2 KiB logical sectors); tcprog assumes the
  default single-ended 4 KiB.
- **On-board debuggers** of the lite kits: they enumerate as DAP probes, but on
  the TC375 kit the reset line is wired differently, so the debug unlock's reset
  does not take effect.

## TC4xx

Supported on TC4Dx (tested on a TC4D7 lite kit), checked against the public
AURIX TC4Dx user manual.

Works:

- `ident` (via `CBS_JTAGID`; TC4xx has no `SCU_CHIPID`)
- `read`, including `--skip-blank`
- `write` / `erase` on PFLASH and DFLASH
- `ucb` for the four BMHD blocks (`0xAE404800 + n*0x800`)
- PFLASH/DFLASH protection unlock (`--pflash-unlock-pw`; one UCB_RTC_FLASH
  password covers both)

Not yet:

- debug lock (UCB1 is programmed only by the CSRM); debug unlock is untested
- `ucb` beyond the four BMHD blocks; the BMI is shown raw
- reading the UCB0 CHIPID, part-number and unique-ID words
- the ASC BSL transport
- other TC4xx families: TC49x has a read-only entry (`-c tc49x`); TC46x/TC48x use RRAM with a different controller

## Layout

    pyproject.toml        packaging (console_script `tcprog`, package-data devices)
    tcprog-cli            run from a checkout without installing
    tcprog/               the package
      cli.py              argparse subcommands + main
      target.py           connection to the part: open the link, identity, debug unlock, halt, reset
      preflight.py        write/erase plans and every refusal before the first flash command
      dap.py              DAP transport over the probe's FTDI chip (connect, unlock, read/write)
      link.py             the memory calls a link offers (the DAP is one link)
      family/             facts per family, no I/O: registers, UCB and BMHD maps, profile, layout
        base.py           shared sizes, protection bits, confirmation codes, profile/layout classes
        tc2xx.py, tc3xx.py, tc4xx.py  every fact of one family, each defined once
      flash/              flash programming and reads
        base.py           command bytes, erase limits, flash errors
        driver.py         DmuFlash: the command sequences every family shares
        tc2xx.py, tc3xx.py, tc4xx.py  per family: only the driver differences
        registry.py       the flash driver for a family
        geometry.py       logical sectors, blank-check geometry
        read.py           exact, sparse, page-by-page and blank-check reads
        program.py        erase plan, --erase changed compare, erase/program/verify
      ucb/                UCB and BMHD checks
        common.py         confirmation codes, BMHD locations, next boot evaluation
        tc2xx.py, tc3xx.py, tc4xx.py  per family: UCB reads and judgement, next boot
      bmhd.py             boot mode headers: parse, validate, CRC
      chips.py            device database (Chip, lookup/detect)
      image.py            firmware image files: load, flat binary, hexdump
      util.py             exit codes, logging, progress output, Fail
      devices/*.toml      device database (memory map + registers, one per part)
      devices/family/     per-family defaults the part files build on
    LICENSE               MIT

Image parsing is delegated to bincopy: SREC, Intel HEX and TI-TXT are detected
by content; ELF and raw `.bin` (which needs `--address`) by extension or magic.

## Sources

tcprog is built from Infineon's public documentation: the AURIX TC2xx, TC3xx
and TC4Dx user manuals and data sheets, the C166S On-Chip Debug Support user
manual (V1.1, 2001), and the iLLD driver sources in Infineon's
[AURIX_code_examples](https://github.com/Infineon/AURIX_code_examples), whose
file headers permit use under the Boost Software License.
The DAP transport has no public specification; tcprog implements it from the
miniWiggler's USB traffic and the Infineon DAP (ifxdap) patches posted to the
OpenOCD mailing list, with every telegram validated against the captures.

tcprog is not affiliated with or endorsed by Infineon. AURIX, TriCore and
miniWiggler are trademarks of Infineon Technologies AG.
