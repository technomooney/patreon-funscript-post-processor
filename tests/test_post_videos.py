"""post_videos: a script-only package is paired with its Patreon post only when that is certain, and the downloader is handed
one task per package (download into the package folder, named after the scripts)."""
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'scripts'))

import action_log  # noqa: E402
import check_funscripts as cf  # noqa: E402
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
    return any(h in link for h in ('eroscripts.com', 'iwara.tv', 'iwara.ai', 'hanime1.me', 'rule34video.com', 'pixeldrain.com', 'patreon.com'))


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
        return pv.plan(self.lib, self.posts, dc._is_video_filename,
                       lambda post: self.links.get(post['desc'], []), supported, ledger)

    def test_a_post_with_the_same_title_gives_a_task_into_the_package_folder(self):
        self.package('2026/12/serina')
        self.post(1, 'serina', 'https://rule34video.com/video/1/serina/', 'https://www.patreon.com/Pize/posts/x',
                  'https://pixeldrain.com/u/abc', 'https://discuss.eroscripts.com/t/x')
        r = self.plan()
        self.assertEqual(len(r['tasks']), 1)
        t = r['tasks'][0]
        self.assertEqual((t['folder'], t['basename']), (J(self.lib, '2026/12/serina'), 'serina'))
        self.assertEqual(t['links'], ['https://rule34video.com/video/1/serina/',          # not patreon, not pixeldrain;
                                      'https://discuss.eroscripts.com/t/x'])               # the script thread last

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

    def test_the_script_thread_comes_after_the_direct_links_whatever_the_post_order(self):
        self.package('2026/12/annie and zoey')
        self.post(7, 'annie and zoey', 'https://discuss.eroscripts.com/t/multi-axis-annie-and-zoey/356747',
                  'https://hanime1.me/watch?v=5')
        self.assertEqual(self.plan()['tasks'][0]['links'], ['https://hanime1.me/watch?v=5',
                                                            'https://discuss.eroscripts.com/t/multi-axis-annie-and-zoey/356747'])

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

    def test_a_link_that_gave_the_wrong_video_is_not_planned_again(self):
        self.package('2026/12/serina')
        self.post(1, 'serina', 'https://hanime1.me/watch?v=1', 'https://hanime1.me/watch?v=2')
        ledger = {'scripts': {}, 'post_links': {'https://hanime1.me/watch?v=1': 'wrong'}}
        self.assertEqual(self.plan(ledger)['tasks'][0]['links'], ['https://hanime1.me/watch?v=2'])

    def test_the_iwara_id_in_the_scripts_name_is_tried_before_the_posts_links(self):
        # live case: the post linked another character's video; the scripts named the right one
        self.package('2026/12/(Mary Sue)Iwara - BlueArchive Kokona [l2optgvyRt2hxx] [Source]')
        self.post(9, '(Mary Sue)Iwara - BlueArchive Kokona', 'https://www.iwara.tv/video/6B761z50b6tg2B/bluearchive-ajitani-hifumi')
        self.assertEqual(self.plan()['tasks'][0]['links'], ['https://www.iwara.tv/video/l2optgvyRt2hxx',
                                                            'https://www.iwara.tv/video/6B761z50b6tg2B/bluearchive-ajitani-hifumi'])

    def test_an_iwara_id_is_enough_without_a_post(self):
        self.package('2026/12/Iwara - Never posted [ZSclRT3dDxgqaJ] [Source]')
        t = self.plan()['tasks']
        self.assertEqual((t[0]['links'], t[0]['post']), (['https://www.iwara.tv/video/ZSclRT3dDxgqaJ'], None))

    def test_a_name_without_iwara_gets_no_made_up_link(self):
        self.package('2026/12/[Chr] Nahida [ABCDEFGHIJKL]')
        self.assertEqual(self.plan()['no_post'], ['2026/12/[Chr] Nahida [ABCDEFGHIJKL]'])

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
            plug._post_videos(self.base, self.lib, bz.new_ledger(), lambda: None, {}, False, report)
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
            plug._post_videos(self.base, self.lib, bz.new_ledger(), lambda: None, {'patreon_data_folder': True}, False, [])
        self.assertEqual(len(fad.call_args.kwargs['tasks']), 1)

    def test_nothing_to_fetch_means_the_downloader_is_not_started(self):
        with mock.patch.object(dc, 'extract_links_from_description', return_value=[]), mock.patch.object(dc, 'find_and_download') as fad:
            plug._post_videos(self.base, self.lib, bz.new_ledger(), lambda: None, {}, False, [])
        fad.assert_not_called()



LENGTHS = {}      # file name -> seconds, for the faked ffprobe / funscript reader


def fake_seconds(path):
    return LENGTHS.get(os.path.basename(path))


class SettleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.pkg = J(self.base, 'lib', '2026', '12', 'serina')
        touch(J(self.pkg, 'serina.funscript'))
        touch(J(self.pkg, 'serina (soft).funscript'))
        LENGTHS.clear()
        LENGTHS.update({'serina.funscript': 164.8, 'serina (soft).funscript': 160.0})
        action_log.start('post-videos-test', self.base, journal='post-videos-test')

    def tearDown(self):
        action_log.finish()
        self.tmp.cleanup()

    def settle(self, before):
        return pv.settle(self.base, self.pkg, 'serina', before, dc._is_video_filename, fake_seconds, fake_seconds)

    def test_the_video_the_scripts_fit_gets_their_name(self):
        before = set(os.listdir(self.pkg))
        touch(J(self.pkg, 'serina-lolikaku_1080p.mp4'))
        LENGTHS['serina-lolikaku_1080p.mp4'] = 164.7
        r = self.settle(before)
        self.assertEqual(r['fitted'], 'serina.mp4')
        self.assertTrue(os.path.isfile(J(self.pkg, 'serina.mp4')))
        self.assertIn('rename', {e['op'] for e in action_log._entries})

    def test_a_video_the_scripts_do_not_fit_goes_to_the_trash(self):
        before = set(os.listdir(self.pkg))
        touch(J(self.pkg, 'b949e23af125055e.mp4'))
        LENGTHS['b949e23af125055e.mp4'] = 42.1
        r = self.settle(before)
        self.assertEqual((r['fitted'], [n for n, _ in r['wrong']]), (None, ['b949e23af125055e.mp4']))
        self.assertFalse(os.path.exists(J(self.pkg, 'b949e23af125055e.mp4')))
        self.assertIn('soft_delete', {e['op'] for e in action_log._entries})

    def loop_script(self, name, period, total):
        import json
        acts, t = [], 0
        while t <= total * 1000:
            phase = (t % int(period * 1000)) / (period * 1000)
            acts.append({'at': t, 'pos': int(100 * phase) if phase < 0.5 else int(100 * (1 - phase))})
            t += 250
        with open(J(self.pkg, name), 'w') as f:
            json.dump({'actions': acts}, f)

    def test_a_loop_script_for_a_short_clip_is_not_the_wrong_video(self):
        # live case: 300 s of script for a 42 s clip played on repeat
        for f in os.listdir(self.pkg):
            os.remove(J(self.pkg, f))
        self.loop_script('serina.funscript', 10.5, 300)
        LENGTHS.clear()
        LENGTHS.update({'serina.funscript': 300.0, 'clip.mp4': 42.0})
        before = set(os.listdir(self.pkg))
        touch(J(self.pkg, 'clip.mp4'))
        r = self.settle(before)
        self.assertEqual((r['wrong'], [n for n, _ in r['unsure']]), ([], ['clip.mp4']))
        self.assertTrue(os.path.exists(J(self.pkg, 'clip.mp4')))

    def test_a_script_past_the_end_that_does_not_repeat_at_the_videos_length_is_still_wrong(self):
        for f in os.listdir(self.pkg):
            os.remove(J(self.pkg, f))
        self.loop_script('serina.funscript', 10.5, 300)
        LENGTHS.clear()
        LENGTHS.update({'serina.funscript': 300.0, 'other.mp4': 47.3})      # not a whole number of 10.5 s loops
        before = set(os.listdir(self.pkg))
        touch(J(self.pkg, 'other.mp4'))
        r = self.settle(before)
        self.assertEqual([n for n, _ in r['wrong']], ['other.mp4'])

    def test_a_video_whose_length_cannot_be_read_is_kept_and_reported(self):
        before = set(os.listdir(self.pkg))
        touch(J(self.pkg, 'x.mp4'))
        r = self.settle(before)
        self.assertEqual(([n for n, _ in r['unsure']], r['wrong']), (['x.mp4'], []))
        self.assertTrue(os.path.exists(J(self.pkg, 'x.mp4')))

    def test_a_video_longer_than_its_scripts_is_kept_for_review_never_trashed(self):
        # a script may simply have no point at the very end of the video
        before = set(os.listdir(self.pkg))
        touch(J(self.pkg, 'LO.mp4'))
        touch(J(self.pkg, '[VR] LO.mp4'))
        LENGTHS.update({'LO.mp4': 164.8, '[VR] LO.mp4': 289.5})
        r = self.settle(before)
        self.assertEqual((r['fitted'], r['wrong'], [n for n, _ in r['unsure']]), ('serina.mp4', [], ['[VR] LO.mp4']))
        self.assertTrue(os.path.exists(J(self.pkg, '[VR] LO.mp4')))

    def test_only_a_longer_video_stops_trying_further_links_and_is_not_called_wrong(self):
        before = set(os.listdir(self.pkg))
        touch(J(self.pkg, 'long.mp4'))
        LENGTHS['long.mp4'] = 200.0
        r = self.settle(before)
        self.assertEqual((r['fitted'], r['wrong'], [n for n, _ in r['unsure']]), (None, [], ['long.mp4']))


class OneLinkAtATimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.lib = J(self.base, '_pixeldrain')
        self.pkg = J(self.lib, '2026', '12', 'serina')
        touch(J(self.pkg, 'serina.funscript'))
        LENGTHS.clear()
        LENGTHS.update({'serina.funscript': 164.8, 'other.mp4': 100.0, 'right.mp4': 164.7})
        action_log.start('post-videos-test', self.base, journal='post-videos-test')

    def tearDown(self):
        action_log.finish()
        self.tmp.cleanup()

    def test_a_wrong_first_link_is_remembered_and_the_next_one_tried(self):
        downloads = iter(['other.mp4', 'right.mp4'])
        calls = []

        def fake_download(base, tasks, **kw):
            calls.append([t['links'] for t in tasks])
            touch(J(tasks[0]['folder'], next(downloads)))

        ledger = bz.new_ledger()
        with mock.patch.object(dc, 'find_and_download', side_effect=fake_download), mock.patch.object(dc, '_write_playlist'), \
                mock.patch.object(dc, '_video_duration', side_effect=fake_seconds), \
                mock.patch.object(cf, '_funscript_duration', side_effect=fake_seconds):
            plug._fetch_one_link_at_a_time(self.base, self.lib, [{'folder': self.pkg, 'basename': 'serina',
                                                                  'links': ['https://a/1', 'https://a/2']}], ledger,
                                           lambda: None, [])
        self.assertEqual(calls, [[['https://a/1']], [['https://a/2']]])          # one link per call
        self.assertEqual(sorted(f for f in os.listdir(self.pkg) if f.endswith('.mp4')), ['serina.mp4'])
        self.assertEqual(ledger['post_links'], {'https://a/1': 'wrong', 'https://a/2': 'ok'})

    def test_a_failed_download_is_not_called_wrong(self):
        ledger = bz.new_ledger()
        with mock.patch.object(dc, 'find_and_download'), mock.patch.object(dc, '_write_playlist'), \
                mock.patch.object(cf, '_funscript_duration', side_effect=fake_seconds):
            plug._fetch_one_link_at_a_time(self.base, self.lib, [{'folder': self.pkg, 'basename': 'serina',
                                                                  'links': ['https://a/1']}], ledger, lambda: None, [])
        self.assertEqual(ledger['post_links'], {})


if __name__ == '__main__':
    unittest.main()
