"""bot_zip_import: the funscript-bot zip merged into the flat per-video package library. Temp dirs only."""
import json
import os
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), 'scripts')
sys.path.insert(0, SCRIPTS)

import action_log  # noqa: E402
import bot_zip_import as bz  # noqa: E402
import extract_variant_archives as eva  # noqa: E402
from creator_scripts import pixeldrain_archives as pa  # noqa: E402

ZW = '‌'


def script(points, jitter=0):
    """A funscript body: *points* = [(at, pos)], optionally nudged the way the bot nudges its copies."""
    return json.dumps({'version': '1.0', 'inverted': False, 'range': 100,
                       'actions': [{'at': a + jitter, 'pos': min(100, p + (1 if jitter else 0))} for a, p in points]})


A = [(0, 10), (500, 90), (1000, 20), (1500, 80), (60000, 50)]
B = [(0, 10), (500, 40), (1000, 70), (1500, 30), (60000, 50)]     # clearly another script (big position changes)
C = [(0, 5), (400, 95), (900, 5), (1400, 95), (60000, 50)]


class ParseTests(unittest.TestCase):
    def test_shapes(self):
        p = bz.parse_entry(f'2026/10/Video X/({ZW}medium)/Video X.pitch.funscript')
        self.assertEqual((p['stem'], p['tag'], p['axis'], p['month']), ('Video X', f'({ZW}medium)', '.pitch', '2026/10'))
        p = bz.parse_entry('2026/6/Clip/Clip.funscript')
        self.assertEqual((p['stem'], p['tag'], p['axis']), ('Clip', '', ''))
        # the doubled folder, with full-width brackets: the tag is the folder name, brackets made plain
        p = bz.parse_entry('2026/7/Big Sis/（Moderate）/Big Sis（Moderate）/Big Sis.roll.funscript')
        self.assertEqual((p['stem'], p['tag'], p['axis']), ('Big Sis', '(Moderate)', '.roll'))
        # the free collection has no year/month
        p = bz.parse_entry('Free Thing/Free Thing.funscript')
        self.assertEqual((p['stem'], p['tag'], p['month']), ('Free Thing', '', None))
        # nipple-vibrator axes are axes, not part of the name
        self.assertEqual(bz.parse_entry('2026/1/V/V.Lnip.funscript')['axis'], '.Lnip')
        self.assertEqual(bz.parse_entry('2026/1/V/V.Rnip.funscript')['stem'], 'V')

    def test_not_funscripts(self):
        self.assertIsNone(bz.parse_entry('2026/1/V/readme.txt'))
        self.assertIsNone(bz.parse_entry('__MACOSX/2026/1/V/V.funscript'))

    def test_tag_is_the_folder_name_exactly(self):
        # nothing is mapped, merged or re-cased
        for raw in ('Stimulating', 'hight', f'{ZW}exciting', 'Soothing version'):
            p = bz.parse_entry(f'2026/1/V/({raw})/V.funscript')
            self.assertEqual(p['tag'], f'({raw})')

    def test_axis_list_matches_the_extractor(self):
        self.assertEqual(bz.AXES, eva._AXIS_SUFFIXES)

    def test_tag_key_ignores_invisible_and_case_only_for_finding(self):
        self.assertEqual(bz.tag_key(f'({ZW}Medium)'), bz.tag_key('(medium)'))
        self.assertNotEqual(bz.tag_key('(moderate)'), bz.tag_key('(medium)'))


class ToleranceTests(unittest.TestCase):
    def test_bot_jitter_is_the_same_script_but_a_real_variant_is_not(self):
        d = tempfile.mkdtemp()
        paths = {}
        for name, pts, j in (('a', A, 0), ('a2', A, 7), ('b', B, 0)):
            paths[name] = os.path.join(d, name + '.funscript')
            with open(paths[name], 'w') as fh:
                fh.write(script(pts, j))
        self.assertTrue(bz.same_script(paths['a'], paths['a2']))
        self.assertFalse(bz.same_script(paths['a'], paths['b']))


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get('LIBRARY_TOOLS_HOME'), os.environ.get('ACTION_LOG_POINTER_PATH')
        os.environ['LIBRARY_TOOLS_HOME'] = self.tmp.name
        os.environ['ACTION_LOG_POINTER_PATH'] = os.path.join(self.tmp.name, 'pointer.json')
        self.base = os.path.join(self.tmp.name, 'Pize')
        self.lib = os.path.join(self.base, '_pixeldrain')
        os.makedirs(self.lib)
        self.zip = os.path.join(self.tmp.name, 'bot.zip')
        self.ledger = bz.new_ledger()

    def tearDown(self):
        for k, v in zip(('LIBRARY_TOOLS_HOME', 'ACTION_LOG_POINTER_PATH'), self.old):
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    def make_zip(self, entries: dict):
        with zipfile.ZipFile(self.zip, 'w') as z:
            for name, body in entries.items():
                z.writestr(name, body)

    def package(self, name, files: dict):
        d = os.path.join(self.lib, name)
        os.makedirs(d, exist_ok=True)
        for f, body in files.items():
            with open(os.path.join(d, f), 'wb') as fh:
                fh.write(body if isinstance(body, bytes) else body.encode())
        return d

    def run_import(self, dry=False):
        action_log.start('t', self.base, journal='t')
        try:
            return bz.import_zip(self.base, self.lib, self.zip, self.ledger, lambda: None, pa, dry_run=dry,
                                 say=lambda *_: None)
        finally:
            action_log.finish()

    def run_import_at(self, root):
        action_log.start('t', self.base, journal='t')
        try:
            return bz.import_zip(self.base, self.lib, self.zip, self.ledger, lambda: None, pa, say=lambda *_: None,
                                 root=root)
        finally:
            action_log.finish()

    def names(self, folder):
        return sorted(os.listdir(os.path.join(self.lib, folder)))

    def test_new_video_gets_a_year_month_folder_with_tags_in_the_names(self):
        self.make_zip({
            f'2026/10/New Vid/({ZW}exciting)/New Vid.funscript': script(A),
            f'2026/10/New Vid/({ZW}exciting)/New Vid.pitch.funscript': script(C),
            f'2026/10/New Vid/({ZW}soothing)/New Vid.funscript': script(B),
        })
        r = self.run_import()
        self.assertEqual((r['new_folders'], r['added']), (1, 3))
        self.assertEqual(self.names(os.path.join('2026', '10', 'New Vid')), sorted([
            f'New Vid({ZW}exciting).funscript', f'New Vid({ZW}exciting).pitch.funscript',
            f'New Vid({ZW}soothing).funscript']))

    def test_script_goes_into_the_package_where_the_video_already_is_at_any_depth(self):
        self.package(os.path.join('2026', '3', 'Vid'), {'Vid.mp4': b'x'})
        self.make_zip({'2026/3/Vid/(medium)/Vid.funscript': script(A)})
        r = self.run_import()
        self.assertEqual((r['new_folders'], r['existing_folders'], r['added']), (0, 1, 1))
        self.assertEqual(self.names(os.path.join('2026', '3', 'Vid')), ['Vid(medium).funscript', 'Vid.mp4'])

    def test_a_script_with_no_year_waits_in_current(self):
        self.make_zip({'Free One/Free One.funscript': script(A)})
        self.run_import()
        self.assertEqual(self.names(os.path.join('current', 'Free One')), ['Free One.funscript'])

    def test_video_waiting_in_current_moves_to_its_month_when_the_zip_files_it(self):
        import library_db
        root = library_db.use_root(self.base)
        self.package(os.path.join('current', 'Vid'), {'Vid.mp4': b'av1'})
        library_db.add_file(root, 't', folder=os.path.join('_pixeldrain', 'current', 'Vid'), orig_name='Vid.mp4',
                            cur_name='Vid.mp4', state='compressed')
        self.make_zip({'2026/5/Vid/(medium)/Vid.funscript': script(A)})
        r = self.run_import_at(root)
        target = os.path.join('2026', '5', 'Vid')
        self.assertEqual(self.names(target), ['Vid(medium).funscript', 'Vid.mp4'])
        self.assertFalse(os.path.exists(os.path.join(self.lib, 'current', 'Vid')))
        self.assertEqual(r['new_folders'], 0)
        rows = library_db.find_files(root, cur_name='Vid.mp4')
        self.assertEqual([x['folder'] for x in rows], [os.path.join('_pixeldrain', target)])
        self.assertEqual(rows[0]['state'], 'compressed')

    def test_dry_run_does_not_move_anything_out_of_current(self):
        self.package(os.path.join('current', 'Vid'), {'Vid.mp4': b'x'})
        self.make_zip({'2026/5/Vid/(medium)/Vid.funscript': script(A)})
        self.run_import(dry=True)
        self.assertTrue(os.path.isdir(os.path.join(self.lib, 'current', 'Vid')))
        self.assertFalse(os.path.exists(os.path.join(self.lib, '2026')))

    def test_video_is_never_touched_and_compressed_one_stays(self):
        d = self.package('Vid', {'Vid.mp4': b'AV1 BYTES', 'Vid(medium).funscript': script(A)})
        before = os.stat(os.path.join(d, 'Vid.mp4'))
        self.make_zip({'2026/1/Vid/(medium)/Vid.funscript': script(A, 5)})
        self.run_import()
        after = os.stat(os.path.join(d, 'Vid.mp4'))
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))
        with open(os.path.join(d, 'Vid.mp4'), 'rb') as fh:
            self.assertEqual(fh.read(), b'AV1 BYTES')

    def test_same_variant_is_replaced_and_the_old_copy_goes_to_trash(self):
        self.package('Vid', {'Vid.mp4': b'x', f'Vid({ZW}medium).funscript': script(A)})
        self.make_zip({f'2026/1/Vid/({ZW}medium)/Vid.funscript': script(B)})      # a genuinely different version
        r = self.run_import()
        self.assertEqual(r['replaced'], 1)
        self.assertEqual(bz.load_actions(os.path.join(self.lib, 'Vid', f'Vid({ZW}medium).funscript')),
                         [(a, p) for a, p in B])
        trash = os.path.join(self.base, '.trash')
        found = [f for _, _, fs in os.walk(trash) for f in fs]
        self.assertEqual(len(found), 1)

    def test_identical_variants_merge_into_the_first_one(self):
        self.make_zip({
            '2026/1/Vid/(soothing)/Vid.funscript': script(A),
            '2026/1/Vid/(medium)/Vid.funscript': script(A),
            '2026/1/Vid/(exciting)/Vid.funscript': script(B),
        })
        r = self.run_import()
        self.assertEqual(self.names(os.path.join('2026', '1', 'Vid')),
                         ['Vid(exciting).funscript', 'Vid(medium).funscript'])  # soothing == medium
        self.assertTrue(any('merged into (medium)' in n for n in r['notes']))

    def test_older_copy_of_a_merged_away_variant_is_trashed_too(self):
        self.package('Vid', {'Vid(soothing).funscript': script(C)})
        self.make_zip({'2026/1/Vid/(medium)/Vid.funscript': script(A),
                       '2026/1/Vid/(soothing)/Vid.funscript': script(A, 6)})
        r = self.run_import()
        self.assertEqual(self.names('Vid'), ['Vid(medium).funscript'])
        self.assertEqual(r['merged'], 1)

    def test_old_scheme_names_are_not_mapped_onto_the_new_ones(self):
        self.package('Vid', {'Vid(Moderate).funscript': script(A)})
        self.make_zip({'2026/1/Vid/(medium)/Vid.funscript': script(B)})
        self.run_import()
        self.assertEqual(self.names('Vid'), ['Vid(Moderate).funscript', 'Vid(medium).funscript'])

    def test_untagged_scripts_become_the_matching_variant(self):
        self.package('Vid', {'Vid.mp4': b'x', 'Vid.funscript': script(A), 'Vid.Lnip.funscript': script(C)})
        self.make_zip({'2026/1/Vid/(exciting)/Vid.funscript': script(A, 6)})
        self.run_import()
        self.assertEqual(self.names('Vid'), ['Vid(exciting).Lnip.funscript', 'Vid(exciting).funscript', 'Vid.mp4'])

    def test_script_lands_beside_a_video_that_lives_in_a_collection(self):
        self.package('Big Collection', {'Alpha.mp4': b'x', 'Beta.mp4': b'y'})
        self.make_zip({'2026/1/Beta/(medium)/Beta.funscript': script(A)})
        r = self.run_import()
        self.assertEqual((r['new_folders'], r['existing_folders']), (0, 1))
        self.assertIn('Beta(medium).funscript', self.names('Big Collection'))

    def test_second_run_does_nothing_and_a_jittered_rezip_is_not_a_change(self):
        self.make_zip({'2026/1/Vid/(medium)/Vid.funscript': script(A)})
        self.run_import()
        r = self.run_import()
        self.assertEqual((r['videos'], r['unchanged']), (0, 1))
        self.make_zip({'2026/1/Vid/(medium)/Vid.funscript': script(A, 6)})      # the bot re-jittered it: new CRC
        r = self.run_import()
        self.assertEqual((r['unchanged'], r['changed']), (1, []))

    def test_only_new_entries_are_processed_later(self):
        self.make_zip({'2026/1/One/(medium)/One.funscript': script(A)})
        self.run_import()
        self.make_zip({'2026/1/One/(medium)/One.funscript': script(A), '2026/2/Two/(medium)/Two.funscript': script(B)})
        r = self.run_import()
        self.assertEqual((r['videos'], r['entries'], r['unchanged']), (1, 1, 1))

    def test_manual_folder_is_left_alone(self):
        d = self.package('Vid', {'Vid.mp4': b'x', '.manual': b''})
        self.make_zip({'2026/1/Vid/(medium)/Vid.funscript': script(A)})
        r = self.run_import()
        self.assertEqual(r['manual'], ['Vid'])
        self.assertEqual(sorted(os.listdir(d)), ['.manual', 'Vid.mp4'])

    def test_dry_run_changes_nothing(self):
        self.make_zip({'2026/1/Vid/(medium)/Vid.funscript': script(A)})
        r = self.run_import(dry=True)
        self.assertEqual((r['videos'], r['new_folders']), (1, 1))
        self.assertEqual(os.listdir(self.lib), [])
        self.assertEqual(self.ledger['scripts'], {})

    def test_everything_is_undoable(self):
        self.package('Vid', {'Vid.mp4': b'x', f'Vid({ZW}medium).funscript': script(A)})
        self.make_zip({f'2026/1/Vid/({ZW}medium)/Vid.funscript': script(B), '2026/1/New/(medium)/New.funscript': script(C)})
        self.run_import()
        j = action_log.read_last(self.base, journal='t')
        self.assertTrue({e['op'] for e in j['entries']} >= {'copy', 'soft_delete'})


if __name__ == '__main__':
    unittest.main()
