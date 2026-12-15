"""mega_link_discovery: the live Mega folder link comes from Discord messages; each candidate is asked about once."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'scripts'))

import urllib.error  # noqa: E402

import mega_public  # noqa: E402
from creator_scripts.pize import mega_link_discovery as mld  # noqa: E402

A = 'https://mega.nz/folder/AAAAAAAA#keyA'
B = 'https://mega.nz/folder/BBBBBBBB#keyB'
C = 'https://mega.nz/folder/CCCCCCCC#keyC'


def msg(i, text='', hrefs=(), decoded=()):
    return {'message_id': str(i), 'ts': '', 'text': text, 'hrefs_json': json.dumps(list(hrefs)),
            'decoded_links_json': json.dumps(list(decoded))}


def f(path, name=None, size=10):
    return {'handle': path, 'is_file': True, 'size': size, 'name': name or path.rsplit('/', 1)[-1], 'path': path}


GOOD = [f('R/Laffey/2026/3/Vid.7z')]


class LinkTests(unittest.TestCase):
    def test_links_come_newest_first_from_hyperlinks_hidden_text_and_plain_text_without_duplicates(self):
        out = mld.folder_links([
            msg(1, hrefs=[A]),
            msg(3, text=f'new folder: {B} enjoy'),
            msg(2, decoded=[C + '/folder/SUB', 'https://pixeldrain.com/u/xyz']),
            msg(4, hrefs=[A + '/file/NODE'], text='again'),                       # same folder, a /file/ tail
        ])
        self.assertEqual([x['url'] for x in out], [A, B, C])                      # A's newest sighting (4) leads
        self.assertEqual(out[0]['message_id'], '4')

    def test_other_links_and_file_links_without_a_folder_are_not_folder_links(self):
        self.assertEqual(mld.folder_links([msg(1, hrefs=['https://mega.nz/file/abc#key', 'https://x.com/folder/a#b'])]), [])

    def test_judge(self):
        self.assertEqual(mld.judge([], [])[0], 'dead')
        self.assertEqual(mld.judge([f('x/?', '?'), f('y/?', '?')], [])[0], 'dead')
        self.assertEqual(mld.judge([f('docs/readme.txt')], [])[0], 'foreign')
        self.assertEqual(mld.judge(GOOD, [])[0], 'ok')                          # year/month folders
        self.assertEqual(mld.judge([f('stuff/other.7z')], [])[0], 'foreign')     # archives, but nothing of this library
        vids = [{'folder': 'x', 'file': 'Vid.mp4', 'names': {'Vid'}}]
        self.assertEqual(mld.judge([f('stuff/Vid.7z')], vids)[0], 'ok')          # ...unless the library's videos are in it


class LedgerTests(unittest.TestCase):
    def test_what_was_learned_about_the_links_survives_a_save_and_load(self):
        import tempfile
        from creator_scripts.pize import bot_zip_import as bz
        path = os.path.join(tempfile.mkdtemp(), 'ledger.json')
        led = bz.new_ledger()
        mld.pick([A], led, lambda u: (_ for _ in ()).throw(mega_public.MegaRefused(-9, 'gone')), [], say=lambda *_: None)
        bz.save_ledger(path, led)
        self.assertEqual(bz.load_ledger(path)['links'][A]['status'], 'dead')


class PickTests(unittest.TestCase):
    def lister(self, answers):
        self.asked = []

        def list_folder(url):
            self.asked.append(url)
            a = answers[url]
            if isinstance(a, Exception):
                raise a
            return a
        return list_folder

    def test_the_first_working_link_wins_and_its_listing_is_handed_back(self):
        led = {}
        r = mld.pick([A, B], led, self.lister({A: GOOD, B: GOOD}), [], say=lambda *_: None)
        self.assertEqual((r['url'], r['rows']), (A, GOOD))
        self.assertEqual(self.asked, [A])
        self.assertEqual(led['links'][A]['status'], 'ok')

    def test_a_dead_link_is_asked_about_once_ever_and_the_next_one_is_tried(self):
        led = {}
        answers = {A: mega_public.MegaRefused(-9, 'gone'), B: GOOD}
        r = mld.pick([A, B], led, self.lister(answers), [], say=lambda *_: None)
        self.assertEqual(r['url'], B)
        self.assertEqual(led['links'][A]['status'], 'dead')
        self.asked.clear()
        r = mld.pick([A, B], led, self.lister(answers), [], say=lambda *_: None)
        self.assertEqual((r['url'], self.asked), (B, [B]))                       # A cost nothing the second time

    def test_malformed_foreign_and_empty_links_are_settled_too(self):
        led = {}
        r = mld.pick([A, B, C], led, self.lister({A: ValueError('not a MEGA folder link'), B: [f('d/readme.txt')], C: []}),
                     [], say=lambda *_: None)
        self.assertIsNone(r['url'])
        self.assertEqual([led['links'][u]['status'] for u in (A, B, C)], ['dead', 'foreign', 'dead'])
        self.asked.clear()
        r = mld.pick([A, B, C], led, self.lister({}), [], say=lambda *_: None)
        self.assertEqual(self.asked, [])
        self.assertIn('3 candidate', r['why'])

    def test_a_network_error_or_slow_down_settles_nothing_and_stops_there(self):
        for err in (OSError('no route'), mega_public.MegaRefused(-4, 'slow down')):
            led = {}
            r = mld.pick([A, B], led, self.lister({A: err, B: GOOD}), [], say=lambda *_: None)
            self.assertIsNone(r['url'])
            self.assertEqual((led.get('links'), self.asked), ({}, [A]))          # B was not even tried; nothing recorded
            self.assertIn('try later', r['why'])

    def test_the_permanent_mega_answers_make_a_link_dead_at_once(self):
        for code in (-2, -5, -8, -9, -11, -14, -15, -16):
            led = {}
            r = mld.pick([A, B], led, self.lister({A: mega_public.MegaRefused(code, 'x'), B: GOOD}), [], say=lambda *_: None)
            self.assertEqual((r['url'], led['links'][A]['status']), (B, 'dead'), code)

    def test_try_again_later_answers_settle_nothing_and_stop_there(self):
        for code in (-1, -3, -4, -13, -17, -18, -19):
            led = {}
            r = mld.pick([A, B], led, self.lister({A: mega_public.MegaRefused(code, 'x'), B: GOOD}), [], say=lambda *_: None)
            self.assertEqual((r['url'], led.get('links'), r.get('transient')), (None, {}, True), code)

    def test_other_failures_to_list_are_strikes_and_the_third_in_a_row_is_dead(self):
        http404 = urllib.error.HTTPError('u', 404, 'x', {}, None)
        for err in (mega_public.MegaRefused(-12, 'x'), mega_public.MegaRefused(-6, 'taken down'), mega_public.MegaRefused(None, 'odd'), http404, KeyError('f')):
            led = {}
            for n in (1, 2):
                r = mld.pick([A, B], led, self.lister({A: err, B: GOOD}), [], say=lambda *_: None)
                self.assertEqual((r['url'], led['links'][A]['status'], led['links'][A]['strikes']), (B, 'suspect', n), repr(err))
            mld.pick([A, B], led, self.lister({A: err, B: GOOD}), [], say=lambda *_: None)
            self.assertEqual(led['links'][A]['status'], 'dead', repr(err))
            self.asked.clear()
            mld.pick([A, B], led, self.lister({B: GOOD}), [], say=lambda *_: None)
            self.assertEqual(self.asked, [B])                                    # dead: not asked about again

    def test_a_good_listing_clears_the_strikes(self):
        led = {'links': {A: {'status': 'suspect', 'strikes': 2}}}
        r = mld.pick([A], led, self.lister({A: GOOD}), [], say=lambda *_: None)
        self.assertEqual((r['url'], led['links'][A]['status']), (A, 'ok'))
        self.assertNotIn('strikes', led['links'][A])

    def test_a_server_error_or_being_offline_condemns_nothing(self):
        for err in (urllib.error.HTTPError('u', 503, 'x', {}, None), urllib.error.URLError('no route'), TimeoutError()):
            led = {}
            r = mld.pick([A, B], led, self.lister({A: err, B: GOOD}), [], say=lambda *_: None)
            self.assertEqual((r['url'], led.get('links')), (None, {}), repr(err))

    def test_a_link_that_stopped_working_is_marked_dead_and_replaced(self):
        led = {'links': {A: {'status': 'ok'}}}
        r = mld.pick([A, B], led, self.lister({A: mega_public.MegaRefused(-16, 'blocked'), B: GOOD}), [], say=lambda *_: None)
        self.assertEqual((r['url'], led['links'][A]['status']), (B, 'dead'))

    def test_only_a_few_new_links_are_asked_about_per_run(self):
        urls = [f'https://mega.nz/folder/L{i}#k' for i in range(6)]
        led = {}
        mld.pick(urls, led, self.lister({u: mega_public.MegaRefused(-9, 'x') for u in urls}), [], say=lambda *_: None)
        self.assertEqual(len(self.asked), mld.MAX_CHECKS)

    def test_no_candidates_says_so(self):
        self.assertIn('no Mega folder link', mld.pick([], {}, self.lister({}), [], say=lambda *_: None)['why'])


class RecordingTests(unittest.TestCase):
    def test_every_listing_failure_and_verdict_is_written_to_the_external_log(self):
        import tempfile
        import external_log
        tmp = tempfile.TemporaryDirectory()
        old = os.environ.get('LIBRARY_TOOLS_HOME')
        os.environ['LIBRARY_TOOLS_HOME'] = tmp.name
        try:
            answers = {A: mega_public.MegaRefused(-16, 'MEGA refused the folder listing (answer: -16)'), B: [f('d/readme.txt')]}
            mld.pick([A, B], {}, lambda u: (_ for _ in ()).throw(answers[u]) if isinstance(answers[u], Exception) else answers[u],
                     [], say=lambda *_: None)
            con = external_log._connect()
            rows = [dict(r) for r in con.execute('SELECT tool, outcome, exit_code, stderr, note, target FROM external_events ORDER BY id')]
            con.close()
        finally:
            os.environ.pop('LIBRARY_TOOLS_HOME', None) if old is None else os.environ.__setitem__('LIBRARY_TOOLS_HOME', old)
            tmp.cleanup()
        self.assertEqual([(r['tool'], r['outcome'], r['exit_code']) for r in rows], [('mega-api', 'api_error', -16), ('mega-api', 'verdict', None)])
        self.assertIn('-16', rows[0]['stderr'])
        self.assertNotIn('keyA', repr(rows))


if __name__ == '__main__':
    unittest.main()
