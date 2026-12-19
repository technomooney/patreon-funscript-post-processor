"""Mega sync: a file you own -- above all an AV1 encode of it -- is never fetched or replaced. Network and mega-get are faked."""
import base64
import json
import os
import struct
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'scripts'))

import folder_log  # noqa: E402
import library_db  # noqa: E402
import mega_public  # noqa: E402
import mega_sync as ms  # noqa: E402
from Cryptodome.Cipher import AES  # noqa: E402

FOLDER = 'https://mega.nz/folder/ABCDEFGH#' + base64.urlsafe_b64encode(bytes(range(16))).decode().rstrip('=')


def remote(h, name, size=1000, subdir=''):
    return {'id': h, 'name': name, 'size': size, 'subdir': subdir, 'path': name, 'url': f'{FOLDER}/file/{h}', 'source_url': FOLDER}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env = os.environ.get('LIBRARY_TOOLS_HOME')
        os.environ['LIBRARY_TOOLS_HOME'] = os.path.join(self._tmp.name, 'home')
        self.lib = library_db.use_root(os.path.join(os.path.realpath(self._tmp.name), 'lib'))
        self.base = os.path.join(self.lib, 'creator')
        os.makedirs(self.base)
        self.remotes = []
        self.src = [{'url': FOLDER, 'dest': 'repo'}]
        self.dest = os.path.join(self.base, 'repo')
        self.downloaded = []

    def tearDown(self):
        if self._env is None:
            os.environ.pop('LIBRARY_TOOLS_HOME', None)
        else:
            os.environ['LIBRARY_TOOLS_HOME'] = self._env
        self._tmp.cleanup()

    def plan(self):
        return ms.plan(self.lib, self.base, self.src, lister=lambda url: list(self.remotes))

    def fake_download(self, r, dest_dir, base):
        self.downloaded.append(r['id'])
        os.makedirs(dest_dir, exist_ok=True)
        path = os.path.join(dest_dir, r['name'])
        with open(path, 'wb') as f:
            f.write(b'x' * r['size'])
        return path, 'ok'

    def put(self, rel, size):
        p = os.path.join(self.dest, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'wb') as f:
            f.write(b'y' * size)
        return p


class ClassifyTests(Base):
    def verdicts(self):
        return {i['remote']['id']: i['verdict'] for i in self.plan()}

    def test_unknown_file_is_new(self):
        self.remotes = [remote('A', 'a.mp4')]
        self.assertEqual(self.verdicts(), {'A': ms.NEW})

    def test_same_name_and_size_on_disk_is_have(self):
        self.put('a.mp4', 1000)
        self.remotes = [remote('A', 'a.mp4')]
        self.assertEqual(self.verdicts(), {'A': ms.HAVE})

    def test_av1_encode_recorded_in_the_library_db_is_have_even_though_it_is_smaller(self):
        self.put('a.mp4', 300)          # the encode kept the name, a third of the size
        library_db.add_file(self.lib, 'test', folder='creator/repo', orig_name='a.mp4', cur_name='a.mp4',
                            orig_size=1000, cur_size=300, state='compressed')
        self.remotes = [remote('A', 'a.mp4')]
        self.assertEqual(self.verdicts(), {'A': ms.HAVE})

    def test_av1_encode_known_only_from_the_old_folder_log_is_have(self):
        self.put('a.mp4', 300)
        folder_log.ensure_library(self.base)
        folder_log.append_run(self.dest, 'compress_library', file='a.mp4', status='compressed', original_size=1000,
                              compressed_size=300, final_file='a.mp4')
        self.remotes = [remote('A', 'a.mp4')]
        self.assertEqual(self.verdicts(), {'A': ms.HAVE})

    def test_same_name_different_size_is_ambiguous_and_never_downloaded(self):
        self.put('a.mp4', 300)
        self.remotes = [remote('A', 'a.mp4')]
        items = self.plan()
        self.assertEqual(items[0]['verdict'], ms.AMBIGUOUS)
        r = ms.execute(self.lib, self.base, items, download=self.fake_download)
        self.assertEqual((self.downloaded, r['downloaded']), ([], 0))
        self.assertEqual(os.path.getsize(os.path.join(self.dest, 'a.mp4')), 300)

    def test_same_stem_other_extension_is_ambiguous(self):
        self.put('a.mkv', 300)
        self.remotes = [remote('A', 'a.mp4')]
        self.assertEqual(self.verdicts(), {'A': ms.AMBIGUOUS})

    def test_file_moved_to_another_folder_is_still_recognised(self):
        p = os.path.join(self.base, 'elsewhere', 'a.mp4')
        os.makedirs(os.path.dirname(p))
        with open(p, 'wb') as f:
            f.write(b'z' * 1000)
        self.remotes = [remote('A', 'a.mp4')]
        self.assertEqual(self.verdicts(), {'A': ms.HAVE})

    def test_trash_is_not_a_place_a_file_counts_as_owned(self):
        p = os.path.join(self.lib, '.trash', 'a.mp4')
        os.makedirs(os.path.dirname(p))
        with open(p, 'wb') as f:
            f.write(b'z' * 1000)
        self.remotes = [remote('A', 'a.mp4')]
        self.assertEqual(self.verdicts(), {'A': ms.NEW})

    def test_subfolders_of_the_mega_folder_are_mirrored(self):
        self.remotes = [remote('A', 'a.mp4', subdir=os.path.join('Year 1', 'May'))]
        items = self.plan()
        self.assertEqual(os.path.relpath(items[0]['dest_folder'], self.dest), os.path.join('Year 1', 'May'))

    def test_a_file_listed_by_two_sources_is_fetched_once(self):
        self.src = [{'url': FOLDER, 'dest': 'repo'}, {'url': FOLDER + '/x', 'dest': 'repo'}]
        self.remotes = [remote('A', 'a.mp4')]
        self.assertEqual([i['verdict'] for i in self.plan()], [ms.NEW, ms.DUPLICATE])

    def test_unreadable_source(self):
        items = ms.plan(self.lib, self.base, self.src, lister=lambda url: None)
        self.assertEqual(items[0]['verdict'], 'unreadable')


class ExecuteTests(Base):
    def sync(self):
        items = self.plan()
        return items, ms.execute(self.lib, self.base, items, download=self.fake_download)

    def test_new_files_downloaded_once_then_skipped_by_handle_even_after_rename(self):
        self.remotes = [remote('A', 'a.mp4'), remote('B', 'b.mp4')]
        _, r1 = self.sync()
        self.assertEqual((r1['downloaded'], sorted(self.downloaded)), (2, ['A', 'B']))
        os.rename(os.path.join(self.dest, 'a.mp4'), os.path.join(self.dest, 'renamed.mp4'))
        self.downloaded.clear()
        items, r2 = self.sync()
        self.assertEqual(self.downloaded, [])
        self.assertEqual(ms.summarize(items)[ms.HAVE], 2)

    def test_rate_limit_stops_the_run_and_keeps_finished_files(self):
        self.remotes = [remote('A', 'a.mp4'), remote('B', 'b.mp4'), remote('C', 'c.mp4')]

        def dl(r, d, b):
            if r['id'] == 'B':
                raise ms.RateLimited('slow down')
            return self.fake_download(r, d, b)
        items = self.plan()
        res = ms.execute(self.lib, self.base, items, download=dl)
        self.assertEqual(res['downloaded'], 1)
        self.assertIn('rate limited', res['stopped'])
        self.assertEqual(ms.get_link(self.lib, 'A')['status'], 'done')
        self.assertEqual(ms.get_link(self.lib, 'B')['status'], 'failed')
        self.assertIsNone(ms.get_link(self.lib, 'C'))
        self.downloaded.clear()
        res2 = ms.execute(self.lib, self.base, self.plan(), download=self.fake_download)
        self.assertEqual(sorted(self.downloaded), ['B', 'C'])

    def test_failures_in_a_row_stop_the_run(self):
        self.remotes = [remote(h, f'{h}.mp4') for h in 'ABCD']
        res = ms.execute(self.lib, self.base, self.plan(), download=lambda r, d, b: (None, 'download failed'))
        self.assertEqual(res['failed'], ms.MAX_FAIL_STREAK)
        self.assertIn('failed', res['stopped'])

    def test_adopting_what_we_have_records_it_and_touches_nothing(self):
        p = self.put('a.mp4', 300)
        library_db.add_file(self.lib, 'test', folder='creator/repo', orig_name='a.mp4', cur_name='a.mp4',
                            orig_size=1000, cur_size=300, state='compressed')
        self.remotes = [remote('A', 'a.mp4')]
        res = ms.execute(self.lib, self.base, self.plan(), download=self.fake_download)
        self.assertEqual((res['adopted'], res['downloaded'], self.downloaded), (1, 0, []))
        link = ms.get_link(self.lib, 'A')
        self.assertEqual(link['status'], 'adopted')
        self.assertIsNotNone(link['file_id'])
        self.assertEqual(os.path.getsize(p), 300)


class VerifyTests(Base):
    def setUp(self):
        super().setUp()
        self.local = self.put('a.mp4', 300)
        self.remotes = [remote('A', 'a.mp4')]

    def fetch(self, r, base):
        d = os.path.join(base, ms.SCRATCH_DIRNAME, '.scratch', r['id'])
        os.makedirs(d, exist_ok=True)
        got = os.path.join(d, r['name'])
        with open(got, 'wb') as f:
            f.write(b'q' * 1000)
        return got, 'ok'

    def test_same_video_keeps_the_local_copy_and_records_it(self):
        items = self.plan()
        res = ms.verify_ambiguous(self.lib, self.base, items, fetch=self.fetch, similar=lambda a, b: True, say=lambda *a: None)
        self.assertEqual(res['same'], 1)
        self.assertEqual(items[0]['verdict'], ms.HAVE)
        ms.execute(self.lib, self.base, items, download=self.fake_download)
        self.assertEqual((self.downloaded, os.path.getsize(self.local)), ([], 300))
        self.assertEqual(ms.get_link(self.lib, 'A')['status'], 'adopted')
        self.assertFalse(os.path.exists(os.path.join(self.base, ms.SCRATCH_DIRNAME)))

    def test_different_video_stays_ambiguous_and_both_are_untouched(self):
        items = self.plan()
        res = ms.verify_ambiguous(self.lib, self.base, items, fetch=self.fetch, similar=lambda a, b: False, say=lambda *a: None)
        self.assertEqual(res['different'], 1)
        self.assertEqual(items[0]['verdict'], ms.AMBIGUOUS)
        self.assertIn('DIFFERENT', items[0]['reason'])
        self.assertEqual(os.path.getsize(self.local), 300)

    def test_rate_limit_leaves_the_rest_ambiguous(self):
        def limited(r, b):
            raise ms.RateLimited('x')
        items = self.plan()
        ms.verify_ambiguous(self.lib, self.base, items, fetch=limited, similar=lambda a, b: True, say=lambda *a: None)
        self.assertEqual(items[0]['verdict'], ms.AMBIGUOUS)


class ListingTests(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(ms.kind(FOLDER), 'folder')
        self.assertEqual(ms.kind(FOLDER + '/file/XYZ'), 'folder_file')
        self.assertEqual(ms.kind('https://mega.nz/file/ABC#' + 'k' * 43), 'file')
        self.assertEqual(ms.kind('https://example.com/x'), '')

    def test_folder_listing_mirrors_subfolders_and_skips_unreadable_names(self):
        rows = [{'handle': 'R', 'parent': None, 'is_file': False, 'size': 0, 'name': 'Root', 'path': 'Root'},
                {'handle': 'F', 'parent': 'R', 'is_file': False, 'size': 0, 'name': 'Sub', 'path': 'Root/Sub'},
                {'handle': 'A', 'parent': 'F', 'is_file': True, 'size': 5, 'name': 'a.mp4', 'path': 'Root/Sub/a.mp4'},
                {'handle': 'B', 'parent': 'R', 'is_file': True, 'size': 6, 'name': '?', 'path': 'Root/?'}]
        out = ms.list_entries(FOLDER, list_folder=lambda url: rows)
        self.assertEqual([(e['id'], e['subdir']) for e in out], [('A', 'Sub')])
        self.assertTrue(out[0]['url'].endswith('/file/A'))

    def test_one_file_of_a_folder_link(self):
        rows = [{'handle': 'A', 'parent': 'R', 'is_file': True, 'size': 5, 'name': 'a.mp4', 'path': 'Root/a.mp4'},
                {'handle': 'B', 'parent': 'R', 'is_file': True, 'size': 6, 'name': 'b.mp4', 'path': 'Root/b.mp4'}]
        out = ms.list_entries(FOLDER + '/file/B', list_folder=lambda url: rows)
        self.assertEqual([e['id'] for e in out], ['B'])

    def test_refused_listing_is_none(self):
        def refuse(url):
            raise mega_public.MegaRefused(-9, 'gone')
        self.assertIsNone(ms.list_entries(FOLDER, list_folder=refuse))


class FileInfoTests(unittest.TestCase):
    def test_file_link_name_and_size_are_decrypted_with_the_key_in_the_link(self):
        k32 = os.urandom(32)
        w = struct.unpack('>8I', k32)
        key16 = struct.pack('>4I', w[0] ^ w[4], w[1] ^ w[5], w[2] ^ w[6], w[3] ^ w[7])
        raw = b'MEGA' + json.dumps({'n': 'Some Video.mp4'}).encode()
        at = AES.new(key16, AES.MODE_CBC, b'\0' * 16).encrypt(raw + b'\0' * (-len(raw) % 16))
        b64 = lambda b: base64.urlsafe_b64encode(b).decode().rstrip('=')
        info = mega_public.file_info(f'https://mega.nz/file/HANDLE12#{b64(k32)}',
                                     fetch=lambda h: {'s': 4242, 'at': b64(at)})
        self.assertEqual(info, {'handle': 'HANDLE12', 'name': 'Some Video.mp4', 'size': 4242})

    def test_error_answer_is_refused(self):
        with self.assertRaises(mega_public.MegaRefused):
            mega_public.file_info('https://mega.nz/file/H#' + 'k' * 43, fetch=lambda h: -9)


if __name__ == '__main__':
    unittest.main()
