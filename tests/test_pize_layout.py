"""pize_layout: new arrivals stay in <year>/<month>/<video>/, undated/ or current/ (-> <year>/0/ when their year is over)."""
import datetime
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'scripts'))

import action_log  # noqa: E402
import folder_log  # noqa: E402
import library_db  # noqa: E402
import undo_last_action  # noqa: E402
from creator_scripts.pize import bot_zip_import as bz  # noqa: E402
from creator_scripts.pize import pize_layout as layout  # noqa: E402

J = os.path.join
TODAY = datetime.date(2026, 12, 15)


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

    def put(self, folder, *names, db=True, year=2026):
        d = J(self.lib, folder)
        os.makedirs(d, exist_ok=True)
        stamp = time.mktime(datetime.datetime(year, 6, 1).timetuple())
        for n in names:
            with open(J(d, n), 'wb') as fh:
                fh.write(b'x')
            os.utime(J(d, n), (stamp, stamp))
            if db and n.endswith('.mp4'):
                library_db.add_file(self.root, 't', folder=J('_pixeldrain', folder), orig_name=n, cur_name=n,
                                    state='compressed')

    def mega(self, stem, *months):
        self.ledger['mega_months'][bz.norm(stem)] = list(months)

    def zipm(self, stem, *months):
        self.ledger['months'][bz.norm(stem)] = list(months)

    def tidy(self, dry=False):
        action_log.start('t', self.base, journal='t')
        try:
            return layout.tidy(self.base, self.lib, self.root, self.ledger, dry_run=dry, today=TODAY)
        finally:
            action_log.finish()

    def names(self, *parts):
        return sorted(os.listdir(J(self.lib, *parts)))

    def test_current_video_moves_to_its_month_once_a_source_dates_it_and_the_database_follows(self):
        self.put(J('current', 'Vid'), 'Vid.mp4', 'Vid.funscript')
        self.tidy()
        self.assertTrue(os.path.isdir(J(self.lib, 'current', 'Vid')))      # nothing known yet: stays
        self.mega('Vid', '2026/6')
        r = self.tidy()
        self.assertEqual(self.names('2026', '6', 'Vid'), ['Vid.funscript', 'Vid.mp4'])
        self.assertFalse(os.path.exists(J(self.lib, 'current', 'Vid')))
        row, = library_db.find_files(self.root, cur_name='Vid.mp4')
        self.assertEqual((row['folder'], row['state']), (J('_pixeldrain', '2026', '6', 'Vid'), 'compressed'))
        self.assertEqual(r['moves'], [f'{J("current", "Vid")} -> {J("2026", "6", "Vid")}'])

    def test_the_mega_month_wins_over_the_zip_month(self):
        self.put(J('current', 'Vid'), 'Vid.mp4')
        self.zipm('Vid', '2026/9')
        self.mega('Vid', '2026/4')
        self.tidy()
        self.assertEqual(self.names('2026', '4', 'Vid'), ['Vid.mp4'])

    def test_a_video_filed_with_no_date_goes_to_undated_beside_the_year_folders(self):
        self.put(J('current', 'Free One'), 'Free One.mp4')
        self.mega('Free One', 'undated')
        self.zipm('Free One', 'undated')
        self.tidy()
        self.assertEqual(self.names('undated', 'Free One'), ['Free One.mp4'])
        self.assertEqual(self.tidy()['moves'], [])

    def test_a_dated_entry_beats_an_undated_one_for_the_same_video(self):
        self.put(J('undated', 'Both'), 'Both.mp4')
        self.mega('Both', 'undated')
        self.zipm('Both', '2026/3')
        self.tidy()
        self.assertEqual(self.names('2026', '3', 'Both'), ['Both.mp4'])

    def test_current_stays_during_its_year_and_rolls_to_month_zero_when_the_year_is_over(self):
        self.put(J('current', 'This Year'), 'This Year.mp4', year=2026)
        self.put(J('current', 'Last Year'), 'Last Year.mp4', year=2025)
        self.tidy()
        self.assertTrue(os.path.isdir(J(self.lib, 'current', 'This Year')))
        self.assertEqual(self.names('2025', '0', 'Last Year'), ['Last Year.mp4'])
        row, = library_db.find_files(self.root, cur_name='Last Year.mp4')
        self.assertEqual(row['folder'], J('_pixeldrain', '2025', '0', 'Last Year'))

    def test_a_month_zero_video_moves_to_a_real_month_if_one_is_found_later(self):
        self.put(J('2025', '0', 'Late'), 'Late.mp4')
        self.assertEqual(self.tidy()['moves'], [])
        self.mega('Late', '2025/11')
        self.tidy()
        self.assertEqual(self.names('2025', '11', 'Late'), ['Late.mp4'])

    def test_package_in_one_of_several_months_stays_put(self):
        self.put(J('2026', '10', 'Vid'), 'Vid.mp4')
        self.mega('Vid', '2026/2', '2026/10')
        self.assertEqual(self.tidy()['moves'], [])

    def test_package_in_a_month_the_sources_moved_goes_to_the_earliest_listed(self):
        self.put(J('2026', '10', 'Vid'), 'Vid.mp4')
        self.mega('Vid', '2026/11')
        self.tidy()
        self.assertEqual(self.names('2026', '11', 'Vid'), ['Vid.mp4'])

    def test_dated_or_undated_package_the_sources_no_longer_mention_is_left_alone(self):
        self.put(J('2025', '1', 'Old'), 'Old.mp4')
        self.put(J('undated', 'Free'), 'Free.mp4')
        self.assertEqual(self.tidy()['moves'], [])

    def test_folders_outside_the_layout_are_never_touched(self):
        self.put('Flat Old Folder', 'Flat Old Folder.mp4')
        self.put('Collection', 'A.mp4', 'B.mp4')
        self.mega('Flat Old Folder', '2026/4')
        self.mega('A', '2026/3')
        r = self.tidy()
        self.assertEqual((r['moves'], r['notes']), ([], []))
        self.assertTrue(os.path.isdir(J(self.lib, 'Flat Old Folder')))
        self.assertEqual(self.names('Collection'), ['A.mp4', 'B.mp4'])

    def test_manual_folder_is_never_moved(self):
        self.put(J('current', 'Mine'), 'Mine.mp4', '.manual')
        self.mega('Mine', '2026/4')
        r = self.tidy()
        self.assertTrue(os.path.isfile(J(self.lib, 'current', 'Mine', 'Mine.mp4')))
        self.assertTrue(any('.manual' in n for n in r['notes']))

    def test_taken_target_is_left_and_reported(self):
        self.put(J('current', 'Vid'), 'Vid.mp4')
        self.put(J('2026', '4', 'Vid'), 'Vid.funscript')
        self.mega('Vid', '2026/4')
        r = self.tidy()
        self.assertTrue(os.path.isfile(J(self.lib, 'current', 'Vid', 'Vid.mp4')))
        self.assertTrue(any('taken' in n for n in r['notes']))

    def test_dry_run_moves_nothing_but_says_what_it_would(self):
        self.put(J('current', 'Vid'), 'Vid.mp4')
        self.mega('Vid', '2026/4')
        r = self.tidy(dry=True)
        self.assertTrue(os.path.isdir(J(self.lib, 'current', 'Vid')))
        self.assertEqual(r['moves'], [f'{J("current", "Vid")} -> {J("2026", "4", "Vid")}'])

    def test_compressor_checkpoint_follows_the_video(self):
        self.put(J('current', 'Vid'), 'Vid.mp4')
        with library_db.db(self.root, write=True) as con:
            con.execute('CREATE TABLE av1compressor_verify_checkpoint (enc TEXT PRIMARY KEY, enc_stamp TEXT, '
                        'orig_stamp TEXT, data BLOB, updated_at TEXT)')
            con.execute("INSERT INTO av1compressor_verify_checkpoint VALUES (?, '', '', x'00', '')",
                        (J('_pixeldrain', 'current', 'Vid', 'Vid.mp4'),))
        self.mega('Vid', '2026/4')
        self.tidy()
        with library_db.db(self.root) as con:
            enc = [r[0] for r in con.execute('SELECT enc FROM av1compressor_verify_checkpoint')]
        self.assertEqual(enc, [J('_pixeldrain', '2026', '4', 'Vid', 'Vid.mp4')])

    def test_empty_layout_folders_left_by_an_undo_are_removed_but_nothing_else(self):
        os.makedirs(J(self.lib, '2026', '4', 'Gone'))
        os.makedirs(J(self.lib, 'undated'))
        os.makedirs(J(self.lib, 'Unrelated empty'))
        self.put(J('current', 'Vid'), 'Vid.mp4')
        self.tidy()
        self.assertFalse(os.path.exists(J(self.lib, '2026')))
        self.assertFalse(os.path.exists(J(self.lib, 'undated')))
        self.assertTrue(os.path.isdir(J(self.lib, 'Unrelated empty')))

    def test_undo_puts_folders_back_and_the_next_tidy_repairs_the_database(self):
        self.put(J('current', 'Vid'), 'Vid.mp4')
        self.mega('Vid', '2026/4')
        self.tidy()
        for e in reversed(action_log.read_last(self.base, journal='t')['entries']):
            undo_last_action._undo_rename(e)
        self.assertTrue(os.path.isfile(J(self.lib, 'current', 'Vid', 'Vid.mp4')))
        row, = library_db.find_files(self.root, cur_name='Vid.mp4')
        self.assertEqual(row['folder'], J('_pixeldrain', '2026', '4', 'Vid'))      # the database was not rolled back
        self.assertEqual(layout.reconcile_db(self.root, self.lib, lambda f: f.endswith('.mp4')), 1)
        row, = library_db.find_files(self.root, cur_name='Vid.mp4')
        self.assertEqual(row['folder'], J('_pixeldrain', 'current', 'Vid'))

    def test_reconcile_leaves_a_video_found_in_two_places_alone(self):
        self.put(J('current', 'X'), 'Same.mp4')
        self.put(J('current', 'Y'), 'Same.mp4', db=False)
        with library_db.db(self.root, write=True) as con:
            con.execute("UPDATE files SET folder=? WHERE cur_name='Same.mp4'", (J('_pixeldrain', 'Gone'),))
        self.assertEqual(layout.reconcile_db(self.root, self.lib, lambda f: f.endswith('.mp4')), 0)


if __name__ == '__main__':
    unittest.main()
