#!/usr/bin/env python3
"""
Xaero MapSync - Client

Keeps your Xaero's World Map folder in sync with a MapSync server. Settings
come from client.env, next to this file.

    python client.py            sync now, then keep syncing
    python client.py --once     sync once and exit
    python client.py --check    test the settings without changing anything
    python client.py --setup    answer the setup questions (again)
"""

import argparse
import hashlib
import io
import json
import logging
import os
import re
import shutil
import socket
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, NamedTuple, Optional
from urllib.parse import quote, urlsplit

import requests
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
ENV_FILE = HERE / 'client.env'
RETRY_MINUTES = 2           # after a failed sync, unless the interval is shorter
TMP_SUFFIX = '.mapsync-tmp'

log = logging.getLogger('mapsync')


class SyncError(Exception):
    """A problem the user should read about; the message says what to do."""


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

class Config(NamedTuple):
    server_url: str
    password: str
    player_id: str
    map_dir: Path
    interval_minutes: int
    backup_dir: Path
    max_backups: int
    mod_port: int
    manifest_timeout: int
    state_file: Path
    parallel: int = 4


def _int_setting(name: str, default: int, lowest: int) -> int:
    raw = os.getenv(name, '').strip() or str(default)
    try:
        value = int(raw)
    except ValueError:
        raise SyncError(f'{name} in client.env must be a whole number, not "{raw}".') from None
    if value < lowest:
        raise SyncError(f'{name} in client.env must be at least {lowest}.')
    return value


def normalize_url(url: str) -> str:
    """Accept "example.com" as well as "http://example.com:8765/"."""
    url = url.strip().rstrip('/')
    if '://' in url:
        return url
    url = 'http://' + url
    return url if urlsplit(url).port else url + ':8765'


def check_map_dir(map_dir: Path):
    """Refuse folders that would sync the wrong thing."""
    if not map_dir.is_dir():
        raise SyncError(f'Map folder not found: {map_dir}\n'
                        'Check MAP_DIR in client.env, or run: python client.py --setup')
    if any(p.is_dir() and p.name.startswith(('Multiplayer_', 'Realms_'))
           for p in map_dir.iterdir()):
        raise SyncError(f'{map_dir} contains the maps of several servers. MAP_DIR must be '
                        'the folder of one server, such as .../Multiplayer_example.net')


def load_config() -> Config:
    load_dotenv(ENV_FILE, encoding='utf-8-sig')
    url = os.getenv('SERVER_URL', '').strip()
    map_dir = os.getenv('MAP_DIR', '').strip()
    if not url or not map_dir:
        raise SyncError('SERVER_URL and MAP_DIR must be set in client.env. '
                        'The easy way: python client.py --setup')
    config = Config(
        server_url=normalize_url(url),
        password=os.getenv('SYNC_PASSWORD', '').strip(),
        player_id=os.getenv('PLAYER_ID', '').strip() or 'Player',
        map_dir=Path(map_dir).expanduser(),
        interval_minutes=_int_setting('SYNC_INTERVAL_MINUTES', 30, 1),
        backup_dir=HERE / (os.getenv('BACKUP_DIR', '').strip() or 'backups'),
        max_backups=_int_setting('MAX_BACKUPS', 20, 1),
        mod_port=_int_setting('MOD_RELOAD_PORT', 25566, 1),
        manifest_timeout=_int_setting('MANIFEST_TIMEOUT_SECONDS', 90, 1),
        state_file=HERE / (os.getenv('MANIFEST_CACHE', '').strip() or 'manifest_cache.json'),
    )
    check_map_dir(config.map_dir)
    if config.backup_dir.resolve().is_relative_to(config.map_dir.resolve()):
        raise SyncError('BACKUP_DIR must not be inside MAP_DIR.')
    return config


def password_token(password: str) -> str:
    """What we send instead of the password. Same function in server.py."""
    return hashlib.sha256(b'mapsync:' + password.encode('utf-8')).hexdigest()


# ---------------------------------------------------------------------------
# Region paths
# ---------------------------------------------------------------------------

_REGION_NAME = re.compile(r'-?\d{1,7}_-?\d{1,7}\.zip')
_BAD_CHARS = re.compile(r'[\x00-\x1f<>:"|?*\\]')
_WINDOWS_DEVICE = re.compile(r'(con|prn|aux|nul|com\d|lpt\d)(\..*)?', re.IGNORECASE)
_NOT_MAP_DATA = re.compile(r'cache(_\d+)?|\d+_backup_\d+')


def is_region_path(rel: str) -> bool:
    """
    True for relative paths like "null/mw$default/caves/3/-1_12.zip".
    Everything that could escape the map folder is refused.
    Keep in step with is_region_path in server/golden_store.py.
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


# ---------------------------------------------------------------------------
# State kept between syncs
# ---------------------------------------------------------------------------

class State:
    """
    Per region file:
      sha256, size, mtime_ns   so unchanged files are not hashed again
      base                     the server version this file is based on
      clean                    False if the game may have kept older chunks in
                               memory when that version was put in place
    """

    def __init__(self, config: Config):
        self.path = config.state_file
        # Another map or server means none of this applies.
        self.owner = {'version': 2, 'map_dir': str(config.map_dir), 'server': config.server_url}
        self.files: Dict[str, dict] = {}
        try:
            saved = json.loads(self.path.read_text('utf-8'))
            if all(saved.get(k) == v for k, v in self.owner.items()):
                self.files = saved['files']
        except (OSError, ValueError, KeyError, AttributeError):
            pass

    def save(self):
        tmp = self.path.with_name(self.path.name + '.tmp')
        try:
            tmp.write_text(json.dumps({**self.owner, 'files': self.files}), 'utf-8')
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning('Could not save %s: %s', self.path, e)

    def set_file(self, rel: str, sha256: str, st: os.stat_result):
        self.files.setdefault(rel, {'base': None, 'clean': False}).update(
            sha256=sha256, size=st.st_size, mtime_ns=st.st_mtime_ns)

    def set_base(self, rel: str, base: str, clean: bool):
        self.files[rel].update(base=base, clean=clean)


def _same_file(entry: Optional[dict], st: os.stat_result) -> bool:
    return bool(entry) and entry['size'] == st.st_size and entry['mtime_ns'] == st.st_mtime_ns


def scan_map(map_dir: Path, state: State) -> tuple:
    """
    Update state.files from disk. Returns (regions found, unreadable regions).
    """
    found, unreadable = [], set()
    for path in map_dir.rglob('*.zip'):
        rel = path.relative_to(map_dir).as_posix()
        if not is_region_path(rel):
            continue
        try:
            st = path.stat()
            if not _same_file(state.files.get(rel), st):
                state.set_file(rel, hashlib.sha256(path.read_bytes()).hexdigest(), st)
            found.append(rel)
        except FileNotFoundError:
            continue
        except OSError as e:
            log.warning('Cannot read %s, skipping it this time: %s', rel, e)
            unreadable.add(rel)
    for gone in state.files.keys() - set(found) - unreadable:
        del state.files[gone]
    return found, unreadable


# ---------------------------------------------------------------------------
# Minecraft
# ---------------------------------------------------------------------------

def map_in_use(map_dir: Path) -> bool:
    """True if Minecraft has this map open: Xaero then holds a lock on .lock."""
    for lock in map_dir.glob('*/*/.lock'):
        try:
            with open(lock, 'r+b') as f:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.lockf(f, fcntl.LOCK_UN)
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


class Mod:
    """The optional companion mod, which pauses and reloads Xaero's map."""

    def __init__(self, port: int):
        self.port = port
        self.connected = False

    def _send(self, command: str) -> bool:
        try:
            with socket.create_connection(('localhost', self.port), timeout=0.5) as s:
                self.connected = True
                s.settimeout(30)        # pausing waits for pending saves
                s.sendall((command + '\n').encode())
                reply = s.recv(64).decode(errors='replace').strip()
        except OSError as e:
            if self.connected:
                log.warning('Companion mod did not answer "%s": %s', command, e)
            return False
        if reply != 'ok':
            log.warning('Companion mod answered "%s" to "%s"', reply, command)
        return reply == 'ok'

    def pause(self) -> bool:
        return self._send('pause')

    def reload(self) -> bool:
        """Also resumes saving, so call this whenever pause() got through."""
        return self._send('reload')


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

class Server:
    def __init__(self, config: Config):
        self.config = config
        self._local = threading.local()

    def request(self, method: str, path: str, **kwargs) -> requests.Response:
        session = getattr(self._local, 'session', None)
        if session is None:
            session = self._local.session = requests.Session()
            if self.config.password:
                session.headers['Authorization'] = 'Bearer ' + password_token(self.config.password)
        kwargs.setdefault('timeout', 120)
        try:
            resp = session.request(method, self.config.server_url + path, **kwargs)
        except requests.ConnectionError:
            raise SyncError(f'Cannot reach the server at {self.config.server_url}. '
                            'Is it running, and is the address right?') from None
        except requests.Timeout:
            raise SyncError('The server took too long to answer.') from None
        except requests.RequestException as e:
            raise SyncError(f'Request failed: {e}') from None
        if resp.status_code == 401:
            raise SyncError('The server refused the password. Check SYNC_PASSWORD in client.env.')
        return resp

    def json(self, method: str, path: str, **kwargs) -> dict:
        resp = self.request(method, path, **kwargs)
        if not resp.ok:
            raise SyncError(f'Server error: {_reason(resp)}')
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise SyncError(f'{self.config.server_url} does not look like a MapSync server.')
        return data

    def health(self) -> dict:
        info = self.json('GET', '/health', timeout=10)
        if info.get('password_ok') is False:
            raise SyncError('The server needs a password. Check SYNC_PASSWORD in client.env.'
                            if not self.config.password else
                            'The server refused the password. Check SYNC_PASSWORD in client.env.')
        return info


def _reason(resp: requests.Response) -> str:
    try:
        return str(resp.json()['detail'])
    except (ValueError, KeyError, TypeError):
        return f'HTTP {resp.status_code}'


def for_each(items: List[str], work: Callable[[str], None], parallel: int, label: str) -> int:
    """
    Run work(item) for every item, a few at a time. A SyncError (server gone,
    wrong password) stops everything; other failures are logged and skipped.
    Returns how many succeeded.
    """
    done = succeeded = 0
    step = max(1, len(items) // 10)
    pool = ThreadPoolExecutor(parallel)
    try:
        futures = [(item, pool.submit(work, item)) for item in items]
        for item, future in futures:
            try:
                future.result()
                succeeded += 1
            except (OSError, ValueError) as e:
                log.warning('%s failed for %s: %s', label, item, e)
            done += 1
            if done % step == 0 and len(items) > 10:
                log.info('%s: %d/%d', label, done, len(items))
    finally:
        pool.shutdown(cancel_futures=True)
    return succeeded


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------

def sync(config: Config):
    """One full sync. Raises SyncError if it could not be completed."""
    check_map_dir(config.map_dir)
    server = Server(config)
    state = State(config)
    try:
        _sync(config, server, state)
    finally:
        state.save()


def _sync(config: Config, server: Server, state: State):
    map_dir = config.map_dir
    for leftover in map_dir.rglob('*' + TMP_SUFFIX):
        leftover.unlink(missing_ok=True)

    game_open = map_in_use(map_dir)
    found, unreadable = scan_map(map_dir, state)
    if not game_open:
        # Nothing is held in memory, so what is on disk is all there is.
        for rel in found:
            entry = state.files[rel]
            if entry['sha256'] == entry['base']:
                entry['clean'] = True

    diff = server.json('POST', '/manifest', timeout=config.manifest_timeout, json={
        'player_id': config.player_id,
        'files': {rel: {'sha256': state.files[rel]['sha256'],
                        'mtime': state.files[rel]['mtime_ns'] / 1e9} for rel in found},
    })
    known = set(found)
    to_upload = [r for r in diff.get('upload_these', []) if r in known]
    # Names from the server decide where we write, so check them.
    to_download = {r for r in diff.get('download_these', [])
                   if is_region_path(r) and r not in unreadable}

    for rel in known - set(to_upload) - to_download:
        entry = state.files[rel]
        if entry['base'] != entry['sha256']:
            state.set_base(rel, entry['sha256'], clean=not game_open)

    if not to_upload and not to_download:
        log.info('Already in sync (%d regions).', len(found))
        return

    # Upload first: a region may only be overwritten once the server has it.
    failed = set(to_upload)

    def upload(rel: str):
        path = map_dir / rel
        entry = state.files[rel]
        st = path.stat()
        content = path.read_bytes()
        sha = hashlib.sha256(content).hexdigest()
        resp = server.request(
            'POST', '/upload/' + quote(rel),
            files={'file': (path.name, content, 'application/zip')},
            data={'mtime': repr(st.st_mtime), 'player_id': config.player_id,
                  'base_sha256': entry['base'] or '', 'clean': str(entry['clean']).lower()})
        if not resp.ok:
            raise ValueError(_reason(resp))
        golden = resp.json().get('sha256')
        state.set_file(rel, sha, st)
        if golden == sha:
            state.set_base(rel, sha, clean=not game_open or entry['base'] is not None)
            to_download.discard(rel)
        else:
            to_download.add(rel)
        failed.discard(rel)

    if to_upload:
        ok = for_each(to_upload, upload, config.parallel, 'Upload')
        log.info('Uploaded %d of %d region(s).', ok, len(to_upload))

    wanted = sorted(to_download - failed)
    if wanted:
        _download(config, server, state, wanted)
    if failed:
        log.warning('%d region(s) could not be uploaded and were left alone.', len(failed))


def _download(config: Config, server: Server, state: State, wanted: List[str]):
    """Fetch everything next to its destination first, then swap it in at once."""
    map_dir = config.map_dir
    backup = config.backup_dir / datetime.now().strftime('before_sync_%Y%m%d_%H%M%S')
    staged: Dict[str, str] = {}

    def fetch(rel: str):
        resp = server.request('GET', '/download/' + quote(rel))
        if not resp.ok:
            raise ValueError(_reason(resp))
        data = resp.content
        sha = hashlib.sha256(data).hexdigest()
        if resp.headers.get('X-MapSync-SHA256', sha) != sha:
            raise ValueError('download was damaged on the way')
        _check_region_zip(data)
        path = map_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.with_name(path.name + TMP_SUFFIX).write_bytes(data)
        if path.exists():
            copy = backup / rel
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, copy)
        staged[rel] = sha

    try:
        try:
            for_each(wanted, fetch, config.parallel, 'Download')
        finally:
            if staged:      # keep what we got, even if the server went away
                _swap_in(config, state, staged)
    finally:
        for rel in wanted:
            path = map_dir / rel
            path.with_name(path.name + TMP_SUFFIX).unlink(missing_ok=True)
        prune_backups(config.backup_dir, config.max_backups)


def _swap_in(config: Config, state: State, staged: Dict[str, str]):
    mod = Mod(config.mod_port)
    paused = mod.pause()
    applied = []
    busy = 0
    try:
        game_open = map_in_use(config.map_dir)
        for rel, sha in staged.items():
            path = config.map_dir / rel
            # The game may have saved this region in the meantime. That is new
            # exploration the server has not seen, so leave it for next time.
            try:
                untouched = _same_file(state.files.get(rel), path.stat())
            except FileNotFoundError:
                untouched = rel not in state.files
            if not untouched or not _replace(path.with_name(path.name + TMP_SUFFIX), path):
                busy += 1
                continue
            state.set_file(rel, sha, path.stat())
            state.set_base(rel, sha, clean=False)
            applied.append(rel)
    finally:
        reloaded = mod.reload() if mod.connected else False

    if not game_open or (paused and reloaded):
        for rel in applied:
            state.files[rel]['clean'] = True

    log.info('Downloaded %d region(s).', len(applied))
    if busy:
        log.info('%d region(s) are in use by the game; they will follow next time.', busy)
    if game_open and applied and not (paused and reloaded):
        log.info('Minecraft is open: rejoin the server to see the new parts of the map.')


def _check_region_zip(data: bytes):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            if 'region.xaero' not in zf.namelist() or zf.testzip():
                raise ValueError('not a valid region file')
    except zipfile.BadZipFile:
        raise ValueError('not a valid region file') from None


def _replace(src: Path, dst: Path) -> bool:
    """os.replace, but patient: on Windows it fails while the game reads dst."""
    for attempt in range(5):
        try:
            os.replace(src, dst)
            return True
        except PermissionError:
            time.sleep(0.05 * (attempt + 1))
    return False


_BACKUP_NAME = re.compile(r'before_sync_\d{8}_\d{6}')


def prune_backups(backup_dir: Path, keep: int):
    """Delete our oldest backups. Folders with any other name are never touched."""
    if backup_dir.is_dir():
        ours = sorted(p for p in backup_dir.iterdir()
                      if p.is_dir() and _BACKUP_NAME.fullmatch(p.name))
        for old in ours[:-keep]:
            shutil.rmtree(old, ignore_errors=True)


# ---------------------------------------------------------------------------
# Setup questions
# ---------------------------------------------------------------------------

def find_map_folders() -> List[Path]:
    """Xaero map folders of multiplayer servers, most recently used first."""
    home = Path.home()
    data_dirs = [Path(os.environ['APPDATA'])] if os.getenv('APPDATA') else []
    data_dirs += [home / '.local/share', home / 'Library/Application Support']
    games = [home / '.minecraft']
    for data in data_dirs:
        games += [data / '.minecraft', data / 'minecraft']
        for pattern in ('PrismLauncher/instances/*/minecraft', 'PrismLauncher/instances/*/.minecraft',
                        'ModrinthApp/profiles/*', 'com.modrinth.theseus/profiles/*'):
            games += data.glob(pattern)
    games += (home / 'curseforge/minecraft/Instances').glob('*')
    found = set()
    for game in games:
        for maps in (game / 'xaero/world-map', game / 'XaeroWorldMap'):
            found.update(p for p in maps.glob('Multiplayer_*') if p.is_dir())
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def write_env(template: Path, target: Path, values: dict):
    """Fill values into the example file, keeping its explanations."""
    lines = template.read_text('utf-8').splitlines()
    for key, value in values.items():
        index = next(i for i, line in enumerate(lines) if line.startswith(f'{key}='))
        escaped = value.replace('\\', '\\\\').replace("'", "\\'")
        lines[index] = f"{key}='{escaped}'"
    target.write_text('\n'.join(lines) + '\n', 'utf-8')


def _ask(question: str) -> str:
    while True:
        answer = input(question).strip().strip('"')
        if answer:
            return answer


def _ask_map_folder() -> Path:
    folders = find_map_folders()
    if folders:
        print('\nWhich map do you want to share?')
        for i, folder in enumerate(folders, 1):
            print(f'  {i}. {folder.name.removeprefix("Multiplayer_")}   ({folder})')
        print('Type its number, or the full path of another folder.')
    else:
        print('\nNo Xaero map folders found automatically. The folder looks like')
        print('  .minecraft/xaero/world-map/Multiplayer_yourserver.net')
    while True:
        answer = _ask('Map folder: ')
        if answer.isdigit() and 0 < int(answer) <= len(folders):
            return folders[int(answer) - 1]
        try:
            check_map_dir(Path(answer).expanduser())
            return Path(answer).expanduser()
        except SyncError as e:
            print(f'  {e}')


def setup():
    print('\nMapSync setup. The person running the server can tell you the first two.\n')
    values = {
        'SERVER_URL': normalize_url(_ask('Server address (e.g. example.com:8765): ')),
        'SYNC_PASSWORD': input('Password (Enter if there is none): ').strip(),
        'PLAYER_ID': _ask('Your Minecraft name: '),
        'MAP_DIR': _ask_map_folder().as_posix(),
    }
    write_env(HERE / 'client.env.example', ENV_FILE, values)
    print(f'\nSaved to {ENV_FILE}\n')


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def check(config: Config):
    info = Server(config).health()
    regions = sum(1 for p in config.map_dir.rglob('*.zip')
                  if is_region_path(p.relative_to(config.map_dir).as_posix()))
    log.info('Server:     %s, %s regions', config.server_url, info.get('golden_regions', '?'))
    log.info('Map folder: %s, %d regions', config.map_dir, regions)
    log.info('Minecraft has this map open: %s', 'yes' if map_in_use(config.map_dir) else 'no')
    log.info('Everything looks good.')


def run_forever(config: Config):
    while True:
        minutes = config.interval_minutes
        try:
            sync(config)
        except (SyncError, OSError) as e:
            minutes = min(minutes, RETRY_MINUTES)
            log.error('Sync failed: %s', e)
        except Exception:
            log.exception('Sync failed unexpectedly; please report this')
        log.info('Next sync in %d minute(s). Press Ctrl+C to stop.', minutes)
        time.sleep(minutes * 60)


def main():
    ap = argparse.ArgumentParser(description='Xaero MapSync client')
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument('--once', action='store_true', help='sync once and exit')
    mode.add_argument('--check', action='store_true', help='test the settings, change nothing')
    mode.add_argument('--setup', action='store_true', help='(re)create client.env, then exit')
    args = ap.parse_args()

    # Output may be redirected to a file that cannot hold every character.
    sys.stdout.reconfigure(errors='replace', line_buffering=True)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format='%(asctime)s %(message)s', datefmt='%H:%M:%S')
    try:
        if args.setup or (not ENV_FILE.exists() and sys.stdin.isatty()):
            setup()
            if args.setup:
                return
        config = load_config()
        if args.check:
            check(config)
        elif args.once:
            sync(config)
        else:
            log.info('Syncing %s with %s every %d minute(s)',
                     config.map_dir, config.server_url, config.interval_minutes)
            run_forever(config)
    except SyncError as e:
        sys.exit(f'Error: {e}')
    except (KeyboardInterrupt, EOFError):
        print('Stopped.')


if __name__ == '__main__':
    main()
