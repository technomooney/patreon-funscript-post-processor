"""mega_video_sync: only new videos are fetched, a video the library has (compressed or not) never is. Network faked."""
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'scripts'))

import action_log  # noqa: E402
from creator_scripts.pize import bot_zip_import as bz  # noqa: E402
import folder_log  # noqa: E402
import library_db  # noqa: E402
from creator_scripts.pize import mega_video_sync as mvs  # noqa: E402

LINK = 'https://mega.nz/folder/FOLDER#KEY'


def row(handle, path, size=100):
    parts = path.split('/')
    return {'handle': handle, 'parent': 'p', 'is_file': True, 'size': size, 'ts': 1, 'name': parts[-1], 'path': path}


class MegaVideoSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get('LIBRARY_TOOLS_HOME'), os.environ.get('ACTION_LOG_POINTER_PATH')
        os.environ['LIBRARY_TOOLS_HOME'] = self.tmp.name
        os.environ['ACTION_LOG_POINTER_PATH'] = os.path.join(self.tmp.name, 'pointer.json')
        self.base = os.path.join(self.tmp.name, 'Pize')
        os.makedirs(os.path.join(self.base, '_pixeldrain'))
        self.lib = os.path.join(self.base, '_pixeldrain')
        self.root = folder_log.ensure_library(self.base)
        self.ledger = bz.new_ledger()
        self.downloads = []
        self.passwords_fail = set()

    def tearDown(self):
        for k, v in zip(('LIBRARY_TOOLS_HOME', 'ACTION_LOG_POINTER_PATH'), self.old):
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    def package(self, name, files):
        d = os.path.join(self.lib, name)
        os.makedirs(d, exist_ok=True)
        for f, body in files.items():
            with open(os.path.join(d, f), 'wb') as fh:
                fh.write(body)

    def fake_download(self, url, dest):
        self.downloads.append(url)
        os.makedirs(dest, exist_ok=True)
        path = os.path.join(dest, url.rsplit('/', 1)[-1] + '.7z')
        with open(path, 'wb') as fh:
            fh.write(b'7z')
        return path

    def fake_extract(self, inner=None):
        def extract(archive, dest, key):
            if os.path.basename(archive) in self.passwords_fail or any(h in archive for h in self.passwords_fail):
                return False, None
            os.makedirs(dest, exist_ok=True)
            with open(os.path.join(dest, (inner or 'video') + '.mp4'), 'wb') as fh:
                fh.write(b'VIDEO')
            return True, 'pw'
        return extract

    def sync(self, rows, select=lambda pl: pl['candidates'], inner=None, dry=False, download=None):
        action_log.start('t', self.base, journal='t')
        try:
            return mvs.sync_videos(self.base, self.lib, self.root, LINK, self.ledger, lambda: None, 'pize', select,
                                   say=lambda *_: None, rows=rows, download=download or self.fake_download,
                                   extract=self.fake_extract(inner), dry_run=dry)
        finally:
            action_log.finish()

    def unproven_clip(self):
        # a 42 s loop clip kept for review beside its 300 s scripts
        self.package('2026/12/annie', {'annie.mp4': b'CLIP', 'annie.funscript': b'{}'})
        self.ledger['unproven'] = {os.path.join('2026', '12', 'annie'): 'annie.mp4'}
        return [row('h1', 'R/T/2026/12/annie.7z')]

    def lengths(self, video_seconds, same=False):
        import check_funscripts as cf
        import downloadContent as dc
        sim = mock.patch.object(dc, '_videos_are_similar', return_value=same)
        sim.start()
        self.addCleanup(sim.stop)
        return (mock.patch.object(cf, '_funscript_duration', return_value=300.0),
                mock.patch.object(dc, '_video_duration', return_value=video_seconds))

    def test_a_mega_copy_that_fits_the_scripts_replaces_the_video_kept_for_review(self):
        rows = self.unproven_clip()
        a, b = self.lengths(300.0)
        with a, b:
            r = self.sync(rows, inner='annie')
        folder = os.path.join(self.lib, '2026', '12', 'annie')
        with open(os.path.join(folder, 'annie.mp4'), 'rb') as fh:
            self.assertEqual(fh.read(), b'VIDEO')                                    # the Mega copy
        self.assertEqual(r['placed'], [os.path.join('2026', '12', 'annie', 'annie.mp4')])
        self.assertEqual(self.ledger['unproven'], {})
        self.assertEqual(self.ledger['mega']['h1']['status'], 'done')

    def test_a_mega_copy_that_does_not_fit_either_leaves_the_old_one_and_is_not_fetched_again(self):
        rows = self.unproven_clip()
        a, b = self.lengths(42.0)
        with a, b:
            self.sync(rows, inner='annie')
            r2 = self.sync(rows, inner='annie')
        with open(os.path.join(self.lib, '2026', '12', 'annie', 'annie.mp4'), 'rb') as fh:
            self.assertEqual(fh.read(), b'CLIP')
        self.assertEqual(self.ledger['mega']['h1']['status'], 'not_better')
        self.assertEqual((len(self.downloads), r2['plan']['candidates']), (1, []))

    def test_when_the_mega_copy_is_the_same_video_the_library_copy_stays(self):
        # user: same video (length + visual) -> the old AV1 encode is used, the new scripts are used
        rows = self.unproven_clip()
        a, b = self.lengths(300.0, same=True)
        with a, b:
            self.sync(rows, inner='annie')
        with open(os.path.join(self.lib, '2026', '12', 'annie', 'annie.mp4'), 'rb') as fh:
            self.assertEqual(fh.read(), b'CLIP')
        self.assertEqual(self.ledger['mega']['h1']['status'], 'not_better')

    def test_a_proven_video_is_still_never_fetched(self):
        self.package('2026/12/annie', {'annie.mp4': b'CLIP', 'annie.funscript': b'{}'})
        r = self.sync([row('h1', 'R/T/2026/12/annie.7z')], dry=True)
        self.assertEqual((r['plan']['candidates'], r['plan']['present']), ([], 1))

    def test_two_failed_downloads_in_a_row_stop_the_run_because_the_link_is_broken(self):
        rows = [row(f'h{i}', f'R/T/2026/3/V{i}.7z') for i in range(5)]
        r = self.sync(rows, download=lambda url, dest: None)
        self.assertEqual(len(r['failed']), mvs.MAX_FAIL_STREAK)
        self.assertIn('in a row', r['stopped'])

    def test_a_failure_between_successes_does_not_stop_the_run(self):
        rows = [row(f'h{i}', f'R/T/2026/3/V{i}.7z') for i in range(4)]
        calls = []

        def flaky(url, dest):
            calls.append(url)
            return None if len(calls) in (1, 3) else self.fake_download(url, dest)
        r = self.sync(rows, download=flaky, inner='x')
        self.assertEqual((len(r['failed']), r['stopped']), (2, None))
        self.assertEqual(len(calls), 4)

    def test_videos_the_library_has_are_never_candidates(self):
        self.package('Have', {'Have.mp4': b'av1'})                       # by name in a package
        self.package('Coll', {'Other.mp4': b'av1'})                      # inside a collection folder
        d = os.path.join(self.lib, 'Renamed')
        os.makedirs(d)
        library_db.add_file(self.root, 't', folder='_pixeldrain/Renamed', orig_name='Was Named.mp4', cur_name='Renamed.mp4',
                            state='compressed')                          # compressed + renamed since
        rows = [row('a', 'R/T/2026/1/Have.7z'), row('b', 'R/T/2026/1/Other.7z'), row('c', 'R/T/2026/1/Was Named.7z'),
                row('d', 'R/T/2026/1/Brand New.7z')]
        r = self.sync(rows, dry=True)
        self.assertEqual([c['stem'] for c in r['plan']['candidates']], ['Brand New'])
        self.assertEqual(r['plan']['present'], 3)
        self.assertEqual(self.downloads, [])

    def test_names_differing_only_by_punctuation_are_different_videos(self):
        self.package('Hoshino', {'[H] ホシノ.mp4': b'av1'})
        r = self.sync([row('a', 'R/T/2026/6/[H] ホシノ.7z'), row('b', 'R/T/2026/6/[H] ホシノ＋.7z')], dry=True)
        self.assertEqual([c['stem'] for c in r['plan']['candidates']], ['[H] ホシノ＋'])
        self.assertEqual(r['plan']['same_name'], [])

    def test_new_video_lands_beside_its_scripts_named_after_the_archive(self):
        self.package('Vid', {'Vid(medium).funscript': b'{}'})            # scripts arrived first, no video yet
        r = self.sync([row('h1', 'R/Married/2026/3/Vid.7z')], inner='some other inner name')
        self.assertEqual(r['placed'], ['Vid/Vid.mp4'])
        self.assertEqual(self.downloads, [f'https://mega.nz/folder/FOLDER#KEY/file/h1'])
        self.assertEqual(sorted(os.listdir(os.path.join(self.lib, 'Vid'))), ['Vid(medium).funscript', 'Vid.mp4'])
        files = library_db.find_files(self.root, cur_name='Vid.mp4')
        self.assertEqual((files[0]['state'], files[0]['folder']), ('downloaded', '_pixeldrain/Vid'))
        self.assertTrue(any(e['op'] == 'copy' for e in action_log.read_last(self.base, journal='t')['entries']))

    def test_a_video_with_no_package_gets_its_own_folder(self):
        r = self.sync([row('h1', 'R/Wardrobe/2026/?/changfeng (1).7z')], inner='inner video')
        self.assertEqual(r['placed'], [os.path.join('2026', '0', 'changfeng (1)', 'inner video.mp4')])

    def test_library_video_named_with_words_taken_out_is_present_not_downloaded(self):
        self.package('Iwara - Loli Dance [abc123]', {'Iwara - Loli Dance [abc123].mp4': b'av1'})
        r = self.sync([row('h1', 'R/T/2026/3/Iwara - Dance [abc123].7z')])
        self.assertEqual((self.downloads, r['plan']['present'], r['plan']['candidates']), ([], 1, []))
        self.assertEqual(self.ledger['mega']['h1']['how'], 'trimmed')
        self.assertEqual(r['plan']['trimmed'], [('Iwara - Loli Dance [abc123]/Iwara - Loli Dance [abc123].mp4',
                                                 'R/T/2026/3/Iwara - Dance [abc123].7z')])

    def test_a_different_video_with_a_similar_name_is_still_downloaded(self):
        self.package('AVersionHelpFromNeru', {'AVersionHelpFromNeru.mp4': b'x'})
        r = self.sync([row('h1', 'R/T/2026/3/BVersionHelpFromNeru2.7z')])
        self.assertEqual(len(r['plan']['candidates']), 1)
        self.assertEqual(r['plan']['unmatched_videos'], ['AVersionHelpFromNeru/AVersionHelpFromNeru.mp4'])

    def test_months_come_from_the_mega_paths_for_matched_and_new_videos(self):
        self.package('Have', {'Have.mp4': b'x'})
        self.sync([row('h1', 'R/T/2026/3/Have.7z'), row('h2', 'R/T/2026/5/New.7z')], dry=True)
        self.assertEqual(self.ledger['mega_months'], {bz.norm('Have'): ['2026/3'], bz.norm('New'): ['2026/5']})

    def test_a_new_video_of_the_undated_tier_is_filed_under_undated(self):
        r = self.sync([row('h1', 'R/free script/ALL/Free One/Free One.7z')], inner='Free One')
        self.assertEqual(r['placed'], [os.path.join('undated', 'Free One', 'Free One.mp4')])

    def test_second_run_downloads_nothing(self):
        rows = [row('h1', 'R/T/2026/3/Vid.7z')]
        self.sync(rows)
        self.downloads.clear()
        r = self.sync(rows + [row('h2', 'R/T/2026/4/New.7z')])
        self.assertEqual(self.downloads, ['https://mega.nz/folder/FOLDER#KEY/file/h2'])
        self.assertEqual(r['plan']['settled'], 1)

    def test_selection_by_tier_and_size(self):
        cands = [dict(row('a', 'R/Big/2026/1/A.7z', 600), tier='Big', stem='A'),
                 dict(row('b', 'R/Small/2026/1/B.7z', 300), tier='Small', stem='B'),
                 dict(row('c', 'R/Small/2026/1/C.7z', 300), tier='Small', stem='C')]
        self.assertEqual([c['stem'] for c in mvs.choose(cands, tiers=['Small'])], ['B', 'C'])
        self.assertEqual([c['stem'] for c in mvs.choose(cands, max_bytes=700)], ['A', 'B'][:1] + [] or ['A'])
        self.assertEqual(mvs.summarize(cands)[0], ('Big', 1, 600))

    def test_locked_archive_is_kept_and_retried_without_downloading_again(self):
        self.passwords_fail = {'h1'}
        rows = [row('h1', 'R/T/2026/3/Vid.7z')]
        r = self.sync(rows, inner='Vid')
        self.assertEqual(r['locked'], ['R/T/2026/3/Vid.7z'])
        self.assertTrue(os.path.isfile(os.path.join(self.lib, '.pending-mega', 'h1.7z')))
        self.downloads.clear()
        self.passwords_fail = set()
        r = self.sync(rows, inner='Vid')
        self.assertEqual(self.downloads, [])
        self.assertEqual(r['placed'], [os.path.join('2026', '3', 'Vid', 'Vid.mp4')])
        self.assertFalse(os.path.exists(os.path.join(self.lib, '.pending-mega')))

    def test_rate_limit_stops_the_run_and_keeps_what_finished(self):
        def dl(url, dest):
            if url.endswith('/h2'):
                raise mvs.RateLimited('slow down')
            return self.fake_download(url, dest)
        r = self.sync([row('h1', 'R/T/2026/1/A.7z'), row('h2', 'R/T/2026/1/B.7z'), row('h3', 'R/T/2026/1/C.7z')],
                      download=dl, inner='A')
        self.assertEqual(r['placed'], [os.path.join('2026', '1', 'A', 'A.mp4')])
        self.assertIn('rate limited', r['stopped'])
        self.assertEqual(self.ledger['mega']['h1']['status'], 'done')
        self.assertNotIn('h3', self.ledger['mega'])

    def test_inner_video_already_in_the_library_is_dropped_not_placed(self):
        self.package('Klee Nahida', {'Klee Nahida.mp4': b'av1 compressed'})
        r = self.sync([row('h1', 'R/T/2026/5/Iron_Final_Patreon.7z')], inner='Klee Nahida')
        self.assertEqual(r['placed'], [])
        self.assertEqual(os.listdir(os.path.join(self.lib, 'Klee Nahida')), ['Klee Nahida.mp4'])
        with open(os.path.join(self.lib, 'Klee Nahida', 'Klee Nahida.mp4'), 'rb') as fh:
            self.assertEqual(fh.read(), b'av1 compressed')
        self.assertEqual(self.ledger['mega']['h1']['status'], 'empty')

    def test_dry_run_asks_for_nothing(self):
        asked = []
        self.sync([row('h1', 'R/T/2026/1/A.7z')], select=lambda pl: asked.append(1) or [], dry=True)
        self.assertEqual((asked, self.downloads), ([], []))


if __name__ == '__main__':
    unittest.main()
