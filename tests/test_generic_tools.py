"""Generic tools live in scripts/generic_tools/, found by their own loader and never tied to creator_scripts."""
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), 'scripts')
sys.path.insert(0, SCRIPTS)

import generic_tools  # noqa: E402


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


if __name__ == '__main__':
    unittest.main()
