"""Mega repo sync: download only the files of a public MEGA folder / file link that you do not already have.

The MEGA counterpart of the pixeldrain repo sync (engine: mega_sync.py). It recognises a file you own by its MEGA node, by the
library database (an AV1 encode keeps its original name and size on record) and by name and size on disk, so a transcoded file
is never fetched again. Same name with a different size is reported and left alone; on request, that one MEGA file is
downloaded to a scratch folder and compared with your local video (length, audio, frames) -- the same video means your copy
stays and is recorded, a different one is only reported. Nothing is deleted or replaced.

It prints a plan first (new / already have / ambiguous) and asks before downloading anything. Downloads go through your
logged-in MEGAcmd session with the shared rate-limit handling, are journaled for undo, and are recorded in
<library root>/.library-data/library.db as they finish. Sources are saved per creator in the creator profile; their folder
structure is mirrored below the chosen subfolder.
"""
import os

import creator_profiles
import folder_log
import mega_sync as ms

SCRIPT_ID = ms.SCRIPT_ID
MENU_LABEL = 'Mega repo sync (download only what you do not have)'
MENU_DESCRIPTION = (
    'Lists the creator\'s saved public MEGA folder / file link(s), shows what is new vs already owned (including videos\n'
    'the AV1 compressor transcoded), and downloads only the new ones. Never re-fetches or overwrites transcoded files.'
)


def _sources(creator_key: str, options: dict | None) -> list[dict]:
    raw = (options or {}).get('sources') or creator_profiles.get(creator_key).get(ms.SOURCES_KEY) or []
    return [s if isinstance(s, dict) else {'url': s, 'dest': ''} for s in raw]


def _prompt_new_source() -> dict | None:
    url = input('  MEGA public folder or file link (blank to cancel): ').strip()
    if not url:
        return None
    if not ms.is_valid(url):
        print('  not a MEGA folder / file link that includes its key (the part after #).')
        return None
    dest = input('  save into which subfolder of this creator folder? (blank = the folder itself): ').strip()
    return {'url': url, 'dest': dest}


def _pick(sources: list[dict], arg: str) -> int | None:
    if arg.isdigit() and 1 <= int(arg) <= len(sources):
        return int(arg) - 1
    print(f'  give a source number 1-{len(sources)}, e.g. "r 2".')
    return None


def _manage_sources(sources: list[dict]) -> list[dict]:
    """Interactive add / replace / delete loop over the saved sources. Downloaded files and the library DB are untouched
    (files are matched by MEGA node / original name and size, not by source link)."""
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
                url = input('  new link (blank to cancel): ').strip()
                if not url:
                    continue
                if not ms.is_valid(url):
                    print('  not a MEGA folder / file link with its key.')
                    continue
                dest = input('  subfolder (blank = keep current, - = the creator folder): ').strip()
                keep = sources[idx].get('dest', '') if not dest else ('' if dest == '-' else dest)
                sources = [dict(s) for s in sources]
                sources[idx] = {'url': url, 'dest': keep}
            elif input(f'  remove {sources[idx]["url"]}? Downloaded files stay. (y/N): ').strip().lower() == 'y':
                sources = [dict(s) for i, s in enumerate(sources) if i != idx]
        else:
            print('  not understood.')


def run(base_path: str, options: dict | None = None) -> None:
    interactive = options is None
    root = ms.resolve_root(base_path)
    creator_key = os.path.basename(os.path.normpath(base_path))
    sources = _sources(creator_key, options)
    if interactive:
        before = [dict(s) for s in sources]
        sources = _manage_sources(sources)
        if sources != before:
            profile = creator_profiles.load()
            profile.setdefault(creator_key, {})[ms.SOURCES_KEY] = sources
            creator_profiles.save(profile)
    if not sources:
        print('  No MEGA sources configured.')
        return

    items = ms.plan(root, base_path, sources)
    counts = ms.summarize(items)
    ms.print_plan(items, counts)
    dry = (options or {}).get('dry_run', False)
    if interactive:
        if counts[ms.AMBIGUOUS] and input(
                f'  Compare the {counts[ms.AMBIGUOUS]} same-name file(s) with your copies? This downloads each of those MEGA '
                'files once, to a scratch folder, and deletes it afterwards. (y/N): ').strip().lower() == 'y':
            res = ms.verify_ambiguous(root, base_path, items)
            print(f'  same video (your copy kept): {res["same"]}   different video: {res["different"]}')
            counts = ms.summarize(items)
            ms.print_plan([i for i in items if i['verdict'] == ms.AMBIGUOUS], counts)
        if not counts[ms.NEW] and not counts[ms.HAVE]:
            return
        if input(f'  Download {counts[ms.NEW]} new file(s) and record {counts[ms.HAVE]} you already have? (y/N): ').strip().lower() != 'y':
            print('  Nothing changed.')
            return
    elif dry:
        return
    result = ms.execute(root, base_path, items)
    folder_log.append_run(base_path, SCRIPT_ID, **{k: v for k, v in result.items() if k != 'stopped'}, ambiguous=counts[ms.AMBIGUOUS])
    print(f'  downloaded {result["downloaded"]}, recorded {result["adopted"]} already owned, '
          f'{result["failed"]} failed, {counts[ms.AMBIGUOUS]} ambiguous left alone.')
    if result['stopped']:
        print(f'  {result["stopped"]}')


def setup_unattended(current: dict) -> dict:
    """Ask for the MEGA sources for 'sa' (Enter keeps what is there, - clears them)."""
    have = [s if isinstance(s, dict) else {'url': s, 'dest': ''} for s in current.get('sources', [])]
    print(f'  current sources: {"; ".join(s["url"] for s in have) or "(none -- the creator profile\'s saved sources are used)"}')
    raw = input('  MEGA folder / file links, separated by ; (Enter keeps current, - clears): ').strip()
    if not raw:
        return current
    if raw == '-':
        return {**current, 'sources': []}
    dests = {s['url']: s.get('dest', '') for s in have}
    urls = [u.strip() for u in raw.split(';')]
    return {**current, 'sources': [{'url': u, 'dest': dests.get(u, '')} for u in urls if ms.is_valid(u)]}
