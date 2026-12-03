"""Pixeldrain repo sync: download only the files you do not already have.

Replaces a manual `rclone copy` of a pixeldrain repository. rclone decides what is missing by comparing file
names and sizes, so a file you later transcoded (smaller, maybe .mkv -> .mp4) looks "missing or different" and
gets fetched again, undoing the savings. This plugin keys on pixeldrain's own file id instead, and recognises a
transcoded file through the shared library database and the AV1 compressor's log (engine: pixeldrain_sync.py).

It prints a plan first (new / already have / ambiguous) and asks before downloading anything. Ambiguous files --
same name but a different size or extension -- are reported and never overwritten or re-fetched. New downloads
are sha256-verified, journaled for undo, and recorded in <library root>/.library-data/library.db as they finish.

Sources (pixeldrain /l/ lists, /u/ files and /d/ folder shares, walked recursively into matching subfolders) are
saved per creator in the creator profile; a creator may have any number of them, mixed. Typical case: one share
for paid/early-access releases and one public share the early ones are moved into later. A file that moves from one
source to the other is recognised by id / content hash / name+size and is not fetched again; a file both sources
list at once is fetched a single time.
"""
import os

import creator_profiles
import folder_log
import pixeldrain_sync as ps
import pixeldrain_util as pdu

SCRIPT_ID = ps.SCRIPT_ID
MENU_LABEL = 'Pixeldrain repo sync (download only what you do not have)'
MENU_DESCRIPTION = (
    'Lists the creator\'s saved pixeldrain list(s), shows what is new vs already owned (including files the AV1\n'
    'compressor transcoded), and downloads only the new ones. Never re-fetches or overwrites transcoded files.'
)
REPLACES_DOWNLOAD = False
GENERIC_TOOL = True      # shown in the 't' tools menu, not the creator-specific one


def _sources(creator_key: str, options: dict | None) -> list[dict]:
    raw = (options or {}).get('sources') or creator_profiles.get(creator_key).get(ps.SOURCES_KEY) or []
    return [s if isinstance(s, dict) else {'url': s, 'dest': ''} for s in raw]


def _valid(url: str) -> bool:
    return pdu.kind(url) in pdu.SYNCABLE_KINDS


def _replace_source(sources: list[dict], idx: int, url: str, dest: str | None = None) -> list[dict]:
    """Swap the URL of source idx (0-based). dest None keeps the old subfolder; '' means the creator folder."""
    out = [dict(s) for s in sources]
    out[idx] = {**out[idx], 'url': url, 'dest': out[idx].get('dest', '') if dest is None else dest}
    return out


def _delete_source(sources: list[dict], idx: int) -> list[dict]:
    return [dict(s) for i, s in enumerate(sources) if i != idx]


def _prompt_new_source() -> dict | None:
    url = input('  pixeldrain /l/, /u/ or /d/ URL (blank to cancel): ').strip()
    if not url:
        return None
    if not _valid(url):
        print('  not a pixeldrain /l/ list, /u/ file or /d/ folder share URL.')
        return None
    dest = input('  save into which subfolder of this creator folder? (blank = the folder itself): ').strip()
    return {'url': url, 'dest': dest}


def _pick(sources: list[dict], arg: str) -> int | None:
    if arg.isdigit() and 1 <= int(arg) <= len(sources):
        return int(arg) - 1
    print(f'  give a source number 1-{len(sources)}, e.g. "r 2".')
    return None


def _manage_sources(sources: list[dict]) -> list[dict]:
    """Interactive add / replace / delete loop over the saved sources. Only the saved list changes; files already
    downloaded and the library DB are untouched (files are matched by pixeldrain id/hash, not by source URL)."""
    while True:
        for i, s in enumerate(sources, 1):
            print(f'  {i}. {s["url"]}  ->  {s.get("dest") or "(creator folder)"}')
        if not sources:
            new = _prompt_new_source()
            if not new:
                return sources
            sources = sources + [new]
            continue
        cmd = input('  [a]dd, [r]eplace N, [d]elete N (Enter = continue): ').strip().lower()
        if not cmd:
            return sources
        verb, _, arg = cmd.partition(' ')
        arg = arg.strip()
        if verb in ('a', 'add'):
            new = _prompt_new_source()
            if new:
                sources = sources + [new]
        elif verb in ('r', 'replace', 'd', 'delete', 'del'):
            idx = _pick(sources, arg)
            if idx is None:
                continue
            if verb.startswith('r'):
                url = input('  new URL (blank to cancel): ').strip()
                if not url:
                    continue
                if not _valid(url):
                    print('  not a pixeldrain /l/, /u/ or /d/ URL.')
                    continue
                dest = input('  subfolder (blank = keep current, - = the creator folder): ').strip()
                sources = _replace_source(sources, idx, url, None if not dest else ('' if dest == '-' else dest))
            elif input(f'  remove {sources[idx]["url"]}? Downloaded files stay. (y/N): ').strip().lower() == 'y':
                sources = _delete_source(sources, idx)
        else:
            print('  not understood.')


def run(base_path: str, options: dict | None = None) -> None:
    folder_log.ensure_library(base_path)
    interactive = options is None
    creator_key = os.path.basename(os.path.normpath(base_path))
    root = ps.resolve_root(base_path, interactive)
    sources = _sources(creator_key, options)
    if interactive:
        before = [dict(s) for s in sources]
        sources = _manage_sources(sources)
        if sources != before:
            profile = creator_profiles.load()
            profile.setdefault(creator_key, {})[ps.SOURCES_KEY] = sources
            creator_profiles.save(profile)
    if not sources:
        print('  No pixeldrain sources configured.')
        return

    items = ps.plan(root, base_path, sources)
    counts = ps.summarize(items)
    ps.print_plan(items, counts)
    dry = (options or {}).get('dry_run', False)
    if interactive:
        if not counts[ps.NEW] and not counts[ps.HAVE]:
            return
        if input(f'  Download {counts[ps.NEW]} new file(s) and record {counts[ps.HAVE]} you already have? (y/N): ').strip().lower() != 'y':
            print('  Nothing changed (dry run only).')
            return
    elif dry:
        return
    result = ps.execute(root, base_path, items)
    folder_log.append_run(base_path, SCRIPT_ID, **result, ambiguous=counts[ps.AMBIGUOUS])
    print(f'  downloaded {result["downloaded"]}, recorded {result["adopted"]} already owned, '
          f'{result["failed"]} failed, {counts[ps.AMBIGUOUS]} ambiguous left alone.')


def setup_unattended(current: dict) -> dict:
    """Ask for the pixeldrain sources for 'sa' (Enter keeps what is there, - clears them)."""
    have = [s if isinstance(s, dict) else {'url': s, 'dest': ''} for s in current.get('sources', [])]
    print(f'  current sources: {"; ".join(s["url"] for s in have) or "(none -- the creator profile\'s saved sources are used)"}')
    raw = input('  pixeldrain /l/ /u/ /d/ URLs, separated by ; (Enter keeps current, - clears): ').strip()
    if not raw:
        return current
    if raw == '-':
        return {**current, 'sources': []}
    dests = {s['url']: s.get('dest', '') for s in have}
    urls = [u.strip() for u in raw.split(';')]
    return {**current, 'sources': [{'url': u, 'dest': dests.get(u, '')} for u in urls if _valid(u)]}
