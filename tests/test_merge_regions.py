import io
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from helpers import GRASS, ROOT, Chunk, Pixel, Region, blocks, chunk, region
from merge_regions import (WATER, Overlay, RegionError, UnsupportedRegion, chunk_fingerprint,
                           merge_copy, merge_copy_additive, parse_region, read_region_zip,
                           serialize_region)


def one_chunk_region(pixels) -> Region:
    r = Region()
    r.chunks[7, 3, 2, 1] = Chunk(tuple(pixels), 1, -5, 30)
    return r


def old_file(major, minor, first_pixel: bytes, other_pixels: bytes, tail: bytes) -> bytes:
    """A one-chunk region.xaero in an older save version."""
    header = struct.pack('>BHH', 255, major, minor)
    return (header + b'\x00' + first_pixel + other_pixels * 255 + tail
            + b'\xff\xff\xff\xff' * 15)


def nbt(name: str) -> bytes:
    raw = name.encode()
    return b'\x0a\x00\x00\x08\x00\x04Name' + struct.pack('>H', len(raw)) + raw + b'\x00'


class RoundTrip(unittest.TestCase):
    def check(self, pixels):
        r = one_chunk_region(pixels)
        self.assertEqual(parse_region(serialize_region(r)).chunks, r.chunks)

    def test_every_pixel_feature(self):
        stairs = ('minecraft:oak_stairs', (('facing', 'east'), ('half', 'top')))
        ice = ('minecraft:ice', ())
        self.check([
            Pixel(GRASS, 64, 0, None, None, ()),
            Pixel(GRASS, -64, 15, 'minecraft:plains', 70, ()),
            Pixel(stairs, 319, 7, 'minecraft:plains', None, ()),
            Pixel(stairs, -1, 7, 'minecraft:desert', 0, (Overlay(WATER, True, 3, 15),)),
            Pixel(ice, 2047, 1, 'minecraft:desert', None,
                  (Overlay(ice, False, 0, 0), Overlay(WATER, True, 15, 1), Overlay(stairs, False, 2, 9))),
            Pixel(ice, -2048, 1, None, 255, ()),
        ] * 42 + [Pixel(GRASS, 0, 0, None, None, ())] * 4)

    def test_other_namespaces_survive(self):
        # Used to come out as minecraft:yellowstone and minecraft:biomesoplenty:bog
        for biome in ('terralith:yellowstone', 'biomesoplenty:bog', 'minecraft:river'):
            self.check([Pixel(('farmersde:grass_block', ()), 1, 1, biome, None, ())] * 256)

    def test_fingerprint_ignores_palettes_but_not_content(self):
        r = Region()
        r.chunks[0, 0, 0, 0], r.chunks[0, 0, 0, 1] = chunk('dirt'), chunk('stone')
        again = parse_region(serialize_region(r))
        self.assertEqual(chunk_fingerprint(again.chunks[0, 0, 0, 1]), chunk_fingerprint(chunk('stone')))
        self.assertNotEqual(chunk_fingerprint(chunk('stone')), chunk_fingerprint(chunk('stone', 65)))


class OldVersions(unittest.TestCase):
    def test_7_7_overlay_opacity(self):
        # Before 7.8 opacity is a separate int, and 1 when absent.
        base = 0x2 | 64 << 12
        opaque = struct.pack('>IBIi', base, 1, 0x8, 9)
        plain = struct.pack('>IBI', base, 1, 0)
        r = parse_region(old_file(7, 7, opaque, plain, b'\x01' + struct.pack('>iB', 5, 6)))
        c = r.chunks[0, 0, 0, 0]
        self.assertEqual([p.overlays[0].opacity for p in c.pixels[:2]], [9, 1])
        self.assertEqual(c[1:], (1, 5, 6))
        self.assertEqual(parse_region(serialize_region(r)).chunks, r.chunks)

    def test_5_4_renames_blocks_and_biomes(self):
        flags = 0x1 | 64 << 12 | 1 << 20 | 1 << 21 | 1 << 22
        biome = b'minecraft:snowy_tundra'
        first = struct.pack('>I', flags) + nbt('minecraft:grass_path') + struct.pack('>H', len(biome)) + biome
        rest = struct.pack('>III', 0x1 | 64 << 12 | 1 << 20, 0, 0)
        r = parse_region(old_file(4, 5, first, rest, b'\x01'))
        p = r.chunks[0, 0, 0, 0].pixels[255]
        self.assertEqual((p.state[0], p.biome), ('minecraft:dirt_path', 'minecraft:snowy_plains'))

    def test_unsupported_versions_are_refused(self):
        for major, minor in ((7, 9), (8, 0)):
            with self.assertRaises(UnsupportedRegion):
                parse_region(struct.pack('>BHH', 255, major, minor))
        with self.assertRaises(UnsupportedRegion):
            parse_region(b'\x00' * 100)


class BadInput(unittest.TestCase):
    def test_every_truncation_is_refused(self):
        r = one_chunk_region([Pixel(('minecraft:ice', (('a', 'b'),)), 1, 1, 'minecraft:river', 3,
                                    (Overlay(WATER, True, 3, 15),))] * 256)
        data = serialize_region(r)
        for n in [*range(6, 200), *range(200, len(data), 97), len(data) - 1]:
            with self.subTest(n), self.assertRaises(RegionError):
                parse_region(data[:n])

    def test_corrupted_bytes_never_crash(self):
        data = bytearray(serialize_region(one_chunk_region(chunk('stone').pixels)))
        for i in range(min(len(data), 400)):
            for value in (0, 0x7F, 0xFF):
                bad = data.copy()
                bad[i] = value
                try:
                    parse_region(bytes(bad))
                except RegionError:
                    pass

    def test_repeated_tile(self):
        data = serialize_region(one_chunk_region(chunk('stone').pixels))
        with self.assertRaises(RegionError):
            parse_region(data + data[5:])

    def test_bad_zips(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('other.txt', 'hi')
        good = region(a='stone')
        for bad in (b'', b'hello', buf.getvalue(), good[:-30], good[:60] + b'\x00' * 20 + good[80:]):
            with self.assertRaises(RegionError):
                read_region_zip(bad)


class Merging(unittest.TestCase):
    def test_modes(self):
        for merge, winner in ((merge_copy, 'new'), (merge_copy_additive, 'old')):
            base = read_region_zip(region(a='old', b='same'))
            result = merge(base, read_region_zip(region(a='new', b='same', c='extra')))
            self.assertEqual(base.chunks[0, 0, 0, 0].pixels[0].state[0], 'minecraft:' + winner)
            self.assertEqual(len(base.chunks), 3)
            self.assertEqual(sorted(result), [0, 1, 1])

    def test_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b, out = (Path(tmp) / n for n in ('a.zip', 'b.zip', 'out.zip'))
            a.write_bytes(region(a='old'))
            b.write_bytes(region(a='new', b='more'))
            run = [sys.executable, str(ROOT / 'merge_xaero.py'), '--base', a, '--patch', b, '--output', out]
            subprocess.run(run, check=True, capture_output=True)
            self.assertEqual(blocks(out.read_bytes()), {'a': 'new', 'b': 'more'})
            b.write_bytes(b'junk')
            failed = subprocess.run(run, capture_output=True, text=True)
            self.assertEqual(failed.returncode, 1)
            self.assertIn('Error: not a valid zip', failed.stderr)


if __name__ == '__main__':
    unittest.main()
