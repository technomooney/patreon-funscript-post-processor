"""mega_match: library videos <-> Mega files. Exact names, then only 'same name with words taken out', never a lookalike."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'scripts'))

from creator_scripts.pize import mega_match as mm  # noqa: E402


def arc(handle, path):
    return {'handle': handle, 'name': path.split('/')[-1], 'path': path, 'is_file': True, 'size': 1}


def vid(*names, folder='P'):
    return {'folder': folder, 'file': f'{sorted(names)[0]}.mp4', 'names': set(names)}


class TrimmedTests(unittest.TestCase):
    def test_words_taken_out_match(self):
        for a, b in [('Iwara - A Loli PMV 6 (Bad Girls) [id1]', 'Iwara - A PMV 6 (Bad Girls) [id1]'),
                     ('[FXX] 【MP4】発情ネコと正常位(完)', '[FXX] 発情ネコと正常位(完)'),
                     ('[dlaldn] 50 拉菲Ⅱ - H動漫裏番線上看', '[dlaldn] 50 拉菲Ⅱ'),
                     ('[Redcomet] Nahida MP4 Pack', '[Redcomet] Nahida  Pack')]:
            self.assertTrue(mm.trimmed_equal(a, b), (a, b))
            self.assertTrue(mm.trimmed_equal(b, a), (b, a))

    def test_lookalikes_do_not(self):
        for a, b in [('AVersionHelpFromNeru', 'BVersionHelpFromNeru2'),          # a replaced letter
                     ('[Harechippai] ケイ', '[Harechippai] ケイ2'),                 # a number is another video
                     ('[Harechippai] イブキ2', '[Harechippai] イブキ3'),
                     ('Some Video Name', 'Some Video Name v2'),
                     ('twin-tail-handle-nozomi_1080p', 'handle-hifumi-muramura_1080p'),
                     ('short', 'shorter')]:                                       # too short to trust
            self.assertFalse(mm.trimmed_equal(a, b), (a, b))


class MatchTests(unittest.TestCase):
    def test_exact_name_by_any_name_the_library_knew_it_by(self):
        m = mm.match([arc('h', 'R/T/2026/4/Original Name.7z')], [vid('Renamed Since', 'Original Name')])
        self.assertEqual((m['pairs']['h']['how'], m['pairs']['h']['month'], m['unmatched_videos']), ('exact', '2026/4', []))

    def test_punctuation_still_separates_videos(self):
        m = mm.match([arc('h', 'R/T/2026/4/[H] ホシノ＋.7z')], [vid('[H] ホシノ')])
        self.assertEqual(m['pairs'], {})
        self.assertEqual((m['unmatched_videos'], m['unmatched_archives']), ([0], ['h']))

    def test_trimmed_match_needs_to_be_unambiguous_both_ways(self):
        a1, a2 = arc('a', 'R/T/2026/4/Iwara - Dance Party [id1].7z'), arc('b', 'R/T/2026/4/Iwara - Dance Party [id1] cut.7z')
        m = mm.match([a1, a2], [vid('Iwara - Loli Dance Party [id1]')])
        self.assertEqual(m['pairs'], {})                       # fits two Mega files: not guessed
        m = mm.match([a1], [vid('Iwara - Loli Dance Party [id1]'), vid('Iwara - Dance Loli Party [id1]')])
        self.assertEqual(m['pairs'], {})                       # two library videos fit one Mega file: not guessed
        m = mm.match([a1], [vid('Iwara - Loli Dance Party [id1]')])
        self.assertEqual(m['pairs']['a']['how'], 'trimmed')

    def test_exact_match_is_taken_before_any_trimmed_one(self):
        arcs = [arc('x', 'R/T/2026/4/Iwara - Dance Party [id1].7z')]
        m = mm.match(arcs, [vid('Iwara - Dance Party [id1]'), vid('Iwara - Loli Dance Party [id1]')])
        self.assertEqual(m['pairs']['x']['video'], 0)
        self.assertEqual(m['unmatched_videos'], [1])

    def test_months_and_tiers_from_the_path(self):
        self.assertEqual(mm.path_month('R/Laffey/2026/8/x.7z'), '2026/8')
        self.assertIsNone(mm.path_month('R/free script/ALL/x/x.7z'))
        self.assertEqual(mm.path_month('R/Wardrobe/2026/?/x.7z'), '2026/0')      # a year with no month
        self.assertEqual(mm.tier_of('R/Laffey/2026/8/x.7z'), 'Laffey')

    def test_a_name_dated_anywhere_is_not_undated(self):
        arcs = [arc('a', 'R/T/2026/3/Both.7z'), arc('b', 'R/free script/ALL/Both/Both.7z')]
        t = mm.months_by_name(arcs, [], mm.match(arcs, []))
        self.assertEqual(t[mm.bz.norm('Both')], ['2026/3'])

    def test_month_table_covers_the_library_names_and_the_archive_names(self):
        arcs = [arc('a', 'R/T/2026/10/Orig.7z'), arc('b', 'R/T/2026/2/New One.7z'), arc('c', 'R/free script/ALL/Free/Free.7z')]
        vids = [vid('Now Called', 'Orig')]
        m = mm.match(arcs, vids)
        t = mm.months_by_name(arcs, vids, m)
        self.assertEqual(t[mm.bz.norm('Now Called')], ['2026/10'])
        self.assertEqual(t[mm.bz.norm('New One')], ['2026/2'])
        self.assertEqual(t[mm.bz.norm('Free')], ['undated'])           # the free tier has no year or month


if __name__ == '__main__':
    unittest.main()
