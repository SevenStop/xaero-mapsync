#!/usr/bin/env python3
"""
Xaero MapSync - Server

Keeps the golden copy of the map: merges what players upload and serves the
result. Settings come from server.env, next to this file.

    python server.py            run the server (asks a few questions first time)
    python server.py --setup    ask the questions again
"""

import argparse
import hashlib
import hmac
import logging
import math
import os
import secrets
import sys
import threading
from pathlib import Path
from typing import NamedTuple, Optional

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response

from golden_store import GoldenStore, is_region_path, list_backups
from merge_regions import RegionError

HERE = Path(__file__).resolve().parent
ENV_FILE = HERE / 'server.env'

log = logging.getLogger('mapsync')


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

class Config(NamedTuple):
    host: str
    port: int
    password: str
    golden_dir: Path
    backup_dir: Path
    max_backups: int
    backup_interval_hours: int
    max_upload_mb: int


def _int_setting(name: str, default: int, lowest: int) -> int:
    raw = os.getenv(name, '').strip() or str(default)
    try:
        value = int(raw)
    except ValueError:
        sys.exit(f'{name} in server.env must be a whole number, not "{raw}".')
    if value < lowest:
        sys.exit(f'{name} in server.env must be at least {lowest}.')
    return value


def load_config() -> Config:
    load_dotenv(ENV_FILE, encoding='utf-8-sig')
    # Relative folders are relative to this file, wherever it is started from.
    return Config(
        host=os.getenv('HOST', '').strip() or '0.0.0.0',
        port=_int_setting('PORT', 8765, 1),
        password=os.getenv('SYNC_PASSWORD', '').strip(),
        golden_dir=HERE / (os.getenv('GOLDEN_COPY_DIR', '').strip() or 'golden'),
        backup_dir=HERE / (os.getenv('BACKUP_DIR', '').strip() or 'golden_backups'),
        max_backups=_int_setting('MAX_BACKUPS', 10, 1),
        backup_interval_hours=_int_setting('BACKUP_INTERVAL_HOURS', 24, 0),
        max_upload_mb=_int_setting('MAX_UPLOAD_MB', 64, 1),
    )


def password_token(password: str) -> str:
    """What clients send instead of the password. Same function in client.py."""
    return hashlib.sha256(b'mapsync:' + password.encode('utf-8')).hexdigest()


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def _printable(text, limit: int = 32) -> str:
    """Names come from the network; keep them from messing up the log."""
    return ''.join(c for c in str(text)[:limit] if c.isprintable()) or 'unknown'


def create_app(store: GoldenStore, backup_dir: Path, password: str = '',
               max_upload_mb: int = 64) -> FastAPI:
    app = FastAPI(title='Xaero MapSync Server', docs_url=None, redoc_url=None, openapi_url=None)
    expected = f'Bearer {password_token(password)}'.encode()

    def authorized(request: Request) -> bool:
        given = request.headers.get('authorization', '').encode('latin-1', 'replace')
        return not password or hmac.compare_digest(given, expected)

    @app.middleware('http')
    async def guard(request: Request, call_next):
        # Runs before the body is read, so strangers cannot make us buffer it.
        if request.url.path != '/health' and not authorized(request):
            return JSONResponse({'detail': 'Wrong or missing password'}, 401)
        if request.method == 'POST':
            length = request.headers.get('content-length', '')
            if not length.isdigit():
                return JSONResponse({'detail': 'Content-Length required'}, 411)
            if int(length) > max_upload_mb * 1024 * 1024:
                return JSONResponse({'detail': f'Larger than {max_upload_mb} MB'}, 413)
        return await call_next(request)

    @app.get('/health')
    def health(request: Request):
        return {
            'status': 'ok',
            'golden_regions': store.count(),
            'backups': len(list_backups(backup_dir)),
            'password_required': bool(password),
            'password_ok': authorized(request),
        }

    @app.post('/manifest')
    def compare_manifest(payload: dict):
        """
        In:  {player_id, files: {rel_path: {sha256}}}
        Out: {upload_these, download_these}. A file in both should be uploaded
             first; the upload's answer says whether a download is still needed.
        """
        files = payload.get('files')
        if not isinstance(files, dict):
            raise HTTPException(400, 'files must be an object')
        theirs = {}
        for rel, info in files.items():
            if is_region_path(rel):
                if not isinstance(info, dict) or not isinstance(info.get('sha256'), str):
                    raise HTTPException(400, f'missing sha256 for {rel}')
                theirs[rel] = info['sha256']

        golden = store.manifest()
        upload, download = [], []
        for rel in sorted(theirs.keys() | golden.keys()):
            sha, meta = theirs.get(rel), golden.get(rel)
            if meta is None:
                upload.append(rel)
            elif sha is None:
                download.append(rel)
            elif sha == meta['sha256']:
                continue
            else:
                download.append(rel)
                # An older golden version has nothing in it we don't know about.
                if sha not in meta['shas']:
                    upload.append(rel)

        log.info('%s has %d region(s): %d to upload, %d to download',
                 _printable(payload.get('player_id', 'unknown')), len(theirs),
                 len(upload), len(download))
        return {'upload_these': upload, 'download_these': download}

    @app.post('/upload/{rel_path:path}')
    def upload_file(rel_path: str, file: UploadFile = File(...), mtime: float = Form(...),
                    base_sha256: Optional[str] = Form(None), clean: bool = Form(False),
                    player_id: str = Form('unknown')):
        if not is_region_path(rel_path):
            raise HTTPException(400, 'Not a region path')
        if not math.isfinite(mtime):
            raise HTTPException(400, 'Invalid mtime')
        try:
            result = store.upload(rel_path, file.file.read(), mtime, base_sha256, clean)
        except RegionError as e:
            log.warning('Refused %s from %s: %s', rel_path, _printable(player_id), e)
            raise HTTPException(422, str(e)) from e
        added, updated, kept = result.changes
        if result.action != 'unchanged':
            log.info('%s: %s %s (%d new, %d updated, %d older chunk(s) ignored)',
                     _printable(player_id), result.action, rel_path, added, updated, kept)
        return {'status': 'ok', 'action': result.action, 'sha256': result.sha256,
                'added': added, 'updated': updated, 'kept': kept}

    @app.get('/download/{rel_path:path}')
    def download_file(rel_path: str):
        if not is_region_path(rel_path):
            raise HTTPException(400, 'Not a region path')
        try:
            data, sha = store.read(rel_path)
        except FileNotFoundError:
            raise HTTPException(404, 'Region not found') from None
        return Response(data, media_type='application/zip', headers={'X-MapSync-SHA256': sha})

    return app


# ---------------------------------------------------------------------------
# Setup questions
# ---------------------------------------------------------------------------

def write_env(template: Path, target: Path, values: dict):
    """Fill values into the example file, keeping its explanations."""
    lines = template.read_text('utf-8').splitlines()
    for key, value in values.items():
        index = next(i for i, line in enumerate(lines) if line.startswith(f'{key}='))
        escaped = value.replace('\\', '\\\\').replace("'", "\\'")
        lines[index] = f"{key}='{escaped}'"
    target.write_text('\n'.join(lines) + '\n', 'utf-8')


def setup():
    print('\nMapSync server setup. Press Enter to accept the [suggestion].\n')
    while True:
        port = input('Port to listen on [8765]: ').strip() or '8765'
        if port.isdigit() and 0 < int(port) < 65536:
            break
        print('  Please enter a number between 1 and 65535.')
    suggestion = secrets.token_urlsafe(9)
    print("\nPlayers need a password to sync, so strangers can't touch your map.")
    password = input(f'Password [{suggestion}]: ').strip() or suggestion
    write_env(HERE / 'server.env.example', ENV_FILE, {'PORT': port, 'SYNC_PASSWORD': password})
    print(f'\nSaved to {ENV_FILE}\n')
    print('Give the other players:')
    print(f'  Server address:  http://<your public IP or domain>:{port}')
    print(f'  Password:        {password}')
    print(f'and forward TCP port {port} to this computer on your router.\n')


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def backup_now(store: GoldenStore, config: Config):
    try:
        made = store.backup(config.backup_dir, config.max_backups)
        log.info('Backup created: %s', made) if made else log.info('No changes to back up.')
    except OSError as e:
        log.error('Backup failed: %s', e)


def backup_forever(store: GoldenStore, config: Config):
    while True:
        threading.Event().wait(config.backup_interval_hours * 3600)
        backup_now(store, config)


def main():
    ap = argparse.ArgumentParser(description='Xaero MapSync server')
    ap.add_argument('--setup', action='store_true', help='(re)create server.env, then exit')
    args = ap.parse_args()

    # Output may be redirected to a file that cannot hold every character.
    sys.stdout.reconfigure(errors='replace', line_buffering=True)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format='%(asctime)s %(message)s', datefmt='%Y-%m-%d %H:%M:%S')

    if args.setup:
        return setup()
    if not ENV_FILE.exists() and sys.stdin.isatty():
        setup()

    config = load_config()
    store = GoldenStore(config.golden_dir)
    log.info('Golden copy: %s', config.golden_dir.resolve())
    log.info('Backups:     %s', config.backup_dir.resolve())
    if not config.password:
        log.warning('WARNING: SYNC_PASSWORD is not set. Anyone who can reach port %d '
                    'can read and change the map.', config.port)

    backup_now(store, config)
    log.info('Checking golden regions...')
    log.info('%d region(s) ready.', len(store.manifest()))
    if config.backup_interval_hours:
        threading.Thread(target=backup_forever, args=(store, config), daemon=True).start()

    log.info('Listening on %s:%d (Ctrl+C to stop)', config.host, config.port)
    uvicorn.run(create_app(store, config.backup_dir, config.password, config.max_upload_mb),
                host=config.host, port=config.port, log_level='warning')


if __name__ == '__main__':
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print('Stopped.')
