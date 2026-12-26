import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for folder in ('server', 'client'):
    sys.path.insert(0, str(ROOT / folder))

from merge_regions import GRASS, Chunk, Pixel, Region, read_region_zip, region_zip_bytes  # noqa: E402

REL = 'null/mw$default/0_0.zip'


def chunk(block: str, height: int = 64) -> Chunk:
    """A chunk made of one block, so tests can tell chunks apart."""
    pixel = Pixel((f'minecraft:{block}', ()), height, 15, 'minecraft:plains', None, ())
    return Chunk((pixel,) * 256, 1, 2147483647, 0)


def region(**chunks) -> bytes:
    """region(a='stone', b='dirt') -> zip bytes with those chunks."""
    r = Region()
    for name, block in chunks.items():
        r.chunks[0, 0, 0, ord(name) - ord('a')] = chunk(block)
    return region_zip_bytes(r)


def blocks(data: bytes) -> dict:
    """The inverse of region()."""
    return {chr(ord('a') + pos[3]): c.pixels[0].state[0].removeprefix('minecraft:')
            for pos, c in read_region_zip(data).chunks.items()}
