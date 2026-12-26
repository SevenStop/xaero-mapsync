#!/usr/bin/env python3
"""
Read, merge and write Xaero's World Map region files (the X_Z.zip files).

The format follows MapSaveLoad.java in Xaero's World Map (save version 7.8).

Command line:
    python merge_regions.py --base a.zip --patch b.zip --output merged.zip
    python merge_regions.py ... --keep-base      only add chunks a.zip lacks
"""

import argparse
import hashlib
import io
import os
import struct
import sys
import zipfile
import zlib
from typing import Callable, Dict, NamedTuple, Optional, Tuple

# Newest save version we understand, and the version we always write.
MAJOR = 7
MINOR = 8

# A full region is about 4 MB unpacked; anything near this is not a map file.
MAX_REGION_BYTES = 128 * 1024 * 1024


class RegionError(ValueError):
    """The file is not a region we can read safely."""


class UnsupportedRegion(RegionError):
    """Probably a fine region, but from a save version we cannot merge."""


# ── Data model ────────────────────────────────────────────────────────────────
# Everything is immutable, so regions can share chunks and pixels freely.

State = Tuple[str, tuple]           # (block name, sorted ((property, value), ...))
ChunkPos = Tuple[int, int, int, int]  # (tile x, tile z, chunk x, chunk z)

GRASS_NAME = 'minecraft:grass_block'
GRASS: State = (GRASS_NAME, ())
WATER: State = ('minecraft:water', ())


class Overlay(NamedTuple):
    state: State
    is_water: bool
    light: int
    opacity: int


class Pixel(NamedTuple):
    state: State
    height: int                 # signed 12-bit
    light: int
    biome: Optional[str]        # full id, e.g. "terralith:yellowstone"
    top_height: Optional[int]   # None = same as height
    overlays: tuple


class Chunk(NamedTuple):
    pixels: tuple               # 256 pixels, index = x * 16 + z
    interp_ver: int
    cave_start: int
    cave_depth: int


class Region:
    """chunks holds only explored chunks. A full region has 1024."""

    def __init__(self, major: int = MAJOR, minor: int = MINOR):
        self.major = major
        self.minor = minor
        self.chunks: Dict[ChunkPos, Chunk] = {}


# ── Byte reader ───────────────────────────────────────────────────────────────

class Stream:
    """Big-endian reader that raises instead of running past the end."""
    __slots__ = ('d', 'p')

    def __init__(self, data: bytes, pos: int = 0):
        self.d = data
        self.p = pos

    def read(self, n: int) -> bytes:
        end = self.p + n
        if n < 0 or end > len(self.d):
            raise RegionError('file is truncated or corrupt')
        out = self.d[self.p:end]
        self.p = end
        return out

    def u8(self) -> int:
        return self.read(1)[0]

    def u16(self) -> int:
        return int.from_bytes(self.read(2), 'big')

    def u32(self) -> int:
        return int.from_bytes(self.read(4), 'big')

    def i32(self) -> int:
        return int.from_bytes(self.read(4), 'big', signed=True)

    def string(self) -> str:
        return self.read(self.u16()).decode('utf-8', errors='surrogateescape')


# ── NBT ───────────────────────────────────────────────────────────────────────

_NBT_FIXED = {1: 1, 2: 2, 3: 4, 4: 8, 5: 4, 6: 8}
_NBT_ARRAY = {7: 1, 11: 4, 12: 8}


def _nbt_skip(s: Stream, tag: int, depth: int = 0):
    if depth > 32:
        raise RegionError('block data is nested too deeply')
    if tag in _NBT_FIXED:
        s.read(_NBT_FIXED[tag])
    elif tag in _NBT_ARRAY:
        s.read(s.i32() * _NBT_ARRAY[tag])
    elif tag == 8:
        s.read(s.u16())
    elif tag == 9:
        item, count = s.u8(), s.i32()
        if item == 0 and count > 0:
            raise RegionError('invalid list in block data')
        for _ in range(count):
            _nbt_skip(s, item, depth + 1)
    elif tag == 10:
        while (t := s.u8()) != 0:
            s.string()
            _nbt_skip(s, t, depth + 1)
    else:
        raise RegionError(f'unknown NBT tag {tag}')


def _read_block_nbt(s: Stream) -> Tuple[str, dict]:
    if s.u8() != 10:
        raise RegionError('expected a block state')
    s.string()                      # root name, always empty
    name, props = '', {}
    while (t := s.u8()) != 0:
        key = s.string()
        if t == 8:
            value = s.string()
            if key == 'Name':
                name = value
        elif t == 10 and key == 'Properties':
            while (pt := s.u8()) != 0:
                pk = s.string()
                if pt == 8:
                    props[pk] = s.string()
                else:
                    _nbt_skip(s, pt)
        else:
            _nbt_skip(s, t)
    return name, props


def _string_bytes(text: str) -> bytes:
    enc = text.encode('utf-8', errors='surrogateescape')
    return struct.pack('>H', len(enc)) + enc


def _block_nbt_bytes(state: State) -> bytes:
    name, props = state
    out = [b'\x0a\x00\x00\x08', _string_bytes('Name'), _string_bytes(name)]
    if props:
        out += [b'\x0a', _string_bytes('Properties')]
        for k, v in props:
            out += [b'\x08', _string_bytes(k), _string_bytes(v)]
        out.append(b'\x00')
    out.append(b'\x00')
    return b''.join(out)


# ── Upgrading old save versions ───────────────────────────────────────────────
# Mirrors OldFormatSupport.java.

def _strip(name: str) -> str:
    """Drop the "minecraft:" prefix. Other namespaces must be left alone."""
    return name[10:] if name.startswith('minecraft:') else name


_BIOME_ID_TABLE = {
    0:"ocean",1:"plains",2:"desert",3:"mountains",4:"forest",5:"taiga",
    6:"swamp",7:"river",8:"nether_wastes",9:"the_end",10:"frozen_ocean",
    11:"frozen_river",12:"snowy_tundra",13:"snowy_mountains",14:"mushroom_fields",
    15:"mushroom_field_shore",16:"beach",17:"desert_hills",18:"wooded_hills",
    19:"taiga_hills",20:"mountain_edge",21:"jungle",22:"jungle_hills",
    23:"jungle_edge",24:"deep_ocean",25:"stone_shore",26:"snowy_beach",
    27:"birch_forest",28:"birch_forest_hills",29:"dark_forest",30:"snowy_taiga",
    31:"snowy_taiga_hills",32:"giant_tree_taiga",33:"giant_tree_taiga_hills",
    34:"wooded_mountains",35:"savanna",36:"savanna_plateau",37:"badlands",
    38:"wooded_badlands_plateau",39:"badlands_plateau",40:"small_end_islands",
    41:"end_midlands",42:"end_highlands",43:"end_barrens",44:"warm_ocean",
    45:"lukewarm_ocean",46:"cold_ocean",47:"deep_warm_ocean",48:"deep_lukewarm_ocean",
    49:"deep_cold_ocean",50:"deep_frozen_ocean",
    127:"the_void",129:"sunflower_plains",130:"desert_lakes",
    131:"gravelly_mountains",132:"flower_forest",133:"taiga_mountains",
    134:"swamp_hills",140:"ice_spikes",149:"modified_jungle",
    151:"modified_jungle_edge",155:"tall_birch_forest",156:"tall_birch_hills",
    157:"dark_forest_hills",158:"snowy_taiga_mountains",160:"giant_spruce_taiga",
    161:"giant_spruce_taiga_hills",162:"modified_gravelly_mountains",
    163:"shattered_savanna",164:"shattered_savanna_plateau",165:"eroded_badlands",
    166:"modified_wooded_badlands_plateau",167:"modified_badlands_plateau",
    168:"bamboo_jungle",169:"bamboo_jungle_hills",170:"soul_sand_valley",
    171:"crimson_forest",172:"warped_forest",173:"basalt_deltas",
    174:"dripstone_caves",175:"lush_caves",177:"meadow",178:"grove",
    179:"snowy_slopes",180:"snowcapped_peaks",181:"lofty_peaks",182:"stony_peaks",
}

_BIOME_FIX = {
    "badlands_plateau":"badlands","bamboo_jungle_hills":"bamboo_jungle",
    "birch_forest_hills":"birch_forest","dark_forest_hills":"dark_forest",
    "desert_hills":"desert","desert_lakes":"desert",
    "giant_spruce_taiga_hills":"old_growth_spruce_taiga",
    "giant_spruce_taiga":"old_growth_spruce_taiga",
    "giant_tree_taiga_hills":"old_growth_pine_taiga",
    "giant_tree_taiga":"old_growth_pine_taiga",
    "gravelly_mountains":"windswept_gravelly_hills","jungle_edge":"sparse_jungle",
    "jungle_hills":"jungle","modified_badlands_plateau":"badlands",
    "modified_gravelly_mountains":"windswept_gravelly_hills",
    "modified_jungle_edge":"sparse_jungle","modified_jungle":"jungle",
    "modified_wooded_badlands_plateau":"wooded_badlands",
    "mountain_edge":"windswept_hills","mountains":"windswept_hills",
    "mushroom_field_shore":"mushroom_fields","shattered_savanna":"windswept_savanna",
    "shattered_savanna_plateau":"windswept_savanna","snowy_mountains":"snowy_plains",
    "snowy_taiga_hills":"snowy_taiga","snowy_taiga_mountains":"snowy_taiga",
    "snowy_tundra":"snowy_plains","stone_shore":"stony_shore",
    "swamp_hills":"swamp","taiga_hills":"taiga","taiga_mountains":"taiga",
    "tall_birch_forest":"old_growth_birch_forest",
    "tall_birch_hills":"old_growth_birch_forest",
    "wooded_badlands_plateau":"wooded_badlands","wooded_hills":"forest",
    "wooded_mountains":"windswept_forest","lofty_peaks":"jagged_peaks",
    "snowcapped_peaks":"frozen_peaks",
    "deep_warm_ocean":"warm_ocean",
}


def _fix_biome(name: str, major: int) -> str:
    short = _strip(name)
    if major < 6 and short != name:
        return 'minecraft:' + _BIOME_FIX.get(short, short)
    return name


def _biome_from_id(bid: int, major: int) -> str:
    return _fix_biome('minecraft:' + _BIOME_ID_TABLE.get(bid, 'plains'), major)


def _convert_nbt(name: str, props: dict, major: int) -> tuple:
    """mirrors convertNBT() in LegacyCompatibility.cpp"""
    s = _strip(name)
    if major == 1:
        name = {"stone_slab":"minecraft:smooth_stone_slab",
                "sign":"minecraft:oak_sign",
                "wall_sign":"minecraft:oak_wall_sign"}.get(s, name)
        s = _strip(name)
    if major < 3:
        if s == "jigsaw":
            orient = {"":"north_up","down":"down_south","up":"up_north",
                      "north":"north_up","south":"south_up",
                      "west":"west_up","east":"east_up"}
            props = {"orientation": orient.get(props.get("facing", ""), "north_up")}
        elif s == "redstone_wire":
            n, so, e, w = (props.get(d, "") for d in ("north", "south", "east", "west"))
            def _wf(v, a, b): return v if v else ("side" if not a and not b else "none")
            props = {"north": _wf(n, w, e), "south": _wf(so, w, e),
                     "east":  _wf(e, n, so), "west":  _wf(w, n, so)}
        elif s.endswith("_wall"):
            props = {k: ("low" if props.get(k) == "true" else "none")
                     for k in ("north", "south", "east", "west") if k in props}
    if major < 5:
        if s == "cauldron":
            if "level" in props: name = "minecraft:water_cauldron"
            else: props = {}
        elif s == "grass_path":
            name = "minecraft:dirt_path"
    if major < 7:
        if s == "creaking_heart" and "active" in props:
            props["creaking_heart_state"] = "awake" if props.pop("active") == "true" else "uprooted"
    return name, props


# ── Parser ────────────────────────────────────────────────────────────────────

# Pixel flag bits
_NOT_GRASS   = 1 << 0
_HAS_OVERLAY = 1 << 1
_HAS_SLOPE   = 1 << 4
_HEIGHT_BYTE = 1 << 6     # height is a separate byte (old versions)
_HAS_BIOME   = 1 << 20
_NEW_STATE   = 1 << 21
_NEW_BIOME   = 1 << 22
_BIOME_INT   = 1 << 23
_HAS_TOP     = 1 << 24
# Overlay flag bits
_OV_NOT_WATER = 1 << 0
_OV_NEW_STATE = 1 << 10


class _PixelReader:
    """Reads pixels one by one, keeping the block and biome palettes."""

    def __init__(self, s: Stream, major: int, minor: int, is115: bool):
        self.s = s
        self.major = major
        self.minor = minor
        self.color_types = minor < 5 or (major <= 2 and not is115)
        self.current = major == MAJOR and minor == MINOR
        self.states = []
        self.biomes = []
        self.cache: Dict[bytes, Pixel] = {}

    def _state(self, is_new: bool) -> State:
        if not is_new:
            return self.states[self.s.u32()]
        name, props = _read_block_nbt(self.s)
        if self.major < 7:
            name, props = _convert_nbt(name, props, self.major)
        state = (name, tuple(sorted(props.items())))
        self.states.append(state)
        return state

    def _cache_key(self) -> Optional[bytes]:
        """
        The raw bytes of the next pixel, if they always mean the same pixel:
        that is when they only refer to palette entries already read.
        """
        d, p = self.s.d, self.s.p
        unpack = struct.unpack_from
        par = unpack('>I', d, p)[0]
        if par & (_NEW_STATE | _NEW_BIOME | _HEIGHT_BYTE):
            return None
        q = p + 4
        if par & _NOT_GRASS:
            q += 4
        if par & _HAS_TOP:
            q += 1
        if par & _HAS_OVERLAY:
            count = d[q]
            q += 1
            for _ in range(count):
                op = unpack('>I', d, q)[0]
                if op & (_OV_NEW_STATE | 4):
                    return None
                q += 8 if op & _OV_NOT_WATER else 4
        if par & _HAS_BIOME:
            q += 4
        return d[p:q] if q <= len(d) else None

    def next(self) -> Pixel:
        if not self.current:
            return self._parse()
        key = self._cache_key()
        if key is None:
            return self._parse()
        pixel = self.cache.get(key)
        if pixel is None:
            pixel = self.cache[key] = self._parse()
        else:
            self.s.p += len(key)
        return pixel

    def _parse(self) -> Pixel:
        s, major, minor = self.s, self.major, self.minor
        par = s.u32()

        if par & _NOT_GRASS:
            state = self._state(bool(par & _NEW_STATE))
        else:
            state = GRASS

        if par & _HEIGHT_BYTE:
            height = s.u8()
        else:
            high = par >> (25 if minor >= 4 else 24)
            height = (par >> 12 & 0xFF) | (high & 0xF) << 8
            if height & 0x800:
                height -= 0x1000

        top_height = s.u8() if minor >= 4 and par & _HAS_TOP else None

        overlays = ()
        if par & _HAS_OVERLAY:
            overlays = tuple([self._overlay() for _ in range(s.u8())])

        color_type = par >> 2 & 3 if self.color_types else 0
        if color_type == 3:
            s.read(4)
        biome = None
        if color_type in (1, 2) or par & _HAS_BIOME:
            biome = self._biome(par)

        if minor == 2 and par & _HAS_SLOPE:
            s.read(1)

        return Pixel(state, height, par >> 8 & 0xF, biome, top_height, overlays)

    def _overlay(self) -> Overlay:
        s, minor = self.s, self.minor
        op = s.u32()
        is_water = not op & _OV_NOT_WATER
        state = WATER if is_water else self._state(bool(op & _OV_NEW_STATE))
        if minor < 1 and op & 2:
            s.read(4)
        if (self.color_types and op >> 8 & 3 == 2) or op & 4:
            s.read(4)
        if minor >= 8:
            opacity = op >> 11 & 0xF
        elif op & 8:
            opacity = max(0, min(s.i32(), 15))
        else:
            opacity = 1             # the mod's default
        return Overlay(state, is_water, op >> 4 & 0xF, opacity)

    def _biome(self, par: int) -> str:
        s, major = self.s, self.major
        if major < 4:
            bid = s.u8()
            if self.minor >= 3 and bid == 255:
                bid = s.i32()
            return _biome_from_id(bid, major)
        if not par & _NEW_BIOME:
            return self.biomes[s.u32()]
        if par & _BIOME_INT:
            biome = _biome_from_id(s.i32(), major)
        else:
            biome = _fix_biome(s.string(), major)
        self.biomes.append(biome)
        return biome


def _parse(data: bytes) -> Region:
    s = Stream(data)
    if not data:
        raise RegionError('file is empty')
    if data[0] != 255:
        raise UnsupportedRegion('this region uses a pre-1.13 save format that cannot be '
                                'merged; open the area in game once to upgrade it')
    s.read(1)
    major, minor = s.u16(), s.u16()
    if major > MAJOR or minor > MINOR:
        raise UnsupportedRegion(f'save version {major}.{minor} is newer than the supported '
                                f'{MAJOR}.{MINOR}; MapSync needs an update')
    if major == 0:
        raise UnsupportedRegion('this region uses a pre-1.13 save format that cannot be merged')
    is115 = major == 2 and minor >= 5 and s.u8() == 1

    region = Region(major, minor)
    reader = _PixelReader(s, major, minor, is115)
    seen_tiles = set()
    end = len(data)

    while s.p < end:
        coords = s.u8()
        tx, tz = coords >> 4, coords & 0xF
        if tx > 7 or tz > 7 or coords in seen_tiles:
            raise RegionError('invalid or repeated tile position')
        seen_tiles.add(coords)
        for cx in range(4):
            for cz in range(4):
                if data[s.p:s.p + 4] == b'\xff\xff\xff\xff':
                    s.p += 4
                    continue
                pixels = tuple([reader.next() for _ in range(256)])
                interp = s.u8() if minor >= 4 else 0
                cave_start = s.i32() if minor >= 6 else 0
                # 32 is what the mod assumes for saves without a depth
                cave_depth = s.u8() if minor >= 7 else (32 if minor >= 6 else 0)
                region.chunks[tx, tz, cx, cz] = Chunk(pixels, interp, cave_start, cave_depth)
    return region


def parse_region(data: bytes) -> Region:
    """Parse the contents of region.xaero. Raises RegionError if it is unusable."""
    try:
        return _parse(data)
    except RegionError:
        raise
    except (IndexError, struct.error) as e:
        raise RegionError(f'file is truncated or corrupt ({e})') from e


# ── Serializer ────────────────────────────────────────────────────────────────

class _PixelWriter:
    def __init__(self):
        self.states: Dict[State, int] = {}
        self.biomes: Dict[str, int] = {}
        # id(pixel) -> bytes. Safe because the regions being written keep
        # every pixel alive for as long as this writer is used.
        self.cache: Dict[int, bytes] = {}

    def _state_ref(self, state: State) -> Tuple[bool, bytes]:
        index = self.states.get(state)
        if index is not None:
            return False, struct.pack('>I', index)
        self.states[state] = len(self.states)
        return True, _block_nbt_bytes(state)

    def write(self, pixel: Pixel) -> bytes:
        cached = self.cache.get(id(pixel))
        if cached is not None:
            return cached

        state, height, light, biome, top_height, overlays = pixel
        par = (light & 0xF) << 8 | (height & 0xFF) << 12 | (height >> 8 & 0xF) << 25
        body = []
        any_new = False

        if state[0] != GRASS_NAME:
            par |= _NOT_GRASS
            new, ref = self._state_ref(state)
            if new:
                par |= _NEW_STATE
                any_new = True
            body.append(ref)
        if top_height is not None:
            par |= _HAS_TOP
            body.append(bytes((top_height & 0xFF,)))
        if overlays:
            par |= _HAS_OVERLAY
            body.append(bytes((len(overlays),)))
            for ov in overlays:
                op = (ov.light & 0xF) << 4 | (ov.opacity & 0xF) << 11
                ref = b''
                if not ov.is_water:
                    op |= _OV_NOT_WATER
                    new, ref = self._state_ref(ov.state)
                    if new:
                        op |= _OV_NEW_STATE
                        any_new = True
                body.append(struct.pack('>I', op) + ref)
        if biome is not None:
            par |= _HAS_BIOME
            index = self.biomes.get(biome)
            if index is None:
                self.biomes[biome] = len(self.biomes)
                par |= _NEW_BIOME
                any_new = True
                body.append(_string_bytes(biome))
            else:
                body.append(struct.pack('>I', index))

        out = struct.pack('>I', par) + b''.join(body)
        if not any_new:
            self.cache[id(pixel)] = out
        return out


def serialize_region(region: Region) -> bytes:
    """Serialize to region.xaero contents, always as the current version."""
    out = [struct.pack('>BHH', 255, MAJOR, MINOR)]
    writer = _PixelWriter()
    chunks = region.chunks
    for tx, tz in sorted({pos[:2] for pos in chunks}):
        out.append(bytes((tx << 4 | tz,)))
        for cx in range(4):
            for cz in range(4):
                chunk = chunks.get((tx, tz, cx, cz))
                if chunk is None:
                    out.append(b'\xff\xff\xff\xff')
                    continue
                out.extend(map(writer.write, chunk.pixels))
                out.append(struct.pack('>BiB', chunk.interp_ver & 0xFF,
                                       chunk.cave_start, chunk.cave_depth & 0xFF))
    return b''.join(out)


def chunk_fingerprint(chunk: Chunk) -> str:
    """Short hash of what a chunk looks like, independent of file palettes."""
    writer = _PixelWriter()
    h = hashlib.blake2b(digest_size=8)
    for pixel in chunk.pixels:
        h.update(writer.write(pixel))
    return h.hexdigest()


# ── Files ─────────────────────────────────────────────────────────────────────

def read_region_zip(source) -> Region:
    """Read a region from a path or from the raw bytes of a .zip."""
    if isinstance(source, (bytes, bytearray)):
        source = io.BytesIO(source)
    try:
        with zipfile.ZipFile(source) as zf:
            info = zf.getinfo('region.xaero')
            if info.file_size > MAX_REGION_BYTES:
                raise RegionError('region is unreasonably large')
            data = zf.read(info)
    except KeyError:
        raise RegionError('zip does not contain region.xaero') from None
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as e:
        raise RegionError(f'not a valid zip file ({e})') from e
    return parse_region(data)


def region_zip_bytes(region: Region) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('region.xaero', serialize_region(region))
    return buf.getvalue()


def write_region(region: Region, path):
    """Write a region .zip. The old file stays intact if anything goes wrong."""
    path = os.fspath(path)
    tmp = path + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(region_zip_bytes(region))
    os.replace(tmp, path)


# ── Merge ─────────────────────────────────────────────────────────────────────

class MergeResult(NamedTuple):
    added: int      # chunks base did not have
    updated: int    # chunks replaced with the patch's version
    kept: int       # chunks that differ, where base's version was kept


def merge_into(base: Region, patch: Region,
               take_patch: Callable[[ChunkPos, Chunk, Chunk], bool]) -> MergeResult:
    """
    Merge patch into base. Missing chunks are always added. Where both have a
    chunk that looks different, take_patch(pos, base_chunk, patch_chunk) decides.
    """
    added = updated = kept = 0
    for pos, theirs in patch.chunks.items():
        ours = base.chunks.get(pos)
        if ours is None:
            base.chunks[pos] = theirs
            added += 1
        elif ours.pixels == theirs.pixels:
            continue
        elif take_patch(pos, ours, theirs):
            base.chunks[pos] = theirs
            updated += 1
        else:
            kept += 1
    return MergeResult(added, updated, kept)


def merge_copy(base: Region, patch: Region) -> MergeResult:
    """Patch wins wherever both have a chunk."""
    return merge_into(base, patch, lambda pos, ours, theirs: True)


def merge_copy_additive(base: Region, patch: Region) -> MergeResult:
    """Base wins wherever both have a chunk; patch only fills gaps."""
    return merge_into(base, patch, lambda pos, ours, theirs: False)


def count_chunks(region: Region) -> int:
    return len(region.chunks)


# ── Command line ──────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description="Merge two Xaero's World Map region files.")
    ap.add_argument('--base',   required=True, help='first region .zip')
    ap.add_argument('--patch',  required=True, help='second region .zip')
    ap.add_argument('--output', required=True, help='where to write the merged .zip')
    ap.add_argument('--keep-base', action='store_true',
                    help='where both files have a chunk, keep the one from --base '
                         '(default: the one from --patch)')
    args = ap.parse_args()

    try:
        base = read_region_zip(args.base)
        patch = read_region_zip(args.patch)
        print(f'Base:   {count_chunks(base)}/1024 chunks')
        print(f'Patch:  {count_chunks(patch)}/1024 chunks')
        merge = merge_copy_additive if args.keep_base else merge_copy
        result = merge(base, patch)
        write_region(base, args.output)
    except (RegionError, OSError) as e:
        sys.exit(f'Error: {e}')
    print(f'Merged: {count_chunks(base)}/1024 chunks '
          f'({result.added} added, {result.updated} replaced, {result.kept} conflicts kept from base)')


if __name__ == '__main__':
    main()
