"""A mega rate limit (exit 6) pauses every mega-get; nothing asks MEGA again until the wait is over."""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'scripts'))
import downloadContent as dc
import mega_cooldown
import mega_public

URL = 'https://mega.nz/file/AbCdEfGh#key'


def finished(code, stdout='', stderr=''):
    return subprocess.CompletedProcess(['mega-get'], code, stdout, stderr)


class ForegroundTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.cd = mega_cooldown.Cooldown([300, 900])
        dc._mega_takedown_streak = 0
        dc._mega_live_links.clear()
        self.status = mock.patch.object(mega_public, 'link_status', return_value=('unknown', None)).start()   # no network in tests
        self.addCleanup(mock.patch.stopall)
        for p in (mock.patch.object(dc, '_mega_cooldown', self.cd),
                  mock.patch.object(dc.shutil, 'which', return_value='/usr/bin/mega-get'),
                  mock.patch.object(dc, '_mega_ensure_login', return_value=True),
                  mock.patch.object(dc, '_set_status')):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self._tmp.cleanup()
        dc._note_failure(None)

    def test_a_file_link_is_saved_inside_the_folder_a_folder_link_is_left_alone(self):
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(0)) as run:
            dc.download_mega(None, URL, self.dir)
            dc.download_mega(None, 'https://mega.nz/folder/AbCdEfGh#key', self.dir)
            dc.download_mega(None, 'https://mega.nz/folder/AbCdEfGh#key/file/NodeHndl', self.dir)   # one file inside a folder
        file_cmd, folder_cmd, inner_cmd = (c.args[0] for c in run.call_args_list)
        self.assertEqual(file_cmd[-1], self.dir + os.sep)       # without it MEGAcmd saves "<dir> (1)" beside the folder
        self.assertEqual(folder_cmd[-2:], ['https://mega.nz/folder/AbCdEfGh#key', self.dir])
        self.assertIn('-m', folder_cmd)
        self.assertEqual(inner_cmd[-1], self.dir + os.sep)
        self.assertNotIn('-m', inner_cmd)

    def test_a_stalled_foreground_download_fails_but_a_slow_long_one_is_never_cut_off(self):
        # no overall time limit: only the polling runner's stall kill (returncode -1) ends a download early
        with mock.patch.object(dc, '_run_mega_get_polling',
                               return_value=finished(-1, stderr='no download progress for 60s')):
            self.assertFalse(dc.download_mega(None, URL, self.dir))
        self.assertFalse(hasattr(dc, '_MEGA_TIMEOUT'))

    def test_the_background_retry_saves_a_file_link_inside_the_folder_too(self):
        # it used to build its own command, without the trailing separator, so a retried file link landed in "<dir> (1)"
        w = dc._MegaWorker()
        job = {'link': 'https://mega.nz/folder/AbCdEfGh#key/file/NodeHndl', 'download_dir': self.dir, 'basename': 'x',
               'total': 2, 'delays': [0]}
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(0)) as run, \
                mock.patch.object(dc.external_log, 'record_result'):
            w._run_locked(job)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[-1], self.dir + os.sep)
        self.assertNotIn('-m', cmd)

    def test_exit_6_starts_a_pause_and_defers(self):
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(6)) as run:
            with self.assertRaises(dc.MegaRateLimitedError):
                dc.download_mega(None, URL, self.dir)
        self.assertEqual(run.call_count, 1)
        self.assertGreater(self.cd.remaining(), 0)

    def test_exit_6_on_a_link_mega_says_was_taken_down_is_no_rate_limit_at_all(self):
        self.status.return_value = ('taken_down', -6)
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(6, stderr='Terms of Service breached')):
            self.assertFalse(dc.download_mega(None, URL, self.dir))     # a failure, not a deferral
        self.assertEqual(self.cd.remaining(), 0)                         # nothing paused
        self.assertEqual((dc._last_failure.reason, dc._last_failure.permanent), ('mega_taken_down', True))
        self.status.assert_called_once_with(URL)                         # one metadata question, no more

    def test_a_takedown_right_after_a_pause_does_not_count_as_still_limited(self):
        self.cd.hit()
        self.cd._until = 0
        self.cd._hit_at -= 300                                           # the next attempt is the test of that 5 minute pause
        self.status.return_value = ('taken_down', -6)
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(6)):
            dc.download_mega(None, URL, self.dir)
        self.assertEqual(self.cd.bad, 0)                                 # the wait was not blamed
        self.assertIsNone(self.cd.good)                                  # and not credited either: still undecided
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(0)):
            self.assertTrue(dc.download_mega(None, URL, self.dir))       # the next link settles it
        self.assertEqual(self.cd.good, 300)

    def test_exit_6_on_a_live_link_is_still_a_rate_limit(self):
        self.status.return_value = ('live', None)
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(6)):
            with self.assertRaises(dc.MegaRateLimitedError):
                dc.download_mega(None, URL, self.dir)
        self.assertGreater(self.cd.remaining(), 0)

    def test_a_live_link_is_asked_about_once_not_on_every_rate_limited_retry(self):
        self.status.return_value = ('live', None)
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(6)):
            for _ in range(3):
                self.cd._until = 0
                with self.assertRaises(dc.MegaRateLimitedError):
                    dc.download_mega(None, URL, self.dir)
        self.assertEqual(self.status.call_count, 1)

    def test_after_three_takedowns_in_a_row_the_answer_is_no_longer_believed(self):
        # a real rate limit may answer the metadata question with -6 too: then treat it as the limit it probably is
        self.status.return_value = ('taken_down', -6)
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(6)):
            for _ in range(3):
                self.assertFalse(dc.download_mega(None, URL, self.dir))
            with self.assertRaises(dc.MegaRateLimitedError):
                dc.download_mega(None, URL, self.dir)
        self.assertEqual(self.status.call_count, 3)                      # and it stopped asking
        self.assertGreater(self.cd.remaining(), 0)

    def test_a_link_that_downloads_resets_the_takedown_streak(self):
        self.status.return_value = ('taken_down', -6)
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(6)):
            for _ in range(2):
                dc.download_mega(None, URL, self.dir)
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(0)):
            dc.download_mega(None, URL, self.dir)
        self.assertEqual(dc._mega_takedown_streak, 0)

    def test_nothing_is_asked_of_mega_while_the_pause_lasts(self):
        self.cd.hit()
        with mock.patch.object(dc, '_run_mega_get_polling') as run:
            with self.assertRaises(dc.MegaRateLimitedError):
                dc.download_mega(None, URL, self.dir)
        run.assert_not_called()

    def test_a_limit_right_after_a_pause_means_that_wait_was_not_enough(self):
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(6)):
            with self.assertRaises(dc.MegaRateLimitedError):
                dc.download_mega(None, URL, self.dir)            # first limit: tests a 5 minute pause
            self.cd._until = 0                                    # the pause ran out
            self.cd._hit_at -= 300
            with self.assertRaises(dc.MegaRateLimitedError):
                dc.download_mega(None, URL, self.dir)            # still limited
        self.assertEqual(self.cd.bad, 300)
        self.assertEqual(round(self.cd.remaining()), 900)         # so it now waits the next level

    def test_success_clears_the_pause_and_records_the_wait_that_worked(self):
        self.cd.hit()
        self.cd._until = 0
        self.cd._hit_at -= 300
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(0)):
            self.assertTrue(dc.download_mega(None, URL, self.dir))
        self.assertEqual(self.cd.good, 300)
        self.assertEqual(self.cd.remaining(), 0)

    def test_a_dead_link_is_a_failure_not_a_rate_limit_and_shows_the_limit_has_cleared(self):
        self.cd.hit()
        self.cd._until = 0
        self.cd._hit_at -= 300
        with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(9, stderr='Failed to get public node: Not found')):
            self.assertFalse(dc.download_mega(None, URL, self.dir))
        self.assertEqual(self.cd.remaining(), 0)
        self.assertEqual(self.cd.good, 300)             # MEGA answered normally, so that wait was enough
        self.assertEqual((dc._last_failure.reason, dc._last_failure.permanent), ('mega_not_found', True))

    def test_a_timeout_or_stall_says_nothing_about_the_limit(self):
        self.cd.hit()
        self.cd._until = 0
        for code in (-1, 1, 2):
            with mock.patch.object(dc, '_run_mega_get_polling', return_value=finished(code)):
                dc.download_mega(None, URL, self.dir)
        self.assertIsNone(self.cd.good)                 # still waiting for a real answer

    def test_only_one_mega_get_runs_at_a_time(self):
        started = threading.Event()
        with mock.patch.object(dc, '_run_mega_get_polling', side_effect=lambda *a, **k: started.set() or finished(0)):
            with dc._mega_get_lock:                          # e.g. the worker is in the middle of a download
                t = threading.Thread(target=dc.download_mega, args=(None, URL, self.dir))
                t.start()
                time.sleep(0.3)
                self.assertFalse(started.is_set())           # still waiting its turn
            t.join(5)
        self.assertTrue(started.is_set())

    def test_a_limit_hit_while_waiting_for_the_lock_is_respected(self):
        with mock.patch.object(dc, '_run_mega_get_polling') as run:
            with dc._mega_get_lock:
                result = {}

                def go():
                    try:
                        dc.download_mega(None, URL, self.dir)
                    except dc.MegaRateLimitedError:
                        result['deferred'] = True
                t = threading.Thread(target=go)
                t.start()
                time.sleep(0.3)
                self.cd.hit()                                # the worker got rate limited meanwhile
            t.join(5)
        self.assertTrue(result.get('deferred'))
        run.assert_not_called()


class PollingProgressTests(unittest.TestCase):
    def test_size_counts_files_inside_sub_folders_but_not_trash(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, 'Folder', 'sub'))
            os.makedirs(os.path.join(d, '.trash'))
            for rel, n in (('a', 5), ('Folder/b', 7), ('Folder/sub/c', 11), ('.trash/x', 999)):
                with open(os.path.join(d, rel), 'wb') as f:
                    f.write(b'0' * n)
            self.assertEqual(dc._mega_dir_size(d), 23)

    def test_progress_reports_growth_of_the_whole_link_since_the_start(self):
        import sys
        seen = []
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, 'old'), 'wb') as f:
                f.write(b'0' * 1000)            # an earlier link's file in the same post folder
            code = ('import os,time;d=os.environ["D"];os.makedirs(d+"/F");'
                    'open(d+"/F/a","wb").write(b"1"*500);time.sleep(3)')
            with mock.patch.dict(os.environ, {'D': d}):
                r = dc._run_mega_get_polling([sys.executable, '-c', code], d, on_progress=seen.append)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(seen)
        self.assertEqual(seen[-1], 500)


class MaxWaitTests(unittest.TestCase):
    def test_the_end_of_run_wait_is_a_positive_number_of_seconds(self):
        self.assertIsInstance(dc._MEGA_MAX_WAIT, int)
        self.assertGreater(dc._MEGA_MAX_WAIT, 0)


if __name__ == '__main__':
    unittest.main()
