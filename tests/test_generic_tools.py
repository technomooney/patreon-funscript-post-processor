"""Generic tools live in scripts/generic_tools/, found by their own loader and never tied to creator_scripts."""
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), 'scripts')
sys.path.insert(0, SCRIPTS)

import generic_tools  # noqa: E402
import mega_sync  # noqa: E402
import tempfile  # noqa: E402


class GenericToolsTests(unittest.TestCase):
    def test_pixeldrain_tool_is_found_by_its_id(self):
        module = generic_tools.load('pixeldrain_repo_sync')
        self.assertIsNotNone(module)
        self.assertIn('pixeldrain_repo_sync', [generic_tools.script_id(m) for _l, m in generic_tools.discover(quiet=True)])

    def test_unknown_id_is_none(self):
        self.assertIsNone(generic_tools.load('no_such_tool'))

    def test_nothing_generic_imports_creator_scripts(self):
        paths = [os.path.join(SCRIPTS, 'generic_tools', f) for f in os.listdir(os.path.join(SCRIPTS, 'generic_tools'))
                 if f.endswith('.py')]
        paths += [os.path.join(SCRIPTS, f) for f in ('pixeldrain_sync.py', 'mega_sync.py', 'tools_menu.py')
                  if os.path.isfile(os.path.join(SCRIPTS, f))]
        for p in paths:
            code = '\n'.join(l for l in open(p, encoding='utf-8').read().splitlines() if not l.lstrip().startswith(('#', '"', "'")))
            self.assertIsNone(re.search(r'^\s*(import|from)\s+creator_scripts', code, re.M), p)

    def test_mega_tool_is_listed_and_an_unattended_dry_run_downloads_nothing(self):
        module = generic_tools.load('mega_repo_sync')
        self.assertIsNotNone(module)
        url = 'https://mega.nz/folder/ABCDEFGH#' + 'k' * 22
        old, env = mega_sync.list_entries, os.environ.get('LIBRARY_TOOLS_HOME')
        with tempfile.TemporaryDirectory() as tmp:
            os.environ['LIBRARY_TOOLS_HOME'] = os.path.join(tmp, 'home')
            base = os.path.join(os.path.realpath(tmp), 'creator')
            os.makedirs(base)
            mega_sync.list_entries = lambda u, **kw: [{'id': 'A', 'name': 'a.mp4', 'size': 5, 'subdir': '', 'path': 'a.mp4',
                                                       'url': u + '/file/A', 'source_url': u}]
            try:
                generic_tools.run_tool(module, base, {'sources': [{'url': url, 'dest': 'repo'}], 'dry_run': True})
            finally:
                mega_sync.list_entries = old
                if env is None:
                    os.environ.pop('LIBRARY_TOOLS_HOME', None)
                else:
                    os.environ['LIBRARY_TOOLS_HOME'] = env
            self.assertFalse(os.path.exists(os.path.join(base, 'repo')))


if __name__ == '__main__':
    unittest.main()
