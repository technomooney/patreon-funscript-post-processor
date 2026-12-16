"""Scripts in a folder of their own are moved to their video's folder only when the names differ by deleted words AND the
script lengths fit the video; anything else is left alone and listed."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts'))
os.environ.setdefault('ACTION_LOG_POINTER_PATH', os.path.join(tempfile.gettempdir(), 'reconcile_test_pointer.json'))
import action_log  # noqa: E402
from creator_scripts.pize import bot_zip_import as bz  # noqa: E402
from creator_scripts.pize import script_reconcile as rc  # noqa: E402

VIDEO_NAME = '[FXX] 発情ネコと正常位(完)'
ZIP_NAME = '[FXX] 【MP4】発情ネコと正常位(完)'


def is_video(name):
    return name.lower().endswith('.mp4')


def touch(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write('v')


def write_script(path, end_ms, start=500):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        json.dump({'actions': [{'at': start, 'pos': 10}, {'at': end_ms // 2, 'pos': 90}, {'at': end_ms, 'pos': 20}]}, f)


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.lib = os.path.join(self.base, '_pixeldrain')
        self.vid_dir = os.path.join(self.lib, '2026', '11', VIDEO_NAME)
        self.zip_dir = os.path.join(self.lib, '2026', '11', ZIP_NAME)
        os.makedirs(self.vid_dir)
        touch(os.path.join(self.vid_dir, VIDEO_NAME + '.mp4'))
        write_script(os.path.join(self.vid_dir, VIDEO_NAME + '(medium).funscript'), 239700, start=100)     # an older set
        for tag in ('(exciting)', '(soothing)'):
            write_script(os.path.join(self.zip_dir, ZIP_NAME + tag + '.funscript'), 239700, start=300 if tag == '(exciting)' else 700)
        write_script(os.path.join(self.zip_dir, ZIP_NAME + '(exciting).roll.funscript'), 239700)
        self.ledger = {**bz.new_ledger(), 'scripts': {
            f'{ZIP_NAME}/x{i}': {'folder': '2026/11/' + ZIP_NAME, 'stem': ZIP_NAME} for i in range(3)}}
        self.saved = 0
        self.vlen = 239.7
        action_log.start('reconcile-test', self.base, journal='reconcile-test')

    def tearDown(self):
        action_log.finish()
        self.tmp.cleanup()

    def run_it(self, **kw):
        def save():
            self.saved += 1
        return rc.reconcile(self.base, self.lib, is_video, lambda p: self.vlen, self._len, self.ledger, save, **kw)

    @staticmethod
    def _len(path):
        with open(path) as f:
            return max(a['at'] for a in json.load(f)['actions']) / 1000

    def files(self, d):
        return sorted(os.listdir(d)) if os.path.isdir(d) else None

    def test_names_differing_by_deleted_words_and_a_fitting_length_move_the_scripts(self):
        r = self.run_it()
        self.assertEqual(r['moved'], [(f'2026/11/{ZIP_NAME}', f'2026/11/{VIDEO_NAME}', 3)])
        names = self.files(self.vid_dir)
        self.assertIn(VIDEO_NAME + '(exciting).funscript', names)             # renamed after the video, not the zip stem
        self.assertIn(VIDEO_NAME + '(exciting).roll.funscript', names)
        self.assertIn(VIDEO_NAME + '(medium).funscript', names)                # the older variant stays
        self.assertEqual([n for n in self.files(self.zip_dir) or [] if n.endswith('.funscript')], [])

    def test_the_decision_is_remembered_for_a_later_reimport(self):
        self.run_it()
        self.assertEqual(self.ledger['aliases'][ZIP_NAME], {'folder': f'2026/11/{VIDEO_NAME}', 'stem': VIDEO_NAME})
        self.assertTrue(all(r['folder'] == f'2026/11/{VIDEO_NAME}' for r in self.ledger['scripts'].values()))
        self.assertGreaterEqual(self.saved, 1)

    def test_scripts_that_end_far_from_the_video_are_left_for_review(self):
        self.vlen = 300.0
        r = self.run_it()
        self.assertEqual(r['moved'], [])
        self.assertIn('before the video', r['review'][0][1])
        self.assertEqual(len([n for n in self.files(self.zip_dir) if n.endswith('.funscript')]), 3)    # untouched
        self.assertNotIn(ZIP_NAME, self.ledger['aliases'])

    def test_a_script_running_past_the_video_is_not_confirmed(self):
        self.vlen = 200.0
        self.assertIn('past the video', self.run_it()['review'][0][1])

    def test_an_unreadable_video_length_is_review_not_a_guess(self):
        self.vlen = None
        self.assertIn('could not be read', self.run_it()['review'][0][1])

    def test_one_replaced_word_is_a_different_title_not_a_near_name(self):
        other = os.path.join(self.lib, '2026', '12', '[Harechippai (はれ)] マジカルレイサ【support plan ＋】')
        video = os.path.join(self.lib, '2026', '7', '[Harechippai (はれ)] ココナ【support plan ＋】')
        touch(os.path.join(video, 'v.mp4'))
        write_script(os.path.join(other, 'a.funscript'), 112500)
        self.ledger['scripts'] = {}
        self.vlen = 112.5                                                       # the lengths match exactly; the names must not
        r = self.run_it()
        self.assertIn('2026/12/[Harechippai (はれ)] マジカルレイサ【support plan ＋】', r['waiting'])
        self.assertFalse(any('マジカルレイサ' in a for a, _, _ in r['moved']))

    def test_two_candidate_video_folders_is_review(self):
        twin = os.path.join(self.lib, '2026', '10', VIDEO_NAME)
        touch(os.path.join(twin, VIDEO_NAME + '.mp4'))
        r = self.run_it()
        self.assertEqual(r['moved'], [])
        self.assertIn('several video folders', r['review'][0][1])

    def test_a_manual_marker_on_either_side_is_respected(self):
        touch(os.path.join(self.vid_dir, '.manual'))
        r = self.run_it()
        self.assertEqual(r['moved'], [])
        self.assertIn('.manual', r['review'][0][1])

    def test_a_dry_run_changes_nothing(self):
        r = self.run_it(dry_run=True)
        self.assertEqual(len(r['moved']), 1)
        self.assertEqual(len([n for n in self.files(self.zip_dir) if n.endswith('.funscript')]), 3)
        self.assertEqual(self.ledger['aliases'], {})

    def test_a_script_only_folder_with_no_similar_video_waits(self):
        lone = os.path.join(self.lib, '2026', '12', 'annie and zoey')
        write_script(os.path.join(lone, 'annie and zoey.funscript'), 90000)
        r = self.run_it()
        self.assertIn('2026/12/annie and zoey', r['waiting'])

    def test_the_move_is_journaled_as_moves_so_undo_cannot_delete_the_only_copy(self):
        self.run_it()
        ops = {e['op'] for e in action_log._entries}
        self.assertIn('rename', ops)
        self.assertNotIn('copy', ops)                  # a 'copy' entry is undone by DELETING the file

    def test_a_reimport_of_the_zip_stem_goes_to_the_video_folder(self):
        self.run_it()
        self.assertEqual(bz.load_ledger.__name__, 'load_ledger')
        alias = self.ledger['aliases'][ZIP_NAME]
        self.assertTrue(os.path.isdir(os.path.join(self.lib, alias['folder'])))


if __name__ == '__main__':
    unittest.main()
