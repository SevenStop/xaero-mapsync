import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from helpers import REL, blocks, region
import client
import golden_store
from golden_store import GoldenStore, list_backups
from merge_regions import RegionError

T = time.time() - 100_000


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = GoldenStore(self.dir / 'golden')

    def up(self, data, base=None, clean=True, t=T):
        return self.store.upload(REL, data, t, base, clean)

    def golden(self):
        return blocks(self.store.read(REL)[0])


class Decisions(StoreTest):
    def test_new_chunks_are_added(self):
        self.up(region(a='stone'))
        r = self.up(region(b='dirt'))
        self.assertEqual((r.action, r.changes.added), ('merged', 1))
        self.assertEqual(self.golden(), {'a': 'stone', 'b': 'dirt'})

    def test_first_contact_never_replaces(self):
        self.up(region(a='current'))
        r = self.up(region(a='ancient', b='new'), t=T + 500)
        self.assertEqual(r.changes, (1, 0, 1))
        self.assertEqual(self.golden(), {'a': 'current', 'b': 'new'})

    def test_real_update_wins_and_needs_no_download(self):
        v1 = self.up(region(a='grass', b='x')).sha256
        mine = region(a='castle', b='x')
        r = self.up(mine, base=v1)
        self.assertEqual(self.golden(), {'a': 'castle', 'b': 'x'})
        self.assertEqual(self.store.read(REL)[0], mine)
        self.assertEqual(r.sha256, golden_store.sha256_hex(mine))

    def test_player_who_is_behind_does_not_revert_others(self):
        v1 = self.up(region(a='grass')).sha256
        self.up(region(a='castle'), base=v1)
        # Another player still has v1's chunk a, and explored b, later.
        r = self.up(region(a='grass', b='dirt'), base=v1, t=T + 999)
        self.assertEqual(self.golden(), {'a': 'castle', 'b': 'dirt'})
        self.assertEqual(r.changes, (1, 0, 1))

    def test_terrain_restored_to_an_old_look(self):
        v1 = self.up(region(a='grass')).sha256
        v2 = self.up(region(a='castle'), base=v1).sha256
        self.up(region(a='grass', b='x'), base=v2)
        self.assertEqual(self.golden(), {'a': 'grass', 'b': 'x'})

    def test_leftovers_from_game_memory_are_ignored(self):
        v1 = self.up(region(a='grass')).sha256
        v2 = self.up(region(a='castle'), base=v1).sha256
        # Downloaded v2 while playing; the game then saved its old copy over it.
        self.up(region(a='grass', b='x'), base=v2, clean=False)
        self.assertEqual(self.golden(), {'a': 'castle', 'b': 'x'})

    def test_turned_down_version_is_remembered_only_for_leftovers(self):
        v1 = self.up(region(a='current')).sha256
        self.up(region(a='mine'))                                 # first contact
        self.up(region(a='mine', b='x'), base=v1, clean=False)    # same, from memory
        self.assertEqual(self.golden()['a'], 'current')
        v = self.store.read(REL)[1]
        self.up(region(a='mine', b='x', c='y'), base=v, clean=True)  # really seen again
        self.assertEqual(self.golden()['a'], 'mine')

    def test_unseen_version_wins_even_when_not_clean(self):
        v1 = self.up(region(a='grass')).sha256
        self.up(region(a='castle'), base=v1, clean=False)
        self.assertEqual(self.golden(), {'a': 'castle'})

    def test_both_changed_newest_wins(self):
        for late, expected in ((+50, 'mine'), (-50, 'theirs')):
            with self.subTest(expected):
                shutil.rmtree(self.dir / 'golden')
                self.store = GoldenStore(self.dir / 'golden')
                v1 = self.up(region(a='grass')).sha256
                self.up(region(a='theirs'), base=v1, t=T)
                self.up(region(a='mine'), base=v1, t=T + late)
                self.assertEqual(self.golden(), {'a': expected})

    def test_both_explored_a_new_chunk(self):
        v1 = self.up(region(a='x')).sha256
        self.up(region(a='x', b='first'), base=v1, t=T)
        self.up(region(a='x', b='second'), base=v1, t=T + 5)
        self.assertEqual(self.golden()['b'], 'second')

    def test_fast_clock_cannot_win_forever(self):
        v1 = self.up(region(a='grass')).sha256
        self.up(region(a='future'), base=v1, t=time.time() + 1e9)
        self.up(region(a='now'), base=v1, t=time.time() + 1e9)
        self.assertEqual(self.golden(), {'a': 'now'})

    def test_repeats_change_nothing(self):
        one = region(a='stone')
        v1 = self.up(one).sha256
        self.up(region(a='brick'), base=v1)
        for data in (one, region(a='brick')):
            r = self.up(data)
            self.assertEqual(r.action, 'unchanged')
        self.assertEqual(self.golden(), {'a': 'brick'})

    def test_missing_chunks_are_not_deletions(self):
        v1 = self.up(region(a='x', b='y')).sha256
        self.up(region(a='z'), base=v1)
        self.assertEqual(self.golden(), {'a': 'z', 'b': 'y'})


class Storage(StoreTest):
    def test_history_survives_restart(self):
        v1 = self.up(region(a='grass')).sha256
        self.up(region(a='castle'), base=v1)
        self.store = GoldenStore(self.dir / 'golden')
        self.up(region(a='grass', b='x'), base=v1, t=T + 99)
        self.assertEqual(self.golden(), {'a': 'castle', 'b': 'x'})

    def test_garbage_is_refused_and_leaves_nothing(self):
        with self.assertRaises(RegionError):
            self.up(b'not a zip')
        self.assertEqual(self.store.count(), 0)
        self.up(region(a='x'))
        with self.assertRaises(RegionError):
            self.up(b'not a zip')
        self.assertEqual(self.golden(), {'a': 'x'})

    def test_broken_golden_file_is_replaced_and_kept_aside(self):
        path = self.dir / 'golden' / REL
        path.parent.mkdir(parents=True)
        path.write_bytes(b'broken')
        with self.assertLogs('mapsync', 'ERROR'):
            self.up(region(a='x'))
        self.assertEqual(self.golden(), {'a': 'x'})
        self.assertEqual(len(list(path.parent.glob('*.broken_*'))), 1)

    def test_rollback_to_a_backup(self):
        v1 = self.up(region(a='castle')).sha256
        backup = self.store.backup(self.dir / 'backups', 5)
        griefed = self.up(region(a='crater'), base=v1).sha256
        shutil.rmtree(self.dir / 'golden')
        shutil.copytree(backup, self.dir / 'golden')
        self.store = GoldenStore(self.dir / 'golden')
        self.assertEqual(self.golden(), {'a': 'castle'})
        # Everybody still has the crater, but it must not come back by itself.
        self.assertNotIn(griefed, self.store.manifest()[REL]['shas'])
        self.up(region(a='crater'), base=griefed, t=T + 999)
        self.assertEqual(self.golden(), {'a': 'castle'})

    def test_file_replaced_while_running_is_noticed(self):
        self.up(region(a='x'))
        new = region(a='x', b='longer')
        (self.dir / 'golden' / REL).write_bytes(new)
        self.assertEqual(self.store.manifest()[REL]['sha256'], golden_store.sha256_hex(new))

    def test_backups(self):
        backups = self.dir / 'backups'
        (backups / 'my photos').mkdir(parents=True)
        self.assertIsNone(self.store.backup(backups, 2))        # nothing to back up
        self.up(region(a='x'))
        first = self.store.backup(backups, 2)
        self.assertIsNone(self.store.backup(backups, 2))        # nothing changed
        for i in range(2):
            os.replace(first, backups / f'golden_2020010{i + 1}_000000')
            self.up(region(**{'bc'[i]: 'x'}))
            first = self.store.backup(backups, 2)
        self.assertEqual([p.name for p in list_backups(backups)], ['golden_20200102_000000', first.name])
        self.assertTrue((backups / 'my photos').exists())


class Paths(unittest.TestCase):
    GOOD = (REL, 'DIM-1/mw$default/caves/-3/-12_7.zip', 'a%b$c/mw1,2/0_0.zip', '1_1.zip')
    BAD = ('../0_0.zip', 'null/../../0_0.zip', '/0_0.zip', 'C:/x/0_0.zip', 'a\\..\\0_0.zip',
           'null//0_0.zip', './0_0.zip', 'null/evil.exe', 'null/0_0.zip/', '0_0.zip.meta',
           'null/21_29_merged.zip', 'x/cache_1/0_0.zip', 'x/458760_backup_0/0_0.zip', 'nul/0_0.zip',
           'a./0_0.zip', 'a\n/0_0.zip', '0_0.zip\n', '', None, 5, 'a/' * 300 + '0_0.zip')

    def test_client_and_server_agree(self):
        for check in (client.is_region_path, golden_store.is_region_path):
            for rel in self.GOOD:
                self.assertTrue(check(rel), rel)
            for rel in self.BAD:
                self.assertFalse(check(rel), rel)


if __name__ == '__main__':
    unittest.main()
