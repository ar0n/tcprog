# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Aron Szabo <aron@aron.ws>
"""The device database. Each part has one TOML file in devices/, loaded as a Chip.

A part file names its family defaults with a line such as `base = "tc3xx"`, which
refers to devices/family/tc3xx.toml, and can override any key from there. The
family file also holds the base memory map. A part inherits those ranges. It
changes keys of a range by giving them under the same name, for example
`dflash0 = { size = 0x18000 }`, and removes a range with `name = false`.

A file without `base` lists every range itself. A custom --device file can use
this to confine a write to exactly those ranges. Custom device files may also be
JSON, which is the older format."""
import copy
import json
import tomllib
from importlib.resources import files

_DEVICES = files(__package__).joinpath("devices")


def _int(x):
    if x is None:
        return None
    return x if isinstance(x, int) else int(str(x), 0)


class MemRange:
    """One address range of the device file.

    A write-protected range is never programmed or erased. An erase-protected
    range is never left erased: `erase` refuses it, and a write must reprogram
    every logical sector of it that it erases. Either kind may lie inside another
    range, such as a boot loader inside PFLASH."""
    __slots__ = ("base", "erase_protected", "kind", "name", "size", "write_protected")

    def __init__(self, name, kind, base, size, write_protected=False, erase_protected=False):
        self.name, self.kind, self.base, self.size = name, kind, base, size
        self.write_protected, self.erase_protected = write_protected, erase_protected

    @property
    def end(self):
        return self.base + self.size

    def contains(self, addr):
        return self.base <= addr < self.base + self.size


# The keys a [memory] entry may have. Any other key is refused, so a misspelt
# flag cannot leave a range unprotected.
_RANGE_KEYS = {"name", "kind", "base", "size", "_note", "write_protected", "erase_protected"}


def noncached_alias(addr):
    """Returns the non-cached alias (0xA...) of a cached PFLASH address.

    Cached PFLASH addresses run from 0x80000000 to 0x81FFFFFF, and flash command
    parameters must use the non-cached alias. Other addresses are returned
    unchanged. The range goes past 0x81000000 because the 20 MB PFLASH of the
    TC4D7 does."""
    return addr | 0x20000000 if addr & 0xFE000000 == 0x80000000 else addr


# The PFLASH size for each code of SCU_CHIPID.FSIZE on TC3xx.
_FSIZE_BYTES = tuple(int(mb * 0x100000) for mb in
                     (0.25, 0.5, 1, 1.5, 2, 2.5, 3, 4, 5, 6, 7, 8, 10, 12, 14, 16))


class Chip:
    def __init__(self, spec):
        self.name = str(spec["name"]).lower()
        self.family = str(spec.get("family", "")).lower()
        self.aliases = tuple(alias.lower() for alias in spec.get("aliases", ()))
        # The identity register and the value it reads on this part. The register
        # is SCU_CHIPID, or CBS_JTAGID on TC4xx. The old chipid_* keys are still
        # accepted.
        self.id_addr = _int(spec.get("id_addr", spec.get("chipid_addr")))
        self.id_value = _int(spec.get("id_value", spec.get("chipid")))
        self.id_mask = _int(spec.get("id_mask", spec.get("chipid_mask"))) or 0xFFFFFFFF
        # True if a part that does not answer may need a reset to enter DAP mode.
        self.reset_if_no_answer = bool(spec.get("reset_if_no_answer", False))
        # On TC2xx, the size of one PFLASH bank. The logical sector sizes follow
        # from it. It is 0 where the layout is not known, and then write and erase
        # refuse PFLASH.
        self.pflash_bank_size = _int(spec.get("pflash_bank_size")) or None
        # On TC2xx, the start of each PFLASH bank, for parts whose banks are not
        # pflash_bank_size apart. The TC26x has a 1 MiB PF0 followed by PF1.
        self.pflash_banks = sorted(_int(base) for base in spec.get("pflash_banks", ()))
        # [memory] maps each range name to its kind, base and size. The older list
        # form, where each entry has its own "name", is still accepted.
        memory = [dict(region, name=name) for name, region in _memory(spec).items()
                  if region is not False]
        for region in memory:
            unknown = set(region) - _RANGE_KEYS
            if unknown:
                raise ValueError("memory range %s: unknown key(s) %s"
                                 % (region.get("name"), ", ".join(sorted(unknown))))
        ranges = [MemRange(region["name"], region.get("kind", ""), _int(region["base"]),
                           _int(region["size"]),
                           bool(region.get("write_protected", False)),
                           bool(region.get("erase_protected", False)))
                  for region in memory]
        # Every PFLASH range also has a cached alias whose address starts with 0x8.
        # The alias is added unless the file lists a range at that address itself.
        listed = {r.base for r in ranges}
        ranges += [MemRange(r.name + "_cached", "pflash", r.base & ~0x20000000, r.size)
                   for r in ranges if r.kind == "pflash" and r.base >> 28 == 0xA
                   and r.base & ~0x20000000 not in listed]
        self.memory = tuple(ranges)
        # The bootstrap loader's load address, and the ASCLIN0 and watchdog
        # registers it uses.
        self.bsl_load = _int(spec.get("bsl_load"))
        self.asclin_flags = _int(spec.get("asclin_flags"))
        self.asclin_flagsclear = _int(spec.get("asclin_flagsclear"))
        self.asclin_txdata = _int(spec.get("asclin_txdata"))
        self.asclin_rxdata = _int(spec.get("asclin_rxdata"))
        self.wdt_cpu0con0 = _int(spec.get("wdt_cpu0con0"))
        self.wdt_safcon0 = _int(spec.get("wdt_safcon0"))
        # Live protection registers. The TC3xx next boot validation reads PROCONPF,
        # PROCONDF and PROCONDBG. hf_protect shows where Disable Protection is in
        # effect.
        self.proconpf = _int(spec.get("proconpf"))
        self.procondf = _int(spec.get("procondf"))
        self.procondbg = _int(spec.get("procondbg"))
        self.hf_protect = _int(spec.get("hf_protect"))
        # Variants with less flash. This maps an SCU_CHIPID.FSIZE code to the
        # non-cached PFLASH banks of that variant, each as a (base, size) pair. The
        # keys of [pflash_variants] are FSIZE codes.
        self.pflash_variants = {
            int(str(code), 16): tuple((_int(base), _int(size)) for base, size in banks)
            for code, banks in spec.get("pflash_variants", {}).items()}
        # Set on a variant whose PFLASH size has no layout in the device file.
        self.unmapped_pflash_size = None

    def for_identity(self, id_addr, value):
        """Returns this chip as the identity register describes it.

        On TC3xx, SCU_CHIPID.FSIZE gives the PFLASH size. If [pflash_variants]
        has a layout for that size, the result gets those banks. If the size
        differs from this file's and has no layout, the result gets
        `unmapped_pflash_size` set to the size in bytes. If SCU_CHIPID.SEC is
        clear, the part has no HSM and no DF1, so the dflash1 range is dropped.
        In every other case the result is self."""
        if self.family != "tc3xx" or value is None or id_addr != self.id_addr:
            return self
        variant = self._with_fsize((value >> 24) & 0xF)
        if not value >> 31 and any(r.name == "dflash1" for r in variant.memory):
            variant = copy.copy(variant)
            variant.memory = tuple(r for r in variant.memory if r.name != "dflash1")
        return variant

    def _with_fsize(self, fsize):
        """Returns this chip with the PFLASH that SCU_CHIPID.FSIZE code `fsize` gives.

        for_identity describes the rules."""
        size = _FSIZE_BYTES[fsize]
        if fsize in self.pflash_variants:
            banks = self.pflash_variants[fsize]
        elif size == sum(r.size for r in self.noncached_ranges("pflash")):
            return self
        else:
            variant = copy.copy(self)
            variant.unmapped_pflash_size = size
            return variant
        pflash = [MemRange("pflash%d" % n, "pflash", base, size)
                  for n, (base, size) in enumerate(banks)]
        cached = [MemRange("pflash%d_cached" % n, "pflash", base & ~0x20000000, size)
                  for n, (base, size) in enumerate(banks)]
        variant = copy.copy(self)
        variant.memory = tuple(pflash + cached +
                               [r for r in self.memory if r.kind != "pflash" or r.write_protected
                                or r.erase_protected])
        return variant

    def matches_id(self, value):
        return self.id_value is not None and (value & self.id_mask) == (self.id_value & self.id_mask)

    def range_at(self, addr):
        for region in self.memory:
            if region.contains(addr):
                return region
        return None

    def kind_at(self, addr):
        region = self.range_at(addr)
        return region.kind if region else "?"

    def ranges(self, kind):
        return [region for region in self.memory if region.kind == kind]

    def outer_ranges(self):
        """Returns the ranges that do not lie inside another range of the file."""
        return [r for r in self.memory
                if not any(o is not r and o.base <= r.base and r.end <= o.end
                           and (o.base, o.end) != (r.base, r.end) for o in self.memory)]

    def protected_at(self, lo, hi, flag):
        """Returns the first range that has `flag` set and overlaps [lo, hi), or None.

        `flag` is "write_protected" or "erase_protected". A cached PFLASH address
        is the same flash as its non-cached alias, so the check uses the alias."""
        lo, hi = noncached_alias(lo), noncached_alias(hi - 1) + 1
        for region in self.memory:
            if getattr(region, flag) and region.base < hi and lo < region.end:
                return region
        return None

    def first_range(self, kind):
        for region in self.memory:
            if region.kind == kind:
                return region
        return None

    def noncached_ranges(self, kind):
        """Returns the address ranges of a kind, sorted by address.

        For PFLASH these are the banks without their cached aliases. On TC35x and
        TC36x the banks can leave gaps between them. For UCBs they are all UCB
        blocks. For DFLASH it is only DFLASH0, not the separate HSM DFLASH."""
        outer = sorted((region for region in self.outer_ranges()
                        if region.kind == kind and region.base >> 28 != 0x8),
                       key=lambda region: region.base)
        return outer[:1] if kind == "dflash" else outer


def _memory(spec):
    """Returns a spec's [memory] as a dict that maps each name to its range.

    It accepts the table form and the older list form, where each entry has its
    own "name"."""
    memory = spec.get("memory", {})
    if isinstance(memory, dict):
        return dict(memory)
    return {region["name"]: region for region in memory}


def _with_base(spec):
    """Returns the part spec merged on top of the family defaults that `base` names.

    Memory ranges are merged by name. A part's range overrides only the keys it
    gives, such as just `size`, of the family's range. `false` removes the range.
    New names are added after the family's ranges."""
    if "base" not in spec:
        return spec
    entry = _DEVICES.joinpath("family", "%s.toml" % spec["base"])
    if not entry.is_file():
        raise ValueError("unknown base %r" % spec["base"])
    merged = tomllib.loads(entry.read_text())
    memory = _memory(merged)
    for name, region in _memory(spec).items():
        inherited = memory.get(name)
        memory[name] = (dict(inherited, **region) if isinstance(region, dict)
                        and isinstance(inherited, dict) else region)
    merged.update(spec)
    merged["memory"] = {name: region for name, region in memory.items() if region is not False}
    return merged


def _load_chips():
    """Load the built-in device database from the packaged devices/ directory."""
    by_name = {}
    for entry in sorted(_DEVICES.iterdir(), key=lambda p: p.name):
        if not entry.name.endswith(".toml"):
            continue
        try:
            chip = Chip(_with_base(tomllib.loads(entry.read_text())))
        except (OSError, ValueError, KeyError) as error:
            raise ValueError("bad device file %s: %s" % (entry.name, error))
        by_name[chip.name] = chip
    return by_name


_CHIPS = _load_chips()


def lookup_chip(name):
    wanted = name.strip().lower()
    if wanted in _CHIPS:
        return _CHIPS[wanted]
    for chip in _CHIPS.values():
        if wanted == chip.family or wanted in chip.aliases:
            return chip
    return None


def chip_by_identity(id_addr, id_value):
    """Returns the chip whose identity register at `id_addr` reads `id_value`, or None."""
    for chip in _CHIPS.values():
        if chip.id_addr == id_addr and chip.matches_id(id_value):
            return chip
    return None


def id_addrs():
    """Returns the distinct identity register addresses in the database, older families first."""
    out = []
    for chip in all_chips():
        if chip.id_addr is not None and chip.id_addr not in out:
            out.append(chip.id_addr)
    return out


def load_device_file(path):
    """Load a Chip from a device file the user supplies.

    A file ending in .json is read as JSON, anything else as TOML."""
    if path.endswith(".json"):
        with open(path) as handle:
            return Chip(_with_base(json.load(handle)))
    with open(path, "rb") as handle:
        return Chip(_with_base(tomllib.load(handle)))


def all_chips():
    return sorted(_CHIPS.values(), key=lambda chip: (chip.family, chip.name))
