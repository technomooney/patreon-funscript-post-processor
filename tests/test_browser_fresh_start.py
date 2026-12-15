"""The shared browser starts with one empty window: tabs left by a crash or sudden close are not restored."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts'))
import browser_session as bs


class FakeDriver:
    def __init__(self, handles, current):
        self.window_handles, self.current_window_handle, self.closed = list(handles), current, []
        self.switch_to = self

    def window(self, h):
        self.current_window_handle = h

    def close(self):
        self.closed.append(self.current_window_handle)
        self.window_handles.remove(self.current_window_handle)


class FreshStartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prof = self.tmp.name
        d = os.path.join(self.prof, 'Default')
        os.makedirs(os.path.join(d, 'Sessions'))
        for name in ('Sessions/Session_1', 'Sessions/Tabs_1', 'Current Tabs', 'Cookies', 'Login Data'):
            open(os.path.join(d, name), 'w').write('x')
        with open(os.path.join(d, 'Preferences'), 'w') as f:
            json.dump({'profile': {'exit_type': 'Crashed', 'exited_cleanly': False, 'name': 'keep me'}, 'other': 1}, f)

    def tearDown(self):
        self.tmp.cleanup()

    def prefs(self):
        with open(os.path.join(self.prof, 'Default', 'Preferences')) as f:
            return json.load(f)

    def test_the_saved_tabs_go_but_logins_and_cookies_stay(self):
        self.assertTrue(bs.fresh_start(self.prof))
        d = os.path.join(self.prof, 'Default')
        self.assertFalse(os.path.exists(os.path.join(d, 'Sessions')))
        self.assertFalse(os.path.exists(os.path.join(d, 'Current Tabs')))
        self.assertTrue(os.path.exists(os.path.join(d, 'Cookies')))
        self.assertTrue(os.path.exists(os.path.join(d, 'Login Data')))

    def test_the_profile_is_marked_cleanly_exited_and_nothing_else_in_it_changes(self):
        bs.fresh_start(self.prof)
        p = self.prefs()
        self.assertEqual((p['profile']['exit_type'], p['profile']['exited_cleanly']), ('Normal', True))
        self.assertEqual((p['profile']['name'], p['other']), ('keep me', 1))

    def test_a_clean_profile_is_left_alone(self):
        bs.fresh_start(self.prof)
        self.assertFalse(bs.fresh_start(self.prof))

    def test_a_profile_held_by_a_live_browser_is_not_touched(self):
        os.symlink(f'host-{os.getpid()}', os.path.join(self.prof, 'SingletonLock'))     # this very process is alive
        self.assertFalse(bs.fresh_start(self.prof))
        self.assertTrue(os.path.exists(os.path.join(self.prof, 'Default', 'Sessions')))
        self.assertEqual(self.prefs()['profile']['exit_type'], 'Crashed')

    def test_a_stale_lock_from_a_dead_browser_does_not_protect_the_profile(self):
        os.symlink('host-999999999', os.path.join(self.prof, 'SingletonLock'))
        self.assertTrue(bs.fresh_start(self.prof))

    def test_a_brand_new_profile_is_fine(self):
        with tempfile.TemporaryDirectory() as empty:
            self.assertFalse(bs.fresh_start(empty))

    def test_extra_tabs_are_closed_and_the_current_one_kept(self):
        d = FakeDriver(['a', 'b', 'c'], 'b')
        self.assertEqual(bs.close_extra_tabs(d), 2)
        self.assertEqual((d.window_handles, d.current_window_handle), (['b'], 'b'))

    def test_a_single_tab_is_left_alone(self):
        d = FakeDriver(['a'], 'a')
        self.assertEqual(bs.close_extra_tabs(d), 0)
        self.assertEqual(d.closed, [])


if __name__ == '__main__':
    unittest.main()
