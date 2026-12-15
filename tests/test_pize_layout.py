"""pize_layout: the library ends up in <year>/<month>/<video>/ (current/ when the zip has no month), repeatably."""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'scripts'))

import action_log  # noqa: E402
from creator_scripts.pize import bot_zip_import as bz  # noqa: E402
import folder_log  # noqa: E402
import library_db  # noqa: E402
from creator_scripts.pize import pize_layout as layout  # noqa: E402
import undo_last_action  # noqa: E402

J = os.path.join


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get('LIBRARY_TOOLS_HOME'), os.environ.get('ACTION_LOG_POINTER_PATH')
        os.environ['LIBRARY_TOOLS_HOME'] = self.tmp.name
        os.environ['ACTION_LOG_POINTER_PATH'] = os.path.join(self.tmp.name, 'pointer.json')
        self.base = os.path.join(self.tmp.name, 'Pize')
        self.lib = os.path.join(self.base, '_pixeldrain')
        os.makedirs(self.lib)
        self.root = folder_log.ensure_library(self.base)
        self.ledger = bz.new_ledger()

    def tearDown(self):
        for k, v in zip(('LIBRARY_TOOLS_HOME', 'ACTION_LOG_POINTER_PATH'), self.old):
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    def put(self, folder, *names, db=True, seconds=None, scripts=None):
        """*seconds*: the video's length in the database; *scripts*: {file name: last action time in seconds}."""
        d = J(self.lib, folder)
        os.makedirs(d, exist_ok=True)
        for n in names:
            with open(J(d, n), 'wb') as fh:
                fh.write(b'x')
            if db and n.endswith('.mp4'):
                library_db.add_file(self.root, 't', folder=J('_pixeldrain', folder), orig_name=n, cur_name=n,
                                    state='compressed', duration=seconds)
        for n, last in (scripts or {}).items():
            with open(J(d, n), 'w') as fh:
                json.dump({'actions': [{'at': 0, 'pos': 10}, {'at': int(last * 1000), 'pos': 90}]}, fh)

    def month(self, stem, *months):
        self.ledger['months'][bz.norm(stem)] = list(months)

    def tidy(self, dry=False):
        action_log.start('t', self.base, journal='t')
        try:
            return layout.tidy(self.base, self.lib, self.root, self.ledger, dry_run=dry, say=lambda *_: None)
        finally:
            action_log.finish()

    def names(self, *parts):
        return sorted(os.listdir(J(self.lib, *parts)))

    def test_the_mega_month_wins_over_the_zip_month(self):
        self.put('Vid', 'Vid.mp4')
        self.month('Vid', '2026/9')
        self.ledger['mega_months'][bz.norm('Vid')] = ['2026/4']
        self.tidy()
        self.assertEqual(self.names('2026', '4', 'Vid'), ['Vid.mp4'])

    def test_encode_and_its_scripts_are_renamed_to_the_mega_name_and_the_database_follows(self):
        old, new = 'Iwara - Loli Dance [id1]', 'Iwara - Dance [id1]'
        self.put(old, f'{old}.mp4', seconds=100, scripts={f'{old}(medium).funscript': 95, f'{old}(medium).pitch.funscript': 95})
        with library_db.db(self.root, write=True) as con:
            con.execute('CREATE TABLE av1compressor_verify_checkpoint (enc TEXT PRIMARY KEY, enc_stamp TEXT, '
                        'orig_stamp TEXT, data BLOB, updated_at TEXT)')
            con.execute("INSERT INTO av1compressor_verify_checkpoint VALUES (?, '', '', x'00', '')",
                        (J('_pixeldrain', old, f'{old}.mp4'),))
        self.ledger['names'][bz.norm(old)] = new
        self.ledger['mega_months'][bz.norm(new)] = ['2026/4']
        r = self.tidy()
        self.assertEqual(self.names('2026', '4', new), [f'{new}(medium).funscript', f'{new}(medium).pitch.funscript', f'{new}.mp4'])
        row, = library_db.find_files(self.root, cur_name=f'{new}.mp4')
        self.assertEqual((row['folder'], row['orig_name'], row['state']), (J('_pixeldrain', '2026', '4', new), f'{old}.mp4', 'compressed'))
        with library_db.db(self.root) as con:
            self.assertEqual([x[0] for x in con.execute('SELECT enc FROM av1compressor_verify_checkpoint')],
                             [J('_pixeldrain', '2026', '4', new, f'{new}.mp4')])
        self.assertEqual(len(r['renames']), 3)
        self.assertEqual(self.tidy()['moves'], [])               # settled: nothing more to do

    def test_scripts_with_other_names_in_a_one_video_folder_are_renamed_when_their_timing_fits(self):
        self.put('Vid', 'Vid.mp4', seconds=100, scripts={'old name(Moderate).funscript': 95, 'old name(Moderate).roll.funscript': 95,
                                                         'other.funscript': 900})
        self.month('Vid', '2026/4')
        r = self.tidy()
        self.assertEqual(self.names('2026', '4', 'Vid'), ['Vid(Moderate).funscript', 'Vid(Moderate).roll.funscript', 'Vid.mp4', 'other.funscript'])
        self.assertTrue(any('timing does not fit' in n for n in r['notes']))

    def test_orphan_script_left_in_a_collection_goes_with_its_video_when_name_and_timing_fit(self):
        long, short = '[dlaldn] 50 Lafei - Site Name', '[dlaldn] 50 Lafei'
        self.put('Coll', f'{long}.mp4', 'Other.mp4', seconds=100,
                 scripts={f'{short}.funscript': 98, f'{short}.pitch.funscript': 98, 'Other.funscript': 50})
        self.ledger['names'][bz.norm(long)] = short
        self.month(short, '2026/3')
        self.month('Other', '2026/5')
        self.tidy()
        self.assertEqual(self.names('2026', '3', short), [f'{short}.funscript', f'{short}.mp4', f'{short}.pitch.funscript'])
        self.assertEqual(self.names('2026', '5', 'Other'), ['Other.funscript', 'Other.mp4'])
        self.assertFalse(os.path.exists(J(self.lib, 'Coll')))

    def test_orphan_script_whose_timing_does_not_fit_stays_behind(self):
        long, short = '[dlaldn] 50 Lafei - Site Name', '[dlaldn] 50 Lafei'
        self.put('Coll', f'{long}.mp4', 'Other.mp4', seconds=100, scripts={f'{short}.funscript': 5000})
        self.ledger['names'][bz.norm(long)] = short
        self.month(short, '2026/3')
        self.month('Other', '2026/5')
        r = self.tidy()
        self.assertEqual(self.names('Coll'), [f'{short}.funscript'])
        self.assertEqual(self.names('2026', '3', short), [f'{short}.mp4'])
        self.assertTrue(any('timing does not fit' in n for n in r['notes']))

    def test_flat_single_video_folder_moves_to_its_month_database_follows(self):
        self.put('Vid', 'Vid.mp4', 'Vid(medium).funscript', '.manifest-like.txt')
        self.month('Vid', '2026/4')
        r = self.tidy()
        self.assertEqual(self.names('2026', '4', 'Vid'), ['.manifest-like.txt', 'Vid(medium).funscript', 'Vid.mp4'])
        self.assertFalse(os.path.exists(J(self.lib, 'Vid')))
        row, = library_db.find_files(self.root, cur_name='Vid.mp4')
        self.assertEqual((row['folder'], row['state']), (J('_pixeldrain', '2026', '4', 'Vid'), 'compressed'))
        self.assertEqual((r['folders'], r['videos']), (1, 1))

    def test_folder_named_differently_from_its_video_gets_the_videos_name(self):
        self.put('Some package', 'Real Name.mp4', 'Real Name.funscript')
        self.month('Real Name', '2026/4')
        self.tidy()
        self.assertEqual(self.names('2026', '4', 'Real Name'), ['Real Name.funscript', 'Real Name.mp4'])

    def test_collection_folder_is_split_one_video_at_a_time_with_its_own_scripts(self):
        self.put('Laffey2026.02', 'A.mp4', 'A(medium).funscript', 'A(medium).pitch.funscript', 'B.mp4',
                 'B.funscript', 'B(soothing).funscript')
        self.month('A', '2026/3')
        self.month('B', '2026/5')
        r = self.tidy()
        self.assertEqual(self.names('2026', '3', 'A'), ['A(medium).funscript', 'A(medium).pitch.funscript', 'A.mp4'])
        self.assertEqual(self.names('2026', '5', 'B'), ['B(soothing).funscript', 'B.funscript', 'B.mp4'])
        self.assertFalse(os.path.exists(J(self.lib, 'Laffey2026.02')))
        self.assertEqual((r['videos'], r['scripts']), (2, 4))
        a, = library_db.find_files(self.root, cur_name='A.mp4')
        self.assertEqual(a['folder'], J('_pixeldrain', '2026', '3', 'A'))

    def test_collection_keeps_what_it_cannot_place(self):
        self.put('Coll', 'A.mp4', 'B.mp4', 'notes.txt')
        self.month('A', '2026/3')
        self.month('B', '2026/5')
        self.tidy()
        self.assertEqual(self.names('Coll'), ['notes.txt'])

    def test_video_the_zip_has_no_month_for_waits_in_current(self):
        self.put('Free One', 'Free One.mp4')
        self.tidy()
        self.assertEqual(self.names('current', 'Free One'), ['Free One.mp4'])

    def test_current_video_moves_out_once_the_zip_files_it(self):
        self.put(J('current', 'Vid'), 'Vid.mp4', 'Vid.funscript')
        self.tidy()
        self.assertTrue(os.path.isdir(J(self.lib, 'current', 'Vid')))
        self.month('Vid', '2026/6')
        self.tidy()
        self.assertEqual(self.names('2026', '6', 'Vid'), ['Vid.funscript', 'Vid.mp4'])
        self.assertFalse(os.path.exists(J(self.lib, 'current', 'Vid')))

    def test_scripts_only_folder_the_zip_does_not_know_stays_where_it_is(self):
        self.put('Leftovers', 'Orphan.funscript')
        self.put('Known', 'Known.funscript')
        self.month('Known', '2026/4')
        self.tidy()
        self.assertEqual(self.names('Leftovers'), ['Orphan.funscript'])
        self.assertEqual(self.names('2026', '4', 'Known'), ['Known.funscript'])

    def test_second_run_changes_nothing(self):
        self.put('Vid', 'Vid.mp4')
        self.put('Coll', 'A.mp4', 'B.mp4')
        self.month('Vid', '2026/4')
        self.month('A', '2026/3')
        self.tidy()
        r = self.tidy()
        self.assertEqual((r['folders'], r['moves'], r['notes']), (0, [], []))

    def test_package_in_one_of_several_months_stays_put(self):
        self.put(J('2026', '10', 'Vid'), 'Vid.mp4')
        self.month('Vid', '2026/2', '2026/10')
        r = self.tidy()
        self.assertEqual(r['moves'], [])

    def test_package_in_a_month_the_zip_no_longer_lists_moves_to_the_earliest_listed(self):
        self.put(J('2026', '10', 'Vid'), 'Vid.mp4')
        self.month('Vid', '2026/11')
        self.tidy()
        self.assertEqual(self.names('2026', '11', 'Vid'), ['Vid.mp4'])

    def test_month_folder_package_the_zip_does_not_know_is_left_alone(self):
        self.put(J('2025', '1', 'Old'), 'Old.mp4')
        r = self.tidy()
        self.assertEqual(r['moves'], [])

    def test_manual_folder_is_never_moved(self):
        self.put('Mine', 'Mine.mp4', '.manual')
        self.month('Mine', '2026/4')
        r = self.tidy()
        self.assertTrue(os.path.isfile(J(self.lib, 'Mine', 'Mine.mp4')))
        self.assertTrue(any('.manual' in n for n in r['notes']))

    def test_taken_target_is_left_and_reported(self):
        self.put('Vid', 'Vid.mp4')
        self.put(J('2026', '4', 'Vid'), 'Vid.funscript')
        self.month('Vid', '2026/4')
        r = self.tidy()
        self.assertTrue(os.path.isfile(J(self.lib, 'Vid', 'Vid.mp4')))
        self.assertTrue(any('taken' in n for n in r['notes']))

    def test_dry_run_moves_nothing_but_says_what_it_would(self):
        self.put('Vid', 'Vid.mp4')
        self.month('Vid', '2026/4')
        r = self.tidy(dry=True)
        self.assertTrue(os.path.isdir(J(self.lib, 'Vid')))
        self.assertEqual(r['moves'], [f'Vid -> {J("2026", "4", "Vid")}'])

    def test_compressor_checkpoint_follows_the_video(self):
        self.put('Vid', 'Vid.mp4')
        with library_db.db(self.root, write=True) as con:
            con.execute('CREATE TABLE av1compressor_verify_checkpoint (enc TEXT PRIMARY KEY, enc_stamp TEXT, '
                        'orig_stamp TEXT, data BLOB, updated_at TEXT)')
            con.execute("INSERT INTO av1compressor_verify_checkpoint VALUES (?, '', '', x'00', '')",
                        (J('_pixeldrain', 'Vid', 'Vid.mp4'),))
        self.month('Vid', '2026/4')
        self.tidy()
        with library_db.db(self.root) as con:
            enc = [r[0] for r in con.execute('SELECT enc FROM av1compressor_verify_checkpoint')]
        self.assertEqual(enc, [J('_pixeldrain', '2026', '4', 'Vid', 'Vid.mp4')])

    def test_undo_puts_files_back_and_the_next_tidy_repairs_the_database(self):
        self.put('Vid', 'Vid.mp4')
        self.put('Coll', 'A.mp4', 'B.mp4')
        self.month('Vid', '2026/4')
        self.month('A', '2026/3')
        self.tidy()
        for e in reversed(action_log.read_last(self.base, journal='t')['entries']):
            self.assertEqual(e['op'], 'rename')
            undo_last_action._undo_rename(e)
        self.assertTrue(os.path.isfile(J(self.lib, 'Vid', 'Vid.mp4')))
        self.assertTrue(os.path.isfile(J(self.lib, 'Coll', 'A.mp4')))
        row, = library_db.find_files(self.root, cur_name='Vid.mp4')
        self.assertEqual(row['folder'], J('_pixeldrain', '2026', '4', 'Vid'))      # database was not rolled back
        self.assertEqual(layout.reconcile_db(self.root, self.lib, lambda f: f.endswith('.mp4')), 3)
        row, = library_db.find_files(self.root, cur_name='Vid.mp4')
        self.assertEqual(row['folder'], J('_pixeldrain', 'Vid'))

    def test_empty_month_folders_left_by_an_undo_are_removed_but_nothing_else(self):
        os.makedirs(J(self.lib, '2026', '4', 'Gone'))
        os.makedirs(J(self.lib, 'current'))
        os.makedirs(J(self.lib, 'Unrelated empty'))
        self.put('Vid', 'Vid.mp4')
        self.tidy()
        self.assertTrue(os.path.isfile(J(self.lib, 'current', 'Vid', 'Vid.mp4')))
        self.assertFalse(os.path.exists(J(self.lib, '2026')))
        self.assertTrue(os.path.isdir(J(self.lib, 'Unrelated empty')))

    def test_reconcile_finds_a_renamed_video_again_by_the_name_it_came_with(self):
        self.put('Old Name', 'Old Name.mp4')
        with library_db.db(self.root, write=True) as con:
            con.execute("UPDATE files SET folder=?, cur_name='New Name.mp4' WHERE cur_name='Old Name.mp4'",
                        (J('_pixeldrain', '2026', '4', 'New Name'),))
        self.assertEqual(layout.reconcile_db(self.root, self.lib, lambda f: f.endswith('.mp4')), 1)
        row, = library_db.find_files(self.root, orig_name='Old Name.mp4')
        self.assertEqual((row['folder'], row['cur_name']), (J('_pixeldrain', 'Old Name'), 'Old Name.mp4'))

    def test_reconcile_leaves_a_video_found_in_two_places_alone(self):
        self.put('X', 'Same.mp4')
        self.put('Y', 'Same.mp4', db=False)
        with library_db.db(self.root, write=True) as con:
            con.execute("UPDATE files SET folder=? WHERE cur_name='Same.mp4'", (J('_pixeldrain', 'Gone'),))
        self.assertEqual(layout.reconcile_db(self.root, self.lib, lambda f: f.endswith('.mp4')), 0)


if __name__ == '__main__':
    unittest.main()
