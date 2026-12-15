"""The Mega link of the Pize plugin: a link given by hand is checked once; a properly dead one asks for a new link."""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'scripts'))

import folder_log  # noqa: E402
import mega_public  # noqa: E402
from creator_scripts import pize_bot_mega_sync as plug  # noqa: E402
from creator_scripts.pize import bot_zip_import as bz  # noqa: E402

A = 'https://mega.nz/folder/AAAAAAAA#keyAAAAAAAAAAAAAAAAAAA'
B = 'https://mega.nz/folder/BBBBBBBB#keyBBBBBBBBBBBBBBBBBBB'
GOOD = [{'handle': 'h', 'is_file': True, 'size': 10, 'name': 'Vid.7z', 'path': 'R/Laffey/2026/3/Vid.7z'}]


class LinkFlowTests(unittest.TestCase):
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
        self.asked, self.prompts = [], []

    def tearDown(self):
        for k, v in zip(('LIBRARY_TOOLS_HOME', 'ACTION_LOG_POINTER_PATH'), self.old):
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    def lister(self, answers):
        def list_folder(url):
            self.asked.append(url[-30:])
            a = answers[url]
            if isinstance(a, Exception):
                raise a
            return a
        return list_folder

    def answers(self, *replies):
        it = iter(replies)

        def ask(prompt):
            self.prompts.append(prompt)
            return next(it)
        return ask

    def resolve(self, answers, replies=(), interactive=True, typed='', options=None, saved=''):
        if saved:
            self.ledger['settings']['mega_link'] = saved
        return plug._resolve_link(self.root, self.lib, 'pize', self.ledger, lambda: None, options or {}, interactive, typed,
                                  False, list_folder=self.lister(answers), ask=self.answers(*replies))

    def test_a_working_link_is_listed_once_and_its_listing_reused(self):
        r = self.resolve({A: GOOD}, typed=A)
        self.assertEqual((r['url'], r['rows'], len(self.asked), self.prompts), (mld_c(A), GOOD, 1, []))

    def test_the_remembered_link_is_used_when_nothing_is_typed(self):
        r = self.resolve({A: GOOD}, saved=A)
        self.assertEqual(r['url'], mld_c(A))

    def test_a_dead_link_asks_for_a_new_one_and_uses_it(self):
        r = self.resolve({A: mega_public.MegaRefused(-9, 'gone'), B: GOOD}, replies=[B], saved=A)
        self.assertEqual(r['url'], mld_c(B))
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.ledger['links'][mld_c(A)]['status'], 'dead')

    def test_an_unknown_folder_answer_from_mega_is_dead_at_once(self):          # [-15] was seen live for a made-up handle
        r = self.resolve({A: mega_public.MegaRefused(-15, 'unknown'), B: GOOD}, replies=[B], saved=A)
        self.assertEqual((r['url'], self.ledger['links'][mld_c(A)]['status']), (mld_c(B), 'dead'))

    def test_a_link_pasted_again_on_purpose_is_asked_about_again_even_if_it_was_dead(self):
        self.ledger['links'] = {mld_c(A): {'status': 'dead', 'why': 'old'}}
        r = self.resolve({A: GOOD}, typed=A)
        self.assertEqual((r['url'], self.asked), (mld_c(A), [mld_c(A)[-30:]]))

    def test_minus_skips_the_videos_without_trying_anything_else(self):
        r = self.resolve({A: mega_public.MegaRefused(-9, 'gone')}, replies=['-'], saved=A)
        self.assertEqual(r['url'], None)
        self.assertIn('does not work', r['why'])

    def test_something_that_is_not_a_folder_link_is_refused_without_a_request(self):
        r = self.resolve({B: GOOD}, replies=['https://mega.nz/file/abc#key', B], saved='', typed='nonsense')
        self.assertEqual((r['url'], self.asked), (mld_c(B), [mld_c(B)[-30:]]))

    def test_a_try_later_answer_does_not_ask_for_a_new_link(self):
        r = self.resolve({A: mega_public.MegaRefused(-4, 'slow down')}, saved=A)
        self.assertEqual((r['url'], r.get('transient'), self.prompts), (None, True, []))
        self.assertNotIn(mld_c(A), self.ledger.get('links', {}))                   # the link is not condemned

    def test_a_suspect_link_can_be_kept_for_the_next_run(self):
        r = self.resolve({A: mega_public.MegaRefused(-6, 'taken down?')}, replies=[''], saved=A)
        self.assertEqual(r['url'], None)
        self.assertEqual((self.ledger['links'][mld_c(A)]['status'], self.ledger['links'][mld_c(A)]['strikes']), ('suspect', 1))

    def test_an_unattended_run_never_prompts_it_skips_the_videos_and_says_why(self):
        r = self.resolve({A: mega_public.MegaRefused(-9, 'gone')}, interactive=False, saved=A)
        self.assertEqual((r['url'], self.prompts), (None, []))
        self.assertIn('run this from the menu', r['why'])

    def test_no_link_at_all(self):
        r = self.resolve({}, interactive=False)
        self.assertEqual((r['url'], r['why']), (None, 'no Mega link given'))


def mld_c(url):
    from creator_scripts.pize import mega_link_discovery as mld
    return mld.canonical(url)


if __name__ == '__main__':
    unittest.main()
