"""external_log: failures of outside programs are recorded with their own words, repeats collapse, secrets never land."""
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'scripts'))

import external_log as xl  # noqa: E402

PY = sys.executable


class ExternalLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get('LIBRARY_TOOLS_HOME')
        os.environ['LIBRARY_TOOLS_HOME'] = self.tmp.name

    def tearDown(self):
        os.environ.pop('LIBRARY_TOOLS_HOME', None) if self.old is None else os.environ.__setitem__('LIBRARY_TOOLS_HOME', self.old)
        self.tmp.cleanup()

    def rows(self):
        con = xl._connect()
        try:
            return [dict(r) for r in con.execute('SELECT * FROM external_events ORDER BY id')]
        finally:
            con.close()

    def test_a_failed_run_is_recorded_with_the_tools_own_words_and_a_success_is_not(self):
        xl.run([PY, '-c', 'pass'], capture_output=True, text=True)
        self.assertEqual(self.rows(), [])
        r = xl.run([PY, '-c', 'import sys; sys.stderr.write("Too many concurrent connections or transfers"); sys.exit(6)'],
                   tool='mega-get', target='https://mega.nz/folder/ABC#KEYKEYKEYKEYKEYKEY/file/NODE',
                   capture_output=True, text=True)
        self.assertEqual(r.returncode, 6)
        row, = self.rows()
        self.assertEqual((row['tool'], row['outcome'], row['exit_code']), ('mega-get', 'exit', 6))
        self.assertIn('Too many concurrent connections or transfers', row['stderr'])

    def test_link_keys_and_credentials_never_reach_the_database(self):
        xl.record('mega-get', 'exit', 6, stderr='failed https://mega.nz/folder/ABC#SECRETKEYSECRETKEY123?x=1 password=hunter2',
                  target='https://mega.nz/folder/ABC#SECRETKEYSECRETKEY123/file/N?token=abc', note='cookie: abc123')
        text = repr(self.rows())
        for secret in ('SECRETKEY', 'hunter2', 'token=abc', 'abc123'):
            self.assertNotIn(secret, text)
        row, = self.rows()
        self.assertEqual(row['target'], 'mega.nz/folder/ABC')

    def test_the_command_line_is_never_stored(self):
        xl.run([PY, '-c', 'import sys; sys.exit(2)', '-pMYPASSWORD'], tool='7z', capture_output=True, text=True)
        self.assertNotIn('MYPASSWORD', repr(self.rows()))

    def test_the_same_failure_in_a_row_is_one_row_with_a_count(self):
        for _ in range(5):
            xl.record('7z', 'exit', 2, stderr='Wrong password', target='/x/Archive.7z')
        xl.record('7z', 'exit', 2, stderr='Wrong password', target='/x/Other.7z')
        rows = self.rows()
        self.assertEqual([(r['target'], r['repeats']) for r in rows], [('Archive.7z', 5), ('Other.7z', 1)])

    def test_a_timeout_and_a_missing_program_are_recorded_and_still_raised(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            xl.run([PY, '-c', 'import time; time.sleep(5)'], tool='ffprobe', timeout=0.3, capture_output=True)
        with self.assertRaises(OSError):
            xl.run(['/no/such/program-xyz'], capture_output=True)
        self.assertEqual([(r['tool'], r['outcome']) for r in self.rows()], [('ffprobe', 'timeout'), ('program-xyz', 'not_started')])

    def test_record_result_marks_our_own_kill_as_stalled_and_ignores_success(self):
        xl.record_result('mega-get', subprocess.CompletedProcess([], 0, '', ''))
        xl.record_result('mega-get', subprocess.CompletedProcess([], -1, '', 'no download progress for 60s'))
        row, = self.rows()
        self.assertEqual((row['outcome'], row['exit_code']), ('stalled', -1))

    def test_tool_and_target_are_worked_out_from_the_command(self):
        self.assertEqual(xl._tool_of(['/usr/bin/ffprobe', '-v', 'error', '/v/a.mp4']), 'ffprobe')
        self.assertEqual(xl._tool_of([PY, '-m', 'yt_dlp', 'https://x/y']), 'yt-dlp')
        self.assertEqual(xl._target_of(['ffprobe', '-v', 'error', '/v/a.mp4'], 'ffprobe'), '/v/a.mp4')
        self.assertEqual(xl._target_of(['7z', 'x', '-y', '-o/tmp/x', '-p', '/a/b.7z'], '7z'), '/a/b.7z')
        self.assertEqual(xl._target_of(['yt-dlp', '-j', 'https://x/y?z=1'], 'yt-dlp'), 'https://x/y?z=1')

    def test_old_rows_are_pruned(self):
        old = xl.MAX_ROWS, xl._PRUNE_EVERY
        xl.MAX_ROWS, xl._PRUNE_EVERY, xl._counter = 10, 5, 0
        try:
            for i in range(30):
                xl.record('t', 'exit', 1, stderr=f'e{i}')
        finally:
            xl.MAX_ROWS, xl._PRUNE_EVERY = old
        self.assertLessEqual(len(self.rows()), 15)

    def test_recording_never_raises(self):
        os.environ['LIBRARY_TOOLS_HOME'] = '/proc/definitely/not/writable'
        xl.record('t', 'exit', 1, stderr='x')            # no exception

    def test_errors_live_in_their_own_file_not_in_the_app_database(self):
        import app_db
        xl.record('mega-get', 'exit', 6, stderr='x')
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, 'external_errors.db')))
        con = app_db.connect()                     # app.db as the rest of the app opens it
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            con.close()
        self.assertNotIn('external_events', tables)

    def test_summary_groups_by_message(self):
        for _ in range(3):
            xl.record('mega-get', 'exit', 6, stderr='Too many concurrent connections or transfers', target='a')
        xl.record('mega-get', 'exit', 6, stderr='Terms of Service breached', target='b')
        s = {r['message']: r['times'] for r in xl.summary()}
        self.assertEqual(s, {'Too many concurrent connections or transfers': 3, 'Terms of Service breached': 1})


if __name__ == '__main__':
    unittest.main()
