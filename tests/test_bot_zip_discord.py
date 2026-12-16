"""bot_zip_discord: press the bot's 'Download Funscript' then 'All', read the zip link from the answer (no click on it);
the plugin takes the scripts from the bot unless a zip is given or '-' says none. Browser faked."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts'))
import discord_browser  # noqa: E402
from creator_scripts import pize_bot_mega_sync as plug  # noqa: E402
from creator_scripts.pize import bot_zip_discord as bd  # noqa: E402

LINK = 'https://dl.aly0.xyz/download/TOKEN123/funscripts_all.zip'


class Button:
    def __init__(self, driver, text, on_click):
        self.driver, self.text, self.on_click = driver, text, on_click

    def click(self):
        self.driver.pressed.append(self.text)
        self.on_click()


class Row:
    def __init__(self, buttons):
        self.buttons = buttons

    def find_elements(self, _by, _what):
        return self.buttons


class FakeDiscord:
    """The channel: the bot's panel; its answers appear as the last message."""

    def __init__(self, answers=True, link=True):
        self.pressed, self.links = [], []
        self.answers, self.link = answers, link
        self.panel = Button(self, bd.DOWNLOAD_BUTTON, self._answer)
        self.rows = [Row([self.panel])]

    def _answer(self):
        if self.answers:
            self.rows.append(Row([Button(self, 'Clear', lambda: None), Button(self, bd.ALL_BUTTON, self._all)]))

    def _all(self):
        if self.link:
            self.links = [LINK + '#not', LINK]

    def find_elements(self, by, what):
        if 'Download Funscript' in what:
            return [self.panel]
        return self.rows

    def execute_script(self, js, *args):
        return self.links if 'a[href]' in js else None


class ZipLinkTests(unittest.TestCase):
    def link(self, fake):
        with mock.patch.object(discord_browser, 'open_channel', return_value=(fake, {})), \
                mock.patch.object(discord_browser, 'capture_debug'), mock.patch.object(bd, 'WAIT_SECONDS', 0.01), mock.patch.object(bd, 'PANEL_WAIT_SECONDS', 0.01), \
                mock.patch.object(bd.time, 'sleep'):
            return bd.zip_link('pize', say=lambda *_: None)

    def test_two_presses_give_the_link_read_from_the_page(self):
        fake = FakeDiscord()
        self.assertEqual(self.link(fake), LINK)
        self.assertEqual(fake.pressed, [bd.DOWNLOAD_BUTTON, bd.ALL_BUTTON])      # the link itself is never clicked

    def test_no_answer_from_the_bot_is_none(self):
        self.assertIsNone(self.link(FakeDiscord(answers=False)))

    def test_no_link_after_all_is_none(self):
        self.assertIsNone(self.link(FakeDiscord(link=False)))

    def test_a_channel_that_does_not_open_is_none(self):
        with mock.patch.object(discord_browser, 'open_channel', return_value=None):
            self.assertIsNone(bd.zip_link('pize', say=lambda *_: None))


class SourceTests(unittest.TestCase):
    def sources(self, options, interactive=False, answer=''):
        with mock.patch('builtins.input', return_value=answer):
            return plug._ask_sources({}, options, interactive)[0]

    def test_unattended_runs_get_the_scripts_from_the_bot_by_default(self):
        self.assertEqual(self.sources({}), plug.BOT_ZIP)
        self.assertEqual(self.sources({'zip': ''}), plug.BOT_ZIP)            # older profiles saved '' for "not set"

    def test_a_given_zip_or_dash_wins(self):
        self.assertEqual(self.sources({'zip': '/x/funscripts.zip'}), '/x/funscripts.zip')
        self.assertEqual(self.sources({'zip': '-'}), '')

    def test_from_the_menu_enter_means_the_bot(self):
        self.assertEqual(self.sources({}, interactive=True, answer=''), plug.BOT_ZIP)

    def test_no_link_from_the_bot_skips_the_scripts_and_says_so(self):
        report = []
        with mock.patch.object(bd, 'zip_link', return_value=None):
            self.assertIsNone(plug._import_scripts('/b', '/b', {}, lambda: None, plug.BOT_ZIP, False, None, report, 'pize'))
        self.assertTrue(report[0].startswith('SCRIPTS skipped'))


if __name__ == '__main__':
    unittest.main()
