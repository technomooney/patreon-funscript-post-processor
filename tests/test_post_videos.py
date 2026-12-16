"""post_videos: a script-only package is paired with its Patreon post only when that is certain, and the downloader is handed
one task per package (download into the package folder, named after the scripts)."""
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'scripts'))

import downloadContent as dc  # noqa: E402
from creator_scripts import pize_bot_mega_sync as plug  # noqa: E402
from creator_scripts.pize import bot_zip_import as bz  # noqa: E402
from creator_scripts.pize import post_videos as pv  # noqa: E402

J = os.path.join


def touch(path, text='x'):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text)


def supported(link):
    return any(h in link for h in ('iwara.tv', 'iwara.ai', 'hanime1.me', 'rule34video.com', 'pixeldrain.com', 'patreon.com'))


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lib = J(self.tmp.name, 'lib')
        self.posts = J(self.tmp.name, 'posts')
        self.links = {}

    def tearDown(self):
        self.tmp.cleanup()

    def package(self, rel, with_video=False):
        touch(J(self.lib, rel, os.path.basename(rel) + '.funscript'))
        if with_video:
            touch(J(self.lib, rel, os.path.basename(rel) + '.mp4'))

    def post(self, pid, title, *links, date='2026-12-10'):
        folder = f'[{pid}] {date} {title}'
        touch(J(self.posts, folder, 'description.json'), '{}')
        self.links[J(self.posts, folder, 'description.json')] = list(links)

    def plan(self, ledger=None):
        return pv.plan(self.tmp.name, self.lib, self.posts, dc._is_video_filename,
                       lambda post: self.links.get(post['desc'], []), supported, ledger)

    def test_a_post_with_the_same_title_gives_a_task_into_the_package_folder(self):
        self.package('2026/12/serina')
        self.post(1, 'serina', 'https://rule34video.com/video/1/serina/', 'https://www.patreon.com/Pize/posts/x',
                  'https://pixeldrain.com/u/abc', 'https://discuss.eroscripts.com/t/x')
        r = self.plan()
        self.assertEqual(len(r['tasks']), 1)
        t = r['tasks'][0]
        self.assertEqual((t['folder'], t['basename']), (J(self.lib, '2026/12/serina'), 'serina'))
        self.assertEqual(t['links'], ['https://rule34video.com/video/1/serina/'])       # not patreon, not pixeldrain, not eroscripts

    def test_a_package_that_already_has_its_video_is_left_alone(self):
        self.package('2026/12/serina', with_video=True)
        self.post(1, 'serina', 'https://rule34video.com/video/1/serina/')
        self.assertEqual(self.plan(), {'tasks': [], 'no_post': [], 'no_link': [], 'review': []})

    def test_a_site_video_id_in_the_package_name_finds_the_post_whatever_its_title(self):
        self.package('2026/12/Iwara - Some Title [V48YD8xF7QSQ94] [Source]')
        self.post(2, 'A completely different title', 'https://www.iwara.ai/video/V48YD8xF7QSQ94/and-more')
        self.assertEqual(len(self.plan()['tasks']), 1)

    def test_a_post_that_differs_by_deleted_words_only_is_the_same_video(self):
        self.package('2026/11/[FXX] 【MP4】発情ネコと正常位(完)')
        self.post(3, '[FXX] 発情ネコと正常位(完)', 'https://hanime1.me/watch?v=1')
        self.assertEqual(len(self.plan()['tasks']), 1)

    def test_a_replaced_word_is_a_different_video(self):
        self.package('2026/12/[Harechippai (はれ)] マジカルレイサ【support plan ＋】')
        self.post(4, '[Harechippai (はれ)] ココナ【support plan ＋】', 'https://hanime1.me/watch?v=2')
        r = self.plan()
        self.assertEqual((r['tasks'], len(r['no_post'])), ([], 1))

    def test_a_vote_post_that_only_mentions_the_id_does_not_compete_with_the_real_post(self):
        self.package('2026/12/Iwara - Christmas [dpSSQoNL3UiVvW] [Source]')
        self.post(5, 'Iwara - Christmas', 'https://www.iwara.tv/video/dpSSQoNL3UiVvW/x')
        self.post(6, 'Weekly voted(2026.12.05)', 'https://www.iwara.tv/video/dpSSQoNL3UiVvW/x', 'https://hanime1.me/watch?v=9')
        r = self.plan()
        self.assertEqual([os.path.basename(t['post']) for t in r['tasks']], ['[5] 2026-12-10 Iwara - Christmas'])

    def test_two_posts_with_the_same_title_are_a_review_not_a_guess(self):
        self.package('2026/12/serina')
        self.post(1, 'serina', 'https://hanime1.me/watch?v=1')
        self.post(2, 'serina', 'https://hanime1.me/watch?v=2', date='2026-12-11')
        r = self.plan()
        self.assertEqual((r['tasks'], len(r['review'])), ([], 1))

    def test_a_post_without_a_supported_link_is_listed(self):
        self.package('2026/12/annie and zoey')
        self.post(7, 'annie and zoey', 'https://rule34.us/index.php?x=1', 'https://www.patreon.com/Pize/posts/x')
        r = self.plan()
        self.assertEqual((r['tasks'], r['no_link']), ([], [('2026/12/annie and zoey', 'annie and zoey')]))

    def test_no_post_at_all_is_listed_not_an_error(self):
        self.package('2026/12/Nothing posted')
        self.assertEqual(self.plan()['no_post'], ['2026/12/Nothing posted'])

    def test_the_zip_stem_from_the_ledger_names_the_video_not_the_cleaned_folder_name(self):
        self.package('2026/12/Title_ with odd chars')
        self.post(8, 'Title: with odd chars', 'https://hanime1.me/watch?v=3')
        ledger = {'scripts': {'x': {'folder': '2026/12/Title_ with odd chars', 'stem': 'Title: with odd chars'}}}
        r = self.plan(ledger)
        self.assertEqual(r['tasks'][0]['basename'], 'Title: with odd chars')

    def test_a_manual_package_is_never_touched(self):
        self.package('2026/12/serina')
        touch(J(self.lib, '2026/12/serina', '.manual'))
        self.post(1, 'serina', 'https://hanime1.me/watch?v=1')
        self.assertEqual(self.plan(), {'tasks': [], 'no_post': [], 'no_link': [], 'review': []})


class PluginStepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = J(self.tmp.name, 'Pize')
        self.lib = J(self.base, '_pixeldrain')
        touch(J(self.lib, '2026/12/serina', 'serina.funscript'))
        touch(J(self.base, '[1] 2026-12-10 serina', 'description.json'), '{}')

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_step_hands_the_downloader_one_task_and_asks_for_nothing_unattended(self):
        report = []
        with mock.patch.object(dc, 'extract_links_from_description', return_value=['https://rule34video.com/video/1/serina/']), \
                mock.patch.object(dc, 'find_and_download') as fad, mock.patch('builtins.input', side_effect=AssertionError('asked')):
            plug._post_videos(self.base, self.lib, bz.new_ledger(), {}, False, report)
        tasks = fad.call_args.kwargs['tasks']
        self.assertEqual(tasks, [{'folder': J(self.lib, '2026/12/serina'), 'basename': 'serina',
                                  'links': ['https://rule34video.com/video/1/serina/']}])
        self.assertEqual(fad.call_args.kwargs['script_name'], 'pize_post_videos')
        self.assertTrue(fad.call_args.kwargs['auto_confirm'])

    def test_with_the_data_folder_flag_the_posts_are_read_from_it(self):
        import shutil
        shutil.move(J(self.base, '[1] 2026-12-10 serina'), J(self.base, '_patreon_data', '[1] 2026-12-10 serina')) \
            if os.makedirs(J(self.base, '_patreon_data')) is None else None
        with mock.patch.object(dc, 'extract_links_from_description', return_value=['https://rule34video.com/video/1/serina/']), \
                mock.patch.object(dc, 'find_and_download') as fad:
            plug._post_videos(self.base, self.lib, bz.new_ledger(), {'patreon_data_folder': True}, False, [])
        self.assertEqual(len(fad.call_args.kwargs['tasks']), 1)

    def test_nothing_to_fetch_means_the_downloader_is_not_started(self):
        with mock.patch.object(dc, 'extract_links_from_description', return_value=[]), mock.patch.object(dc, 'find_and_download') as fad:
            plug._post_videos(self.base, self.lib, bz.new_ledger(), {}, False, [])
        fad.assert_not_called()


if __name__ == '__main__':
    unittest.main()
