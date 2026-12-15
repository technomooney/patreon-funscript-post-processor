"""Funscript-bot zip + public MEGA folder -> one package folder per video in the bot's year/month layout, a little at a time.

Pize now serves scripts through a Discord bot (one zip, laid out year/month/<video>/<variant>/...) and videos through a
public MEGA folder of password-protected .7z files. This brings both into the library, and keeps the whole library in
one layout every run (pize_layout.py; this creator's _pixeldrain folder only):

    <creator>/_pixeldrain/<year>/<month>/<video name>/<video name>.mp4
    <creator>/_pixeldrain/<year>/<month>/<video name>/<video name>(exciting).funscript, ...(exciting).pitch.funscript
    <creator>/_pixeldrain/current/<video name>/     a video the bot zip has not filed under a month yet

The month is the bot zip's to give (remembered in the ledger); the last step of each run moves every package that is not
where that puts it -- the library as it was, videos fetched from Mega before their scripts exist, a video the zip moved.

and keeps a ledger so a later run only handles what was added: the zip is read without extracting it and entries already
imported are skipped (the bot's copies are jittered by a few ms, so identity is by CRC or action-count/length, not bytes);
the MEGA folder is listed once and only new files are downloaded, one node at a time.

Rules (user's):
  * the variant tag is the variant folder's name exactly -- nothing mapped, merged or re-cased;
  * the bot's copy replaces an older copy of the same variant (the old one goes to .trash; undo restores it);
  * variants with identical scripts are merged into the first (exciting > medium > soothing order);
  * videos the library already has are never downloaded or replaced -- AV1-compressed ones included.

Undo: creator-scripts menu (u). The zip itself is a plain download of the bot's "Download ZIP" link (or a path to a
zip you already have); clicking the bot's buttons is still done by hand in Discord.
"""
import datetime
import os
import shutil
import sys

import action_log
from creator_scripts.pize import bot_zip_import as bz
import folder_log
from creator_scripts.pize import mega_video_sync as mvs
from creator_scripts.pize import pize_layout as layout

SCRIPT_ID = mvs.SCRIPT_ID
# Pize's saved creator_config.json (download_script), unattended configs and last-run undo journals were written under the
# ids of the pixeldrain plugin this one replaced; they keep working.
LEGACY_IDS = ('pize_pixeldrain_archives', 'pixeldrain_archives')
MENU_LABEL = 'Funscript bot zip + Mega videos -> library'
MENU_DESCRIPTION = (
    'Merges the bot\'s script zip and the new videos of the Mega folder into _pixeldrain/<year>/<month>/<video>/ (current/\n'
    'until the zip files a video), only what is new since last time, and tidies the rest of the library into that layout.\n'
    'Tags = the bot\'s folder names; bot scripts replace old copies (old ones to .trash); identical\n'
    'variants merge into the first; videos you already have (compressed or not) are never fetched again.'
)

LIB_DIRNAME = '_pixeldrain'
LEDGER = '.bot_mega_ledger.json'


def _gb(n: float) -> str:
    return f'{n / 1e9:.1f} GB'


def _ask(prompt: str, default: str = '') -> str:
    raw = input(f'{prompt}' + (f' [{default}]' if default else '') + ': ').strip()
    return raw or default


def _fetch_zip(src: str, lib: str) -> tuple[str, bool]:
    """(path of the zip, whether it is a temp copy to delete). *src* is a path or the bot's https download link."""
    if src.lower().startswith(('http://', 'https://')):
        dest_dir = os.path.join(lib, '.scratch-botzip-dl')
        os.makedirs(dest_dir, exist_ok=True)
        print('  downloading the bot\'s zip ...')
        return bz.download_zip(src, os.path.join(dest_dir, 'funscripts.zip')), True
    path = os.path.expanduser(src)
    if not os.path.isfile(path):
        raise FileNotFoundError(f'no such zip: {path}')
    return path, False


def _report_path(base_path: str) -> str:
    d = os.path.join(base_path, '_reports')
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f'{SCRIPT_ID}_{datetime.datetime.now():%Y%m%d_%H%M%S}.log')


def _import_scripts(base_path, lib, ledger, save, src, interactive, update_changed, report):
    zip_path, temp = _fetch_zip(src, lib)
    try:
        pre = bz.import_zip(base_path, lib, zip_path, ledger, save, dry_run=True)
        print(f'  zip: {pre["videos"]} video(s) with new scripts ({pre["entries"]} files; '
              f'{pre["new_folders"]} new package folder(s), {pre["existing_folders"]} existing), '
              f'{pre["unchanged"]} already imported.')
        if pre['changed']:
            print(f'  {len(pre["changed"])} script(s) were changed by the bot since you imported them.')
            if update_changed is None and interactive:
                update_changed = input('  Replace yours with the new versions? (y/n, default n): ').strip().lower() == 'y'
            if update_changed:
                for name in pre['changed']:
                    ledger['scripts'].pop(name, None)
                save()
        if interactive and (pre['entries'] or update_changed) and \
                input('  Merge these scripts into the library now? (y/n, default y): ').strip().lower() == 'n':
            return None
        r = bz.import_zip(base_path, lib, zip_path, ledger, save)
    finally:
        if temp:
            shutil.rmtree(os.path.dirname(zip_path), ignore_errors=True)
    print(f'  scripts: {r["added"]} added, {r["replaced"]} replaced (old ones in .trash), {r["merged"]} merged away as '
          f'identical variants; {r["unchanged"]} untouched.')
    summary = {k: v for k, v in r.items() if k not in ('notes', 'manual', 'changed')}
    report.append(f'SCRIPTS from {src}: {summary}')
    report += [f'  note: {n}' for n in r['notes']]
    report += [f'  .manual folder skipped: {m}' for m in r['manual']]
    report += [f'  changed on the bot, left alone: {c}' for c in r['changed']]
    return r


def _tidy_layout(base_path, lib, root, ledger, interactive, report, label='LAYOUT', quiet_if_settled=False):
    """Put every package where the layout says and name the videos after the Mega files (see pize_layout) -- the old
    library on the first run, later whatever arrived in current/ that has since been filed. Asks first from the menu."""
    pre = layout.tidy(base_path, lib, root, ledger, dry_run=True)
    if not pre['moves'] and not pre['notes'] and quiet_if_settled:
        return
    for n in pre['notes']:
        print(f'  note: {n}')
    if not pre['moves']:
        print(f'  every package is already where the layout puts it ({pre["fine"]} folders).')
    else:
        print(f'  {len(pre["moves"])} move(s): {pre["videos"]} video(s) and {pre["scripts"]} script(s) go to '
              f'<year>/<month>/<video>/ (current/ when no month is known), {len(pre["renames"])} file(s) renamed to the '
              f'Mega names, {pre["fine"]} folders already fine:')
        for line in pre['moves'][:8]:
            print(f'    {line}')
        if len(pre['moves']) > 8:
            print(f'    ... and {len(pre["moves"]) - 8} more')
        if interactive and input('  Move them now? (y/n, default y): ').strip().lower() == 'n':
            return
    r = layout.tidy(base_path, lib, root, ledger)
    report.append(f'{label}: {len(r["moves"])} move(s), {len(r["renames"])} rename(s), {r["fine"]} already fine')
    report += [f'  moved: {m}' for m in r['moves']]
    report += [f'  renamed: {m}' for m in r['renames']]
    report += [f'  note: {n}' for n in r['notes']]


def _choose_interactively(pl: dict) -> list[dict]:
    cands = pl['candidates']
    total = sum(c['size'] for c in cands)
    print(f'\n  Mega folder: {len(cands)} new video(s), {_gb(total)}. Already in the library: {pl["present"]}; '
          f'already done earlier: {pl["settled"]}.')
    if pl['same_name']:
        print(f'  {len(pl["same_name"])} file(s) share a name with another one and are skipped (see the report).')
    if not cands:
        return []
    tiers = mvs.summarize(cands)
    for i, (t, n, b) in enumerate(tiers, 1):
        print(f'    {i}) {t or "(top level)"}: {n} file(s), {_gb(b)}')
    raw = input('  Which? numbers separated by commas, Enter = all, 0 = none: ').strip()
    chosen_tiers = None
    if raw == '0':
        return []
    if raw:
        try:
            chosen_tiers = [tiers[int(x) - 1][0] for x in raw.replace(' ', '').split(',') if x]
        except (ValueError, IndexError):
            print('  Not understood -- nothing will be downloaded.')
            return []
    cap = input('  Max GB to download this run (Enter = no limit): ').strip()
    max_bytes = int(float(cap) * 1e9) if cap else None
    picked = mvs.choose(cands, chosen_tiers, max_bytes)
    size = sum(c['size'] for c in picked)
    if input(f'  Download {len(picked)} video(s), {_gb(size)}? (y/n, default y): ').strip().lower() == 'n':
        return []
    return picked


def run(base_path: str, options: dict | None = None) -> None:
    root = folder_log.ensure_library(base_path)
    interactive = options is None
    options = options or {}
    base_path = os.path.abspath(base_path)
    creator_key = os.path.basename(os.path.normpath(base_path)).strip().lower()
    lib = os.path.join(base_path, LIB_DIRNAME)
    os.makedirs(lib, exist_ok=True)
    ledger_path = os.path.join(lib, LEDGER)
    ledger = bz.load_ledger(ledger_path)
    st = ledger['settings']

    def save():
        bz.save_ledger(ledger_path, ledger)

    # The ledger is rolled back with the files when the run is undone (same trick as the pixeldrain plugin).
    snapshot = ledger_path + '.undo'
    had = os.path.isfile(ledger_path)
    if had:
        shutil.copy2(ledger_path, snapshot)

    src = options['zip'] if 'zip' in options else (
        _ask('Funscript bot zip -- path, or the bot\'s download link (Enter = skip scripts)', st.get('zip', ''))
        if interactive else '')
    link = options['mega_link'] if 'mega_link' in options else (
        _ask('Mega folder link (Enter = skip videos)', st.get('mega_link', '')) if interactive else '')
    do_mega = bool(link) and options.get('mega', True)
    if src and not src.lower().startswith('http'):
        st['zip'] = src
    if link:
        st['mega_link'] = link

    report: list[str] = []
    action_log.start(SCRIPT_ID, base_path, journal=SCRIPT_ID)
    try:
        rows = None
        if do_mega:
            print('\n== Mega folder ==')
            rows = mvs.refresh_listing(root, lib, link, ledger, save)
            print(f'  listed {sum(1 for r in rows if r["is_file"])} file(s); matched against the library, '
                  f'{len(ledger["names"])} name(s) differ from the Mega ones.')
        if options.get('organize', True):
            print('\n== Library layout ==')
            _tidy_layout(base_path, lib, root, ledger, interactive, report)
        if src:
            print('\n== Scripts ==')
            _import_scripts(base_path, lib, ledger, save, src, interactive, options.get('update_changed'), report)
        if do_mega:
            print('\n== Videos ==')
            tiers = options.get('mega_tiers')
            cap = options.get('mega_max_gb')

            def select(pl):
                if interactive:
                    return _choose_interactively(pl)
                return mvs.choose(pl['candidates'], tiers, int(cap * 1e9) if cap else None)

            r = mvs.sync_videos(base_path, lib, root, link, ledger, save, creator_key, select, rows=rows)
            pl = r['plan']
            print(f'\n  videos: {len(r["placed"])} placed, {len(r["locked"])} locked (no known password), '
                  f'{len(r["failed"])} failed.')
            if r['stopped']:
                print(f'  {r["stopped"]}')
            report.append(f'VIDEOS from {link}: placed {len(r["placed"])}, locked {len(r["locked"])}, '
                          f'failed {len(r["failed"])}, already in library {pl["present"]}, unreadable names '
                          f'{pl["unreadable"]}')
            report += [f'  placed: {p}' for p in r['placed']]
            report += [f'  locked: {p}' for p in r['locked']]
            report += [f'  failed: {p}' for p in r['failed']]
            report += [f'  note: {n}' for n in r['notes']]
            report += [f'  same name, not fetched: {a}  (same as {b})' for a, b in pl['same_name']]
        if options.get('organize', True) and (src or do_mega):
            _tidy_layout(base_path, lib, root, ledger, interactive, report, label='LAYOUT (after the new files)',
                         quiet_if_settled=True)
    finally:
        save()
        if action_log.has_entries():
            action_log.record('copy', dst=ledger_path)
            if had:
                action_log.prepend('soft_delete', orig_path=ledger_path, trash_path=snapshot)
        elif had and os.path.isfile(snapshot):
            os.remove(snapshot)
        action_log.finish()
        if 'discord_browser' in sys.modules:
            try:
                sys.modules['discord_browser'].close()
            except Exception:       # noqa: BLE001
                pass
    if report:
        path = _report_path(base_path)
        with open(path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(report) + '\n')
        print(f'\nReport: {path}')
    print(f'Done. Undo with the creator-scripts menu (u) -> {MENU_LABEL}.')


def setup_unattended(current: dict) -> dict:
    out = dict(current)
    z = input(f'  Bot zip path (Enter keeps "{current.get("zip", "")}", "-" clears): ').strip()
    out['zip'] = '' if z == '-' else (z or current.get('zip', ''))
    m = input(f'  Mega folder link (Enter keeps "{current.get("mega_link", "")}", "-" clears): ').strip()
    out['mega_link'] = '' if m == '-' else (m or current.get('mega_link', ''))
    if out['mega_link']:
        cap = input(f'  Max GB of videos per run (Enter keeps "{current.get("mega_max_gb") or "no limit"}", 0 = no limit): ').strip()
        out['mega_max_gb'] = (float(cap) or None) if cap else current.get('mega_max_gb')
    return out
