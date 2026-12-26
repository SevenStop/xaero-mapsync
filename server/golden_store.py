"""
Storage for the golden copy: the shared map every player contributes to.

Each region X_Z.zip has a sidecar X_Z.zip.meta (JSON) recording:
  - the hash of the golden file, with its size and timestamp so that files
    restored or replaced by hand are noticed
  - which golden versions existed (shas), so we know what a client last had
  - which versions of each chunk were replaced or turned down

How a chunk that differs from the golden one is decided:

  1. The client never had a golden version of this region that we know of
     (new player, or the golden copy was rolled back): keep ours. We cannot
     tell whether their version is newer.
  2. The client's chunk is what they were given last time, and somebody else
     has updated it since: keep ours, the client is just behind.
  3. The client's file may contain leftovers from the game's memory
     ("clean" is false) and we have seen this exact version before: keep ours.
  4. Both sides changed the chunk since the client's last sync: newest wins.
  5. Otherwise the player really saw something new there: take theirs.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, NamedTuple, Optional, Tuple

from merge_regions import (MAJOR, MINOR, MergeResult, Region, RegionError,
                           UnsupportedRegion, chunk_fingerprint, merge_into, read_region_zip,
                           region_zip_bytes)

log = logging.getLogger('mapsync')

META_VERSION = 1
MAX_KNOWN_VERSIONS = 1000   # golden versions remembered per region
MAX_CHUNK_HISTORY = 64      # versions remembered per chunk

_REGION_NAME = re.compile(r'-?\d{1,7}_-?\d{1,7}\.zip')
_BAD_CHARS = re.compile(r'[\x00-\x1f<>:"|?*\\]')
_WINDOWS_DEVICE = re.compile(r'(con|prn|aux|nul|com\d|lpt\d)(\..*)?', re.IGNORECASE)
_NOT_MAP_DATA = re.compile(r'cache(_\d+)?|\d+_backup_\d+')
_BACKUP_NAME = re.compile(r'golden_\d{8}_\d{6}')


def is_region_path(rel: str) -> bool:
    """
    True for relative paths like "null/mw$default/caves/3/-1_12.zip".
    Everything that could escape the map folder is refused.
    Keep in step with is_region_path in client/client.py.
    """
    if not isinstance(rel, str) or len(rel) > 400 or _BAD_CHARS.search(rel):
        return False
    *folders, name = rel.split('/')
    if not _REGION_NAME.fullmatch(name):
        return False
    return all(
        part and part[-1] not in '. ' and not _WINDOWS_DEVICE.fullmatch(part)
        and not _NOT_MAP_DATA.fullmatch(part)
        for part in folders
    )


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_atomic(path: Path, data: bytes):
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'wb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class UploadResult(NamedTuple):
    action: str                 # stored | merged | unchanged
    sha256: str                 # hash of the golden file afterwards
    changes: MergeResult


class GoldenStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._meta: Dict[str, dict] = {}
        self._locks: Dict[str, threading.Lock] = {}
        self._locks_mutex = threading.Lock()

    # ── Paths and locks ───────────────────────────────────────────────────────

    def _path(self, rel: str) -> Path:
        if not is_region_path(rel):
            raise ValueError(f'not a region path: {rel!r}')
        return self.root / rel

    @staticmethod
    def _meta_path(path: Path) -> Path:
        return path.with_name(path.name + '.meta')

    def _lock(self, rel: str) -> threading.Lock:
        with self._locks_mutex:
            return self._locks.setdefault(rel, threading.Lock())

    # ── Metadata ──────────────────────────────────────────────────────────────

    @staticmethod
    def _matches(meta: dict, st: os.stat_result) -> bool:
        return meta['size'] == st.st_size and meta['mtime_ns'] == st.st_mtime_ns

    def _load_meta(self, rel: str) -> dict:
        """Metadata for an existing golden file. Call with the region lock held."""
        path = self._path(rel)
        st = path.stat()
        meta = self._meta.get(rel)
        if meta is None:
            try:
                loaded = json.loads(self._meta_path(path).read_text('utf-8'))
                if loaded['v'] == META_VERSION and isinstance(loaded['chunks'], dict):
                    meta = loaded
            except (OSError, ValueError, KeyError, TypeError):
                pass
        if meta is None or not self._matches(meta, st):
            # New to us, or replaced from outside (e.g. a restored backup).
            sha = sha256_hex(path.read_bytes())
            meta = {'v': META_VERSION, 'sha256': sha, 'seq': 1, 'shas': {sha: 1}, 'chunks': {}}
            self._save_meta(rel, meta)
        self._meta[rel] = meta
        return meta

    def _save_meta(self, rel: str, meta: dict):
        path = self._path(rel)
        st = path.stat()
        meta['size'], meta['mtime_ns'] = st.st_size, st.st_mtime_ns
        _write_atomic(self._meta_path(path), json.dumps(meta, separators=(',', ':')).encode())
        self._meta[rel] = meta

    # ── Reading ───────────────────────────────────────────────────────────────

    def _scan(self) -> Iterator[Tuple[str, os.stat_result]]:
        stack = [(self.root, '')]
        while stack:
            folder, prefix = stack.pop()
            with os.scandir(folder) as entries:
                for e in entries:
                    if e.is_dir(follow_symlinks=False):
                        stack.append((e.path, f'{prefix}{e.name}/'))
                    elif is_region_path(prefix + e.name):
                        yield prefix + e.name, e.stat()

    def count(self) -> int:
        return sum(1 for _ in self._scan())

    def manifest(self) -> Dict[str, dict]:
        """{rel_path: metadata} for every golden region."""
        out = {}
        for rel, st in self._scan():
            meta = self._meta.get(rel)
            if meta is None or not self._matches(meta, st):
                with self._lock(rel):
                    try:
                        meta = self._load_meta(rel)
                    except FileNotFoundError:
                        continue
            out[rel] = meta
        return out

    def read(self, rel: str) -> Tuple[bytes, str]:
        """(contents, sha256). Raises FileNotFoundError."""
        path = self._path(rel)
        if not path.is_file():
            raise FileNotFoundError(rel)
        with self._lock(rel):
            return path.read_bytes(), self._load_meta(rel)['sha256']

    # ── Uploads ───────────────────────────────────────────────────────────────

    def upload(self, rel: str, content: bytes, mtime: float,
               base_sha256: Optional[str] = None, clean: bool = False) -> UploadResult:
        """
        Merge a player's region into the golden copy.

        mtime        when the player's file was last written
        base_sha256  the golden version the player's file is based on, if any
        clean        the player's file cannot contain chunks that the game kept
                     in memory from before that version was downloaded
        """
        path = self._path(rel)
        sha = sha256_hex(content)
        mtime = min(mtime, time.time())     # a fast clock must not win forever

        with self._lock(rel):
            if path.exists():
                meta = self._load_meta(rel)
                if sha in meta['shas']:
                    return UploadResult('unchanged', meta['sha256'], MergeResult(0, 0, 0))

        patch = read_region_zip(content)    # slow, so outside the lock
        if not patch.chunks:
            raise RegionError('region has no explored chunks')

        with self._lock(rel):
            if not path.exists():
                return self._store_new(rel, path, content, sha, patch)
            meta = self._load_meta(rel)
            try:
                golden = read_region_zip(path.read_bytes())
            except UnsupportedRegion:
                raise
            except RegionError as e:
                # Move it out of the way rather than refusing this region forever.
                broken = path.with_name(f'{path.name}.broken_{int(time.time())}')
                log.error('Golden %s is unreadable (%s); moved to %s', rel, e, broken.name)
                os.replace(path, broken)
                return self._store_new(rel, path, content, sha, patch)
            return self._merge(rel, path, content, sha, patch, golden, meta,
                               mtime, base_sha256, clean)

    def _store_new(self, rel: str, path: Path, content: bytes, sha: str,
                   patch: Region) -> UploadResult:
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(path, content)
        self._save_meta(rel, {'v': META_VERSION, 'sha256': sha, 'seq': 1,
                              'shas': {sha: 1}, 'chunks': {}})
        return UploadResult('stored', sha, MergeResult(len(patch.chunks), 0, 0))

    def _merge(self, rel, path, content, sha, patch, golden, meta,
               mtime, base_sha256, clean) -> UploadResult:
        base_seq = meta['shas'].get(base_sha256) if base_sha256 else None
        new_seq = meta['seq'] + 1
        # Work on a copy so a failed write leaves the in-memory state intact.
        chunks = json.loads(json.dumps(meta['chunks']))
        before = set(golden.chunks)
        learned = False

        def entry(pos) -> dict:
            tx, tz, cx, cz = pos
            key = f'{tx * 4 + cx},{tz * 4 + cz}'
            # hist: [fingerprint, seq it was replaced at]; no: versions turned down
            # seq, t: when the current version arrived
            return chunks.setdefault(key, {'hist': [], 'no': [], 'seq': 0, 't': 0})

        def take_theirs(pos, ours, theirs) -> bool:
            info = entry(pos)
            fp = chunk_fingerprint(theirs)

            def turn_down() -> bool:
                nonlocal learned
                if fp not in info['no']:
                    info['no'] = (info['no'] + [fp])[-MAX_CHUNK_HISTORY:]
                    learned = True
                return False

            if base_seq is None:
                return turn_down()
            changed_since = info['seq'] > base_seq
            if changed_since:
                at_base = next(old for old, seq in info['hist'] if seq > base_seq)
                if fp == at_base:
                    return False
            if not clean and (fp in info['no'] or any(fp == old for old, _ in info['hist'])):
                return False
            if changed_since and mtime <= info['t']:
                return turn_down()

            info['hist'] = (info['hist'] + [[chunk_fingerprint(ours), new_seq]])[-MAX_CHUNK_HISTORY:]
            info['seq'], info['t'] = new_seq, mtime
            return True

        result = merge_into(golden, patch, take_theirs)
        # Chunks nobody had before: remember that older versions lacked them.
        for pos in golden.chunks.keys() - before:
            info = entry(pos)
            info['hist'].append(['', new_seq])
            info['seq'], info['t'] = new_seq, mtime

        if not result.added and not result.updated:
            if learned:
                self._save_meta(rel, {**meta, 'chunks': chunks})
            return UploadResult('unchanged', meta['sha256'], result)

        # If the player's file already holds everything, keep it byte for byte:
        # then they have nothing to download.
        same_format = (patch.major, patch.minor) == (MAJOR, MINOR)
        if result.kept == 0 and len(patch.chunks) == len(golden.chunks) and same_format:
            data, new_sha = content, sha
        else:
            data = region_zip_bytes(golden)
            new_sha = sha256_hex(data)

        shas = {**meta['shas'], new_sha: new_seq}
        if len(shas) > MAX_KNOWN_VERSIONS:
            shas = dict(sorted(shas.items(), key=lambda kv: kv[1])[-MAX_KNOWN_VERSIONS:])
        _write_atomic(path, data)
        self._save_meta(rel, {'v': META_VERSION, 'sha256': new_sha, 'seq': new_seq,
                              'shas': shas, 'chunks': chunks})
        return UploadResult('merged', new_sha, result)

    # ── Backups ───────────────────────────────────────────────────────────────

    def backup(self, backup_dir: Path, keep: int) -> Optional[Path]:
        """
        Copy the golden copy to backup_dir/golden_<time> and delete the oldest
        backups beyond `keep`. Does nothing if nothing changed since the last one.
        """
        backup_dir = Path(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        for leftover in backup_dir.glob('golden_*.partial'):
            shutil.rmtree(leftover)         # an interrupted backup
        existing = list_backups(backup_dir)
        current = {rel: (st.st_size, st.st_mtime_ns) for rel, st in self._scan()}
        if not current:
            return None
        if existing:
            last = {rel: (st.st_size, st.st_mtime_ns)
                    for rel, st in GoldenStore(existing[-1])._scan()}
            if last == current:
                return None

        target = backup_dir / datetime.now().strftime('golden_%Y%m%d_%H%M%S')
        partial = target.with_name(target.name + '.partial')
        for rel in current:
            src = self._path(rel)
            dst = partial / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            with self._lock(rel):
                shutil.copy2(src, dst)
                if self._meta_path(src).exists():
                    shutil.copy2(self._meta_path(src), self._meta_path(dst))
        os.replace(partial, target)

        for old in list_backups(backup_dir)[:-keep]:
            shutil.rmtree(old)
            log.info('Deleted old backup %s', old.name)
        return target


def list_backups(backup_dir: Path) -> list:
    """Our own backups only, oldest first. Other folders are never touched."""
    if not Path(backup_dir).is_dir():
        return []
    return sorted((p for p in Path(backup_dir).iterdir()
                   if p.is_dir() and _BACKUP_NAME.fullmatch(p.name)),
                  key=lambda p: p.name)
