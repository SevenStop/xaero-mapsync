"""A real server on a local port, with real clients syncing against it."""

import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import requests
import uvicorn

from helpers import REL, ROOT, blocks, region
import client
import server
from golden_store import GoldenStore

PASSWORD = "pässwörd 'n \\ stuff"
OTHER = 'DIM-1/mw$default/caves/-3/5_-6.zip'


def free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class FakeMod:
    """Speaks the companion mod's protocol and can act up on "pause"."""

    def __init__(self, on_pause=lambda: None, pause_reply=b'ok\n'):
        self.commands = []
        self.sock = socket.create_server(('localhost', 0))
        self.port = self.sock.getsockname()[1]

        def serve():
            while True:
                try:
                    conn, _ = self.sock.accept()
                except OSError:
                    return
                with conn:
                    command = conn.recv(64).decode().strip()
                    self.commands.append(command)
                    if command == 'pause':
                        on_pause()
                    conn.sendall(pause_reply if command == 'pause' else b'ok\n')
        threading.Thread(target=serve, daemon=True).start()


class EndToEnd(unittest.TestCase):
    def setUp(self):
        logging.getLogger('mapsync').setLevel(logging.CRITICAL)
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = GoldenStore(self.dir / 'golden')
        self.port = free_port()
        app = server.create_app(self.store, self.dir / 'server_backups', PASSWORD, max_upload_mb=1)
        self.uvicorn = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=self.port,
                                                     log_level='critical'))
        self.thread = threading.Thread(target=self.uvicorn.run, daemon=True)
        self.thread.start()
        while not self.uvicorn.started:
            time.sleep(0.01)
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.uvicorn.should_exit = True
        self.thread.join(10)

    def player(self, name: str, **settings) -> client.Config:
        map_dir = self.dir / name / 'map'
        (map_dir / 'null/mw$default').mkdir(parents=True, exist_ok=True)
        return client.Config(**{**dict(
            server_url=f'http://127.0.0.1:{self.port}', password=PASSWORD, player_id=name,
            map_dir=map_dir, interval_minutes=30, backup_dir=self.dir / name / 'backups',
            max_backups=3, mod_port=free_port(), manifest_timeout=10,
            state_file=self.dir / name / 'state.json'), **settings})

    _clock = time.time() - 50_000

    def explore(self, player, rel=REL, **chunks):
        """The game saves a region containing exactly these chunks."""
        path = player.map_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(region(**chunks))
        EndToEnd._clock += 10
        os.utime(path, (self._clock, self._clock))

    def seen(self, player, rel=REL):
        return blocks((player.map_dir / rel).read_bytes())

    def golden(self, rel=REL):
        return blocks(self.store.read(rel)[0])

    def assert_tidy(self, player):
        self.assertEqual(list(player.map_dir.rglob('*' + client.TMP_SUFFIX)), [])

    # ── Normal use ────────────────────────────────────────────────────────────

    def test_two_players_end_up_with_the_same_map(self):
        ann, bob = self.player('ann'), self.player('bob')
        self.explore(ann, a='stone')
        self.explore(ann, OTHER, a='lava')
        self.explore(bob, b='dirt')
        for p in (ann, bob, ann):
            client.sync(p)
        self.assertEqual(self.seen(ann), {'a': 'stone', 'b': 'dirt'})
        self.assertEqual(self.seen(bob), {'a': 'stone', 'b': 'dirt'})
        self.assertEqual(self.seen(bob, OTHER), {'a': 'lava'})
        self.assert_tidy(ann)
        # Settled: nothing is transferred any more.
        for p in (ann, bob):
            with mock.patch.object(client, '_download') as download, \
                 mock.patch.object(self.store, 'upload') as upload:
                client.sync(p)
            self.assertFalse(download.called or upload.called)

    def test_update_reaches_others_and_is_not_reverted(self):
        ann, bob = self.player('ann'), self.player('bob')
        self.explore(ann, a='grass', b='grass')
        for p in (ann, bob):
            client.sync(p)
        self.explore(ann, a='castle', b='grass')
        client.sync(ann)
        self.assertEqual(self.seen(ann)['a'], 'castle')
        self.explore(bob, a='grass', b='grass', c='sand')   # bob is behind
        client.sync(bob)
        client.sync(ann)
        for p in (ann, bob):
            self.assertEqual(self.seen(p), {'a': 'castle', 'b': 'grass', 'c': 'sand'})

    def test_overwritten_files_are_backed_up(self):
        ann, bob = self.player('ann'), self.player('bob')
        self.explore(ann, a='stone')
        client.sync(ann)
        self.explore(bob, b='dirt')
        client.sync(bob)
        [backup] = bob.backup_dir.iterdir()
        self.assertEqual(blocks((backup / REL).read_bytes()), {'b': 'dirt'})
        self.assertFalse(ann.backup_dir.exists())       # nothing of hers was changed

    def test_many_regions(self):
        ann, bob = self.player('ann'), self.player('bob')
        rels = [f'null/mw$default/{x}_{z}.zip' for x in range(-5, 5) for z in range(8)]
        for rel in rels:
            self.explore(ann, rel, a='stone')
            self.explore(bob, rel, b='dirt')
        threads = [threading.Thread(target=client.sync, args=(p,)) for p in (ann, bob)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        client.sync(ann)
        client.sync(bob)
        for rel in rels:
            self.assertEqual(self.seen(ann, rel), {'a': 'stone', 'b': 'dirt'})
            self.assertEqual((ann.map_dir / rel).read_bytes(), (bob.map_dir / rel).read_bytes())

    # ── While Minecraft is running ────────────────────────────────────────────

    def hold_lock(self, player) -> subprocess.Popen:
        lock = player.map_dir / 'null/mw$default/.lock'
        code = ('import sys\nf = open(sys.argv[1], "a+b"); f.seek(0)\n'
                'try:\n import msvcrt; msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)\n'
                'except ImportError:\n import fcntl; fcntl.lockf(f, fcntl.LOCK_EX)\n'
                'print("held", flush=True); sys.stdin.read()')
        game = subprocess.Popen([sys.executable, '-c', code, str(lock)], text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.assertEqual(game.stdout.readline().strip(), 'held')
        self.addCleanup(self.close_game, game)
        return game

    @staticmethod
    def close_game(game):
        if game.poll() is None:
            game.communicate('')

    def test_old_chunks_in_game_memory_do_not_revert_others(self):
        ann, bob = self.player('ann'), self.player('bob')
        self.explore(ann, a='grass')
        for p in (ann, bob):
            client.sync(p)
        self.explore(ann, a='castle')
        client.sync(ann)
        game = self.hold_lock(bob)
        self.assertTrue(client.map_in_use(bob.map_dir))
        client.sync(bob)                                # puts the castle on disk
        self.assertEqual(self.seen(bob), {'a': 'castle'})
        self.explore(bob, a='grass', b='sand')          # game saves from memory
        client.sync(bob)
        self.assertEqual(self.golden(), {'a': 'castle', 'b': 'sand'})
        self.close_game(game)
        self.assertFalse(client.map_in_use(bob.map_dir))
        client.sync(bob)
        # With the game closed and in sync, going back to grass counts again.
        self.explore(bob, a='grass', b='sand')
        client.sync(bob)
        self.assertEqual(self.golden(), {'a': 'grass', 'b': 'sand'})

    def test_region_saved_during_sync_is_not_lost(self):
        ann = self.player('ann')
        self.explore(ann, a='stone')
        client.sync(ann)
        bob = self.player('bob')
        mod = FakeMod(on_pause=lambda: self.explore(bob, b='dirt', c='new'))
        bob = bob._replace(mod_port=mod.port)
        self.explore(bob, b='dirt')
        client.sync(bob)
        self.assertEqual(self.seen(bob), {'b': 'dirt', 'c': 'new'})
        self.assertEqual(mod.commands, ['pause', 'reload'])
        self.assert_tidy(bob)
        client.sync(bob._replace(mod_port=free_port()))
        self.assertEqual(self.seen(bob), {'a': 'stone', 'b': 'dirt', 'c': 'new'})

    def test_mod_is_always_resumed(self):
        ann, bob = self.player('ann'), self.player('bob')
        self.explore(ann, a='stone')
        client.sync(ann)
        for reply, broken in ((b'busy\n', False), (b'', False), (b'ok\n', True)):
            mod = FakeMod(pause_reply=reply)
            shutil.rmtree(bob.map_dir / 'null/mw$default')
            (bob.map_dir / 'null/mw$default').mkdir()
            with mock.patch.object(client, '_replace', side_effect=OSError('disk full')) \
                    if broken else mock.patch.object(client, 'TMP_SUFFIX', client.TMP_SUFFIX):
                try:
                    client.sync(bob._replace(mod_port=mod.port))
                except OSError:
                    self.assertTrue(broken)
            self.assertEqual(mod.commands, ['pause', 'reload'])
            self.assert_tidy(bob)

    # ── Trouble ───────────────────────────────────────────────────────────────

    def test_failed_upload_is_not_overwritten(self):
        ann, bob = self.player('ann'), self.player('bob')
        self.explore(ann, a='stone')
        client.sync(ann)
        broken = bob.map_dir / REL
        broken.write_bytes(b'half a file')
        client.sync(bob)
        self.assertEqual(broken.read_bytes(), b'half a file')

    def test_server_gone_halfway_through_download(self):
        ann, bob = self.player('ann'), self.player('bob', parallel=1)
        for z in range(6):
            self.explore(ann, f'null/mw$default/0_{z}.zip', a='stone')
        client.sync(ann)
        real, calls = client.Server.request, []

        def flaky(self, method, path, **kw):
            calls.append(path)
            if len(calls) > 4:
                raise client.SyncError('gone')
            return real(self, method, path, **kw)
        with mock.patch.object(client.Server, 'request', flaky), self.assertRaises(client.SyncError):
            client.sync(bob)
        self.assertEqual(len(list(bob.map_dir.rglob('*.zip'))), 3)
        self.assert_tidy(bob)
        client.sync(bob)
        self.assertEqual(len(list(bob.map_dir.rglob('*.zip'))), 6)

    def test_password(self):
        ann = self.player('ann')
        self.explore(ann, a='stone')
        for wrong in ('', 'nope'):
            with self.assertRaisesRegex(client.SyncError, 'password'):
                client.sync(ann._replace(password=wrong))
            with self.assertRaisesRegex(client.SyncError, 'password'):
                client.Server(ann._replace(password=wrong)).health()
        self.assertEqual(self.store.count(), 0)
        self.assertTrue(client.Server(ann).health()['password_ok'])

    def test_hostile_requests(self):
        url = f'http://127.0.0.1:{self.port}'
        auth = {'Authorization': 'Bearer ' + client.password_token(PASSWORD)}
        secret = self.dir / '0_0.zip'
        secret.write_bytes(b'secret')

        def post(path, content=region(a='x'), headers=auth, mtime='1'):
            return requests.post(url + path, headers=headers, data={'mtime': mtime},
                                 files={'file': ('f', content)}).status_code
        for path in ('..%2F0_0.zip', '..%5C0_0.zip', 'null%2F..%2F..%2F0_0.zip',
                     str(secret).replace('\\', '%2F').replace(':', '%3A')):
            self.assertEqual(requests.get(f'{url}/download/{path}', headers=auth).status_code, 400)
            self.assertEqual(post('/upload/' + path), 400)
        self.assertEqual(secret.read_bytes(), b'secret')
        self.assertEqual(post('/upload/' + REL, headers={}), 401)
        self.assertEqual(post('/upload/' + REL, content=b'junk'), 422)
        self.assertEqual(post('/upload/' + REL, content=b'x' * 2_000_000), 413)
        self.assertEqual(post('/upload/' + REL, mtime='nan'), 400)
        for body in ({}, {'files': []}, {'files': {REL: {}}}):
            self.assertEqual(requests.post(url + '/manifest', headers=auth, json=body).status_code, 400)
        self.assertEqual(self.store.count(), 0)

    def test_client_ignores_hostile_server_paths(self):
        ann = self.player('ann')
        answer = {'upload_these': ['../../x'], 'download_these': ['../0_0.zip', 'C:/0_0.zip']}
        with mock.patch.object(client.Server, 'json', return_value=answer), \
             mock.patch.object(client, '_download') as download:
            client.sync(ann)
        download.assert_not_called()


class Settings(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_urls(self):
        for given, expected in (('example.com', 'http://example.com:8765'),
                                ('1.2.3.4:99/', 'http://1.2.3.4:99'),
                                ('https://map.example.com/', 'https://map.example.com')):
            self.assertEqual(client.normalize_url(given), expected)

    def test_parent_folder_is_refused(self):
        (self.dir / 'Multiplayer_a').mkdir()
        with self.assertRaisesRegex(client.SyncError, 'several servers'):
            client.check_map_dir(self.dir)

    def test_setup_answers_can_be_read_back(self):
        env = self.dir / 'client.env'
        maps = self.dir / "O'Brien" / 'Multiplayer_x.net'
        maps.mkdir(parents=True)
        answers = ['example.com', PASSWORD, 'Ann', str(self.dir / 'nope'), str(maps)]
        with mock.patch('builtins.input', side_effect=answers), mock.patch('builtins.print'), \
             mock.patch.object(client, 'find_map_folders', return_value=[]), \
             mock.patch.object(client, 'ENV_FILE', env), mock.patch.dict(os.environ, clear=True):
            client.setup()
            config = client.load_config()
        self.assertEqual((config.server_url, config.password, config.player_id, config.map_dir),
                         ('http://example.com:8765', PASSWORD, 'Ann', maps))

    def test_server_setup_answers_can_be_read_back(self):
        env = self.dir / 'server.env'
        with mock.patch('builtins.input', side_effect=['x', '9000', PASSWORD]), \
             mock.patch('builtins.print'), mock.patch.object(server, 'ENV_FILE', env), \
             mock.patch.dict(os.environ, clear=True):
            server.setup()
            config = server.load_config()
        self.assertEqual((config.port, config.password), (9000, PASSWORD))


if __name__ == '__main__':
    unittest.main()
