"""patreon_data_folder: the creator's root belongs to its own file structure and the Patreon post details live in _patreon_data.
One place (creator_config) answers where things are; the core tools, sync and the Pize plugin all ask it."""
import datetime
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'scripts'))

import action_log  # noqa: E402
import creator_config as cc  # noqa: E402
import folder_log  # noqa: E402
import library_db  # noqa: E402
import sync_new_folders  # noqa: E402
from creator_scripts import pize_bot_mega_sync as plug  # noqa: E402
from creator_scripts.pize import bot_zip_import as bz  # noqa: E402
from creator_scripts.pize import mega_match as mm  # noqa: E402
from creator_scripts.pize import pize_layout as layout  # noqa: E402

J = os.path.join


def write(path, text='x'):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get('LIBRARY_TOOLS_HOME'), os.environ.get('ACTION_LOG_POINTER_PATH')
        os.environ['LIBRARY_TOOLS_HOME'] = self.tmp.name
        os.environ['ACTION_LOG_POINTER_PATH'] = J(self.tmp.name, 'pointer.json')
        self.base = J(self.tmp.name, 'Pize')
        os.makedirs(self.base)
        cc.set_run_override(None)

    def tearDown(self):
        cc.set_run_override(None)
        for k, v in zip(('LIBRARY_TOOLS_HOME', 'ACTION_LOG_POINTER_PATH'), self.old):
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    def config(self, **kw):
        cc.save(self.base, kw)


class ResolutionTests(Base):
    def test_off_by_default_nothing_changes(self):
        self.assertFalse(cc.patreon_data_enabled(self.base))
        self.assertEqual(cc.post_folder_root(self.base), self.base)
        self.assertEqual(cc.library_dir(self.base, '_pixeldrain'), J(self.base, '_pixeldrain'))
        self.assertEqual(cc.protected_paths(self.base), set())

    def test_on_puts_posts_in_the_data_folder_and_the_library_in_the_root(self):
        self.config(patreon_data_folder=True)
        self.assertEqual(cc.post_folder_root(self.base), J(self.base, '_patreon_data'))
        self.assertEqual(cc.library_dir(self.base, '_pixeldrain'), self.base)

    def test_a_string_names_the_folder(self):
        self.config(patreon_data_folder='posts')
        self.assertEqual(cc.post_folder_root(self.base), J(self.base, 'posts'))

    def test_a_path_that_already_is_the_data_folder_is_not_nested_again(self):
        self.config(patreon_data_folder=True)
        inner = J(self.base, '_patreon_data')
        self.assertEqual(cc.post_folder_root(inner), inner)

    def test_a_run_override_beats_the_config_and_an_explicit_argument_beats_both(self):
        self.config(patreon_data_folder=True)
        cc.set_run_override(False)
        self.assertFalse(cc.patreon_data_enabled(self.base))
        self.assertTrue(cc.patreon_data_enabled(self.base, override=True))
        cc.set_run_override(None)
        self.assertTrue(cc.patreon_data_enabled(self.base))

    def test_an_override_works_without_any_config_file(self):
        cc.set_run_override(True)
        self.assertEqual(cc.library_dir(self.base, '_pixeldrain'), self.base)

    def test_everything_but_the_data_folder_is_protected_from_the_core_tools(self):
        self.config(patreon_data_folder=True, protected_dirs=['extra'])
        for d in ('2026', 'undated', '_reports', '_patreon_data', 'extra'):
            os.makedirs(J(self.base, d))
        write(J(self.base, 'loose.txt'))
        names = {os.path.basename(p) for p in cc.protected_paths(self.base)}
        self.assertEqual(names, {'2026', 'undated', '_reports', 'extra'})
        walked = []
        for root, dirs, _f in os.walk(self.base):
            cc.prune(cc.protected_paths(self.base), root, dirs)
            walked.append(os.path.relpath(root, self.base))
        self.assertEqual(sorted(walked), ['.', '_patreon_data'])

    def test_a_new_year_folder_is_protected_without_touching_the_config(self):
        self.config(patreon_data_folder=True)
        os.makedirs(J(self.base, '2027'))
        self.assertIn(J(self.base, '2027'), cc.protected_paths(self.base))


class UnderTests(unittest.TestCase):
    def test_with_a_subfolder_library(self):
        self.assertEqual(mm.under('_pixeldrain', '_pixeldrain/2026/7/V'), '2026/7/V')
        self.assertIsNone(mm.under('_pixeldrain', '2026/7/V'))
        self.assertIsNone(mm.under('_pixeldrain', '_pixeldrain'))

    def test_with_the_root_as_library_only_bookkeeping_folders_are_outside(self):
        self.assertEqual(mm.under('', '2026/7/V'), '2026/7/V')
        self.assertEqual(mm.under('', 'undated/V'), 'undated/V')
        for outside in ('', '_patreon_data/post', '_reports/x', '.trash/y'):
            self.assertIsNone(mm.under('', outside), outside)


class RootLibraryTests(Base):
    """The Pize modules with lib == the creator folder."""

    def setUp(self):
        super().setUp()
        self.config(patreon_data_folder=True)
        self.lib = self.base
        self.root = folder_log.ensure_library(self.base)
        write(J(self.base, '_patreon_data', '[1] 2026-07-01 Post', 'description.json'), '{}')
        write(J(self.base, '_reports', 'r.log'))

    def put(self, folder, name, db=True):
        write(J(self.lib, folder, name))
        if db:
            library_db.add_file(self.root, 't', folder=folder, orig_name=name, cur_name=name, state='compressed')

    def test_library_videos_sees_database_names_and_ignores_the_post_folder(self):
        self.put('2026/7/Vid', 'Vid.mp4')
        write(J(self.base, '_patreon_data', '[1] 2026-07-01 Post', 'clip.mp4'))
        import downloadContent as dc
        vids = mm.library_videos(self.root, self.lib, dc._is_video_filename)
        self.assertEqual([(v['folder'], v['file']) for v in vids], [('2026/7/Vid', 'Vid.mp4')])
        self.assertIn('Vid', vids[0]['names'])

    def test_tidy_files_a_package_and_leaves_the_post_folder_and_reports_alone(self):
        self.put('current/Vid', 'Vid.mp4')
        ledger = bz.new_ledger()
        ledger['mega_months'][bz.norm('Vid')] = ['2026/6']
        action_log.start('t', self.base, journal='t')
        try:
            layout.tidy(self.base, self.lib, self.root, ledger, today=datetime.date(2026, 12, 15))
        finally:
            action_log.finish()
        self.assertTrue(os.path.isfile(J(self.base, '2026', '6', 'Vid', 'Vid.mp4')))
        self.assertTrue(os.path.isfile(J(self.base, '_patreon_data', '[1] 2026-07-01 Post', 'description.json')))
        self.assertTrue(os.path.isfile(J(self.base, '_reports', 'r.log')))
        row = library_db.find_files(self.root)[0]
        self.assertEqual(row['folder'], J('2026', '6', 'Vid'))                 # the database followed, without a prefix

    def test_reconcile_db_repairs_a_row_without_being_confused_by_the_prefixless_library(self):
        self.put('2026/6/Vid', 'Vid.mp4', db=False)
        library_db.add_file(self.root, 't', folder='2026/7/Vid', orig_name='Vid.mp4', cur_name='Vid.mp4', state='compressed')
        import downloadContent as dc
        self.assertEqual(layout.reconcile_db(self.root, self.lib, dc._is_video_filename), 1)
        self.assertEqual(library_db.find_files(self.root)[0]['folder'], J('2026', '6', 'Vid'))


class SyncTests(Base):
    def test_new_posts_are_synced_into_the_data_folder_when_the_flag_is_on(self):
        self.config(patreon_data_folder=True)
        source = J(self.tmp.name, 'patreon_out')
        write(J(source, '[222] 2026-08-01 New post', 'description.json'), '{}')
        action_log.start('t', self.base, journal='t')
        try:
            sync_new_folders.run(source, self.base, auto_confirm=True, run_symmetry=False, funscripts_only=True, auto_confirm_copy=True)
        finally:
            action_log.finish()
        self.assertTrue(os.path.isfile(J(self.base, '_patreon_data', '[222] 2026-08-01 New post', 'description.json')))
        self.assertFalse(os.path.exists(J(self.base, '[222] 2026-08-01 New post')))

    def test_with_the_flag_off_posts_land_in_the_root_as_before(self):
        source = J(self.tmp.name, 'patreon_out')
        write(J(source, '[222] 2026-08-01 New post', 'description.json'), '{}')
        action_log.start('t', self.base, journal='t')
        try:
            sync_new_folders.run(source, self.base, auto_confirm=True, run_symmetry=False, funscripts_only=True, auto_confirm_copy=True)
        finally:
            action_log.finish()
        self.assertTrue(os.path.isfile(J(self.base, '[222] 2026-08-01 New post', 'description.json')))


class PluginGuardTests(Base):
    def test_files_still_in_the_old_subfolder_while_the_flag_is_on_stops_the_run(self):
        self.config(patreon_data_folder=True)
        write(J(self.base, '_pixeldrain', '2026', '6', 'Vid', 'Vid.mp4'))
        msg = plug._layout_problem(self.base, cc.library_dir(self.base, plug.LIB_DIRNAME))
        self.assertIn('still holds them', msg)

    def test_year_folders_in_the_root_while_the_flag_is_off_stops_the_run(self):
        write(J(self.base, '2026', '6', 'Vid', 'Vid.mp4'))
        msg = plug._layout_problem(self.base, cc.library_dir(self.base, plug.LIB_DIRNAME))
        self.assertIn('patreon_data_folder', msg)

    def test_a_consistent_layout_is_fine_either_way(self):
        write(J(self.base, '_pixeldrain', '2026', '6', 'Vid', 'Vid.mp4'))
        self.assertEqual(plug._layout_problem(self.base, cc.library_dir(self.base, plug.LIB_DIRNAME)), '')
        self.config(patreon_data_folder=True)
        shutil.rmtree(J(self.base, '_pixeldrain'))
        write(J(self.base, '2026', '6', 'Vid', 'Vid.mp4'))
        self.assertEqual(plug._layout_problem(self.base, cc.library_dir(self.base, plug.LIB_DIRNAME)), '')

    def test_the_plugin_option_overrides_the_config(self):
        self.config(patreon_data_folder=True)
        self.assertEqual(cc.library_dir(self.base, plug.LIB_DIRNAME, False), J(self.base, '_pixeldrain'))


if __name__ == '__main__':
    unittest.main()
