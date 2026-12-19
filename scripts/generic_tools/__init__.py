"""Creator-agnostic tools (the 't' menu): each .py file directly in this package is one tool.

A tool has the same contract as a creator script (MENU_LABEL, optional MENU_DESCRIPTION / SCRIPT_ID, run(base_path[, options]),
optional setup_unattended(current)) but lives here, not in creator_scripts/: nothing in this package imports from or is found
through creator_scripts. The engines a tool drives (pixeldrain_sync.py, mega_sync.py) sit in scripts/ itself.
"""
import importlib
import inspect
import os
import sys

_DIR = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.dirname(_DIR)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)


def script_id(module) -> str:
    """The tool's SCRIPT_ID (its undo journal and folder_log name), defaulting to its file stem."""
    return getattr(module, 'SCRIPT_ID', None) or os.path.splitext(os.path.basename(module.__file__))[0]


def discover(quiet: bool = False) -> list[tuple[str, object]]:
    """[(MENU_LABEL, module), ...] for every valid tool, in file-name order. A file that fails to import or lacks
    MENU_LABEL / run() is skipped with a warning so one broken tool cannot take the menu down."""
    found = []
    for fname in sorted(os.listdir(_DIR)):
        if not fname.endswith('.py') or fname.startswith('_'):
            continue
        try:
            module = importlib.import_module(f'generic_tools.{fname[:-3]}')
        except Exception as e:
            if not quiet:
                print(f'  [generic_tools] skipping {fname}: failed to load ({e})')
            continue
        if not getattr(module, 'MENU_LABEL', None) or not callable(getattr(module, 'run', None)):
            if not quiet:
                print(f'  [generic_tools] skipping {fname}: missing MENU_LABEL or run(base_path)')
            continue
        found.append((module.MENU_LABEL, module))
    return found


def load(sid: str):
    """The tool whose script_id() is *sid*, or None."""
    for _label, module in discover(quiet=True):
        if script_id(module) == sid:
            return module
    return None


def run_tool(module, base_path: str, options: dict | None = None) -> None:
    """Run *module* interactively (options None) or unattended with *options*."""
    if options is not None and len(inspect.signature(module.run).parameters) >= 2:
        module.run(base_path, options)
    else:
        module.run(base_path)
