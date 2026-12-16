"""Funscript-bot zip + public MEGA folder -> one package folder per video in the bot's year/month layout, a little at a time.

Pize now serves scripts through a Discord bot (one zip, laid out year/month/<video>/<variant>/...) and videos through a
public MEGA folder of password-protected .7z files. This brings both into the library, filed as

    <creator>/_pixeldrain/<year>/<month>/<video name>/<video name>.mp4
    <creator>/_pixeldrain/<year>/<month>/<video name>/<video name>(exciting).funscript, ...(exciting).pitch.funscript
    <creator>/_pixeldrain/undated/<video name>/     filed with no year or month at all (the 'free script' tier)
    <creator>/_pixeldrain/current/<video name>/     neither source has said where it belongs (yet)
    <creator>/_pixeldrain/<year>/0/<video name>/    was still in current/ when its year ended

The month comes from the Mega folder's paths first and the bot zip's folders second (both remembered in the ledger). The last
step of each run (pize_layout.py) moves a package whose month has become known or changed and rolls an old current/ one to
<year>/0/; it only touches folders already inside this layout, so bringing an older library into it is a separate one-off job.

A ledger means a later run only handles what was added: the zip is read without extracting it and entries already
imported are skipped (the bot's copies are jittered by a few ms, so identity is by CRC or action-count/length, not bytes);
the MEGA folder is listed once and only files that match no library video are downloaded, one node at a time.

The Mega folder link is read from the creator's Discord channel each run (it will change; Pize posts it only there): new
messages are stored in the library database, the Mega folder links in them are tried newest first, and each link is settled
once -- working, dead (gone/expired/blocked/empty) or not this creator's -- so a dead one is never asked about again (see
mega_link_discovery). The same read records the newest passwords. If two downloads in a row fail through the link, the
run stops there (the link itself is broken) instead of trying every file. Pasting a link yourself still works and skips Discord.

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
import creator_config
from creator_scripts.pize import bot_zip_import as bz
import folder_log
from creator_scripts.pize import mega_link_discovery as mld
from creator_scripts.pize import mega_video_sync as mvs
from creator_scripts.pize import pize_layout as layout
from creator_scripts.pize import post_videos as post_videos
from creator_scripts.pize import script_reconcile as reconcile

SCRIPT_ID = mvs.SCRIPT_ID
# Pize's saved creator_config.json (download_script), unattended configs and last-run undo journals were written under the
# ids of the pixeldrain plugin this one replaced; they keep working.
LEGACY_IDS = ('pize_pixeldrain_archives', 'pixeldrain_archives')
MENU_LABEL = 'Pize: script bot zip + Mega videos + Patreon post videos -> library'
MENU_DESCRIPTION = (
    'Pize only. Merges the Discord bot\'s script zip and the new videos of the Mega folder into <year>/<month>/<video>/\n'
    '(undated/ or current/ when no month is known), only what is new since last time, and files what has been dated since.\n'
    'Tags = the bot\'s folder names; bot scripts replace old copies (old ones to .trash); identical variants merge into the\n'
    'first; videos you already have (compressed or not) are never fetched again. Scripts still without a video get it from\n'
    'their Patreon post (best version up to MAX_RESOLUTION, kept only when its length fits the scripts).'
)

POST_VIDEOS_RUN = 'pize_post_videos'   # the downloader's run name for the post-videos step (resume state, report name)
LIB_DIRNAME = '_pixeldrain'      # the library's folder while patreon_data_folder is off (creator_config.library_dir)
LEDGER = '.bot_mega_ledger.json'
BOT_ZIP = 'discord'     # script source = press the bot's buttons in the Discord channel (the default)
NO_ZIP = '-'            # no scripts this run


def _gb(n: float) -> str:
    return f'{n / 1e9:.1f} GB'


def _ask(prompt: str, default: str = '') -> str:
    raw = input(f'{prompt}' + (f' [{default}]' if default else '') + ': ').strip()
    return raw or default


def _fetch_zip(src: str, lib: str, creator_key: str = '', channel: str | None = None) -> tuple[str | None, bool]:
    """(path of the zip, whether it is a temp copy to delete). *src* is a path, the bot's https download link, or BOT_ZIP:
    press the bot's buttons in the Discord channel for the link (bot_zip_discord). (None, False) when the bot gave none."""
    if src == BOT_ZIP:
        from creator_scripts.pize import bot_zip_discord
        print('  asking the Discord bot for the zip of all scripts ...')
        src = bot_zip_discord.zip_link(creator_key, channel)
        if not src:
            return None, False
    if src.lower().startswith(('http://', 'https://')):
        dest_dir = os.path.join(lib, bz.SCRATCH + '-dl')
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


def _import_scripts(base_path, lib, ledger, save, src, interactive, update_changed, report, creator_key='', channel=None):
    zip_path, temp = _fetch_zip(src, lib, creator_key, channel)
    if zip_path is None:
        report.append('SCRIPTS skipped: the Discord bot gave no download link (see discord_debug for what the browser showed)')
        return None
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


def _reconcile_scripts(base_path, lib, ledger, save, report):
    """Scripts that landed in a folder of their own although their video is in a near-named folder (see script_reconcile)."""
    import check_funscripts as cf
    import downloadContent as dc
    res = reconcile.reconcile(base_path, lib, dc._is_video_filename, dc._video_duration, cf._funscript_duration, ledger, save)
    for src, dst, n in res['moved']:
        print(f'  {n} script(s) of "{os.path.basename(src)}" belong to the video in "{dst}" (names differ by deleted words only, '
              'lengths fit) -- moved')
        report.append(f'RECONCILED {src} -> {dst} ({n} files)')
    for folder, why in res['review']:
        print(f'  REVIEW "{folder}": {why}')
        report.append(f'REVIEW script-only folder {folder}: {why}')
    if res['waiting']:
        print(f'  {len(res["waiting"])} script folder(s) have no video of a similar name yet (waiting for their video).')
        report += [f'WAITING for a video: {f}' for f in res['waiting']]
    report += [f'  note: {n}' for n in res['notes']]
    if not (res['moved'] or res['review'] or res['waiting']):
        print('  every script folder has its video.')


def _post_videos(base_path, lib, ledger, save, options, interactive, report):
    """Videos for script-only packages, fetched from the Patreon post that announced them (see post_videos): the downloader
    picks the best version up to MAX_RESOLUTION, as it does for every creator."""
    import downloadContent as dc
    posts_root = creator_config.post_folder_root(base_path, options.get('patreon_data_folder'))

    cache = {}

    def links_of(post):
        if post['folder'] not in cache:
            try:
                cache[post['folder']] = dc.extract_links_from_description(post['desc'])
            except (OSError, ValueError):
                cache[post['folder']] = []
        return cache[post['folder']]

    pl = post_videos.plan(lib, posts_root, dc._is_video_filename, links_of, dc._is_supported_domain, ledger)
    for folder, why in pl['review']:
        print(f'  REVIEW "{folder}": {why}')
        report.append(f'REVIEW post for {folder}: {why}')
    for folder, title in pl['no_link']:
        print(f'  "{folder}": its post ("{title[:50]}") has no link to a site the downloader supports.')
        report.append(f'NO SUPPORTED LINK for {folder} (post: {title})')
    report += [f'NO POST for script-only folder {f}' for f in pl['no_post']]
    if pl['no_post']:
        print(f'  {len(pl["no_post"])} script folder(s) have no matching Patreon post (yet).')
    if not pl['tasks']:
        print('  nothing to fetch from the posts.')
        return
    print(f'  {len(pl["tasks"])} video(s) to fetch from their Patreon posts, best version up to {dc._get_max_resolution()}p '
          '(MAX_RESOLUTION).')
    if interactive and input('  Fetch them now? (y/n, default y): ').strip().lower() == 'n':
        return
    _fetch_one_link_at_a_time(base_path, lib, pl['tasks'], ledger, save, report)


def _fetch_one_link_at_a_time(base_path, lib, tasks, ledger, save, report):
    """Each package gets its post's links one at a time (a post may link several videos, and the first is not always the
    scripts' one); after every download post_videos.settle keeps the video the scripts fit, named after them, and trashes
    the rest. A wrong link is remembered and the next one is tried, until one fits or the links run out."""
    import check_funscripts as cf
    import downloadContent as dc
    pending = [dict(t, links=list(t['links'])) for t in tasks]
    kept = []
    while pending:
        batch = [t for t in pending if t['links']]
        if not batch:
            break
        before = {t['folder']: set(os.listdir(t['folder'])) for t in batch}
        tried = {t['folder']: t['links'].pop(0) for t in batch}
        dc.find_and_download(base_path, tasks=[{'folder': t['folder'], 'basename': t['basename'], 'links': [tried[t['folder']]]}
                                               for t in batch],
                             failures=[], script_name=POST_VIDEOS_RUN, report_suffix=f'_{POST_VIDEOS_RUN}',
                             resume=True, auto_confirm=True)
        pending = []
        for t in batch:
            rel, link = os.path.relpath(t['folder'], lib), tried[t['folder']]
            res = post_videos.settle(base_path, t['folder'], t['basename'], before[t['folder']], dc._is_video_filename,
                                     dc._video_duration, cf._funscript_duration)
            for name, why in res['wrong']:
                print(f'  "{rel}": {name} is not the scripts\' video ({why}) -- moved to .trash, this link is not used again')
                report.append(f'WRONG VIDEO from {link} for {rel}: {name} ({why}), trashed')
            for name, why in res['unsure']:
                print(f'  REVIEW "{rel}": {name}: {why}')
                report.append(f'REVIEW post video {rel}/{name}: {why}')
            if res['wrong'] and not res['fitted']:
                ledger.setdefault('post_links', {})[link] = 'wrong'
            kept += [os.path.join(t['folder'], n) for n in [res['fitted']] + [u for u, _ in res['unsure']] if n]
            if res['unsure'] and not res['fitted']:        # a better copy (Mega) may replace it later, see mega_video_sync
                ledger.setdefault('unproven', {})[rel] = res['unsure'][0][0]
            if res['fitted']:
                ledger.setdefault('post_links', {})[link] = 'ok'
                print(f'  "{rel}": got {res["fitted"]} (its length fits the scripts)')
                report.append(f'POST VIDEO placed: {rel}/{res["fitted"]} <- {link}')
            elif not res['unsure']:
                if t['links']:
                    pending.append(t)
                else:
                    report.append(f'POST VIDEO not found for {rel}: no link of its post gave a video the scripts fit')
                    print(f'  "{rel}": no link of its post gave a video the scripts fit.')
        save()
    # The downloader wrote the playlists before the length check renamed / trashed anything: write them again.
    dc._write_playlist(base_path, [p for p in kept if os.path.isfile(p)])


def _tidy_layout(base_path, lib, root, ledger, interactive, report):
    """File whatever arrived or whose month became known (see pize_layout): current/ -> <year>/<month>/, a package the
    sources moved to another month, and an old current/ package to <year>/0/. Asks first from the menu."""
    pre = layout.tidy(base_path, lib, root, ledger, dry_run=True)
    for n in pre['notes']:
        print(f'  note: {n}')
    if not pre['moves']:
        print(f'  nothing to file ({pre["fine"]} folders in place).')
        return
    print(f'  {len(pre["moves"])} folder(s) to move, {pre["fine"]} already in place:')
    for line in pre['moves'][:8]:
        print(f'    {line}')
    if len(pre['moves']) > 8:
        print(f'    ... and {len(pre["moves"]) - 8} more')
    if interactive and input('  Move them now? (y/n, default y): ').strip().lower() == 'n':
        return
    r = layout.tidy(base_path, lib, root, ledger)
    report.append(f'LAYOUT: {len(r["moves"])} move(s), {r["fine"]} already in place')
    report += [f'  moved: {m}' for m in r['moves']]
    report += [f'  note: {n}' for n in r['notes']]


def _discover_in_discord(root, lib, creator_key, ledger, save, options, list_folder=None) -> dict:
    """The newest working Mega folder link posted in the creator's Discord channel (mega_link_discovery): reads the channel's
    new messages (and records the newest passwords from the same read), tries the links newest first, each settled once."""
    import discord_history
    import discord_parser
    import discord_store
    import downloadContent as dc
    import mega_public
    from creator_scripts.pize import mega_match as mm
    channel = options.get('discord_channel') or None
    print('  looking for the current Mega folder link in the Discord channel ...')
    rows = discord_history.refresh(root, creator_key, channel=channel)
    if rows is None:
        print('  could not read the channel just now -- going by the messages already stored')
    elif rows:
        discord_parser.record_passwords(creator_key, rows)       # the same read also brings the latest passwords
    stored = discord_store.stored_messages(root, discord_store.scope(creator_key, channel))
    found = mld.folder_links(stored)
    print(f'  {len(found)} Mega folder link(s) in {len(stored)} stored message(s).')
    vids = mm.library_videos(root, lib, dc._is_video_filename)
    res = mld.pick([f['url'] for f in found], ledger, list_folder or mega_public.list_folder, vids)
    save()
    return res


def _check_link(url, root, lib, ledger, save, explicit, list_folder=None) -> dict:
    """Ask MEGA about one link (one request). *explicit*: the user gave it just now, so it is asked about even if the
    ledger has it down as dead. Returns mega_link_discovery.pick's answer plus 'link', 'state' (ok/dead/foreign/suspect)
    and 'detail' (what MEGA said)."""
    import downloadContent as dc
    import mega_public
    from creator_scripts.pize import mega_match as mm
    link = mld.canonical(url)
    if not link:
        return {'url': None, 'link': url, 'state': 'dead', 'detail': 'that is not a Mega folder link '
                '(it should look like https://mega.nz/folder/<id>#<key>)'}
    if explicit:
        ledger.setdefault('links', {}).pop(link, None)
    vids = mm.library_videos(root, lib, dc._is_video_filename)
    res = mld.pick([link], ledger, list_folder or mega_public.list_folder, vids, max_checks=1)
    save()
    entry = ledger.get('links', {}).get(link) or {}
    return dict(res, link=link, state=entry.get('status'), detail=entry.get('why') or res.get('why', ''))


def _resolve_link(root, lib, creator_key, ledger, save, options, interactive, typed='', discord=False,
                  list_folder=None, ask=input) -> dict:
    """The Mega folder link to use, as {'url', 'rows' (its listing, to reuse), 'why'}.

    A link given by hand (*typed*, the config's mega_link, or the one remembered from last time) is listed once. If MEGA
    says it is properly dead (gone / blocked / unknown folder / not this creator's) and a person is at the keyboard, they are asked
    for a new one (Enter = look in the Discord channel); an unattended run just skips the videos and says why. A "try
    later" answer (offline, MEGA busy) never asks for a new link -- the link is not known to be bad."""
    st = ledger['settings']
    link, explicit = (typed, True) if typed else (st.get('mega_link', ''), bool(options.get('mega_link')))
    if discord:
        return _discover_in_discord(root, lib, creator_key, ledger, save, options, list_folder)
    why = 'no Mega link given' if not link else ''
    for _ in range(4):
        if not link:
            break
        res = _check_link(link, root, lib, ledger, save, explicit, list_folder)
        if res['url']:
            return res
        if res.get('transient'):
            return res
        why = res['detail']
        suspect = res['state'] == 'suspect'
        n = (ledger['links'].get(res['link']) or {}).get('strikes', 0) if suspect else 0
        print(f'  This Mega link does not work: {why}.' + (f' (strike {n} of {mld.STRIKES_TO_DEAD}; it is tried again next run)' if suspect else ''))
        if not interactive:
            break
        ans = ask('  Paste a new Mega folder link (' + ('Enter = try this one again next run' if suspect else 'Enter = look in the Discord channel')
                  + ', "-" = skip the videos): ').strip()
        if ans == '-' or (suspect and not ans):
            return {'url': None, 'rows': None, 'why': f'the Mega link does not work ({why})'}
        if not ans:
            return _discover_in_discord(root, lib, creator_key, ledger, save, options, list_folder)
        link, explicit = ans, True
    if not interactive and options.get('discord_links'):
        return _discover_in_discord(root, lib, creator_key, ledger, save, options, list_folder)
    suffix = '' if interactive or not link else '; run this from the menu to give a new one'
    return {'url': None, 'rows': None, 'why': (f'the Mega link does not work ({why})' if link else why) + suffix}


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


def _layout_problem(base_path: str, lib: str) -> str:
    """A reason not to run: the settings say the files are in the root, but they are still in the old subfolder (or the
    other way round). Mixing the two would split the library, so say what to do instead of guessing."""
    legacy = os.path.join(base_path, LIB_DIRNAME)
    if lib == base_path and os.path.isdir(legacy) and any(not n.startswith('.') for n in os.listdir(legacy)):
        return (f'The settings put this creator\'s files in the root, but {LIB_DIRNAME}/ still holds them. Convert the library '
                'first (the one-off conversion script), or run with the Patreon-data layout switched off.')
    if lib != base_path:
        top = [n for n in os.listdir(base_path) if bz._YEAR.match(n) and os.path.isdir(os.path.join(base_path, n))] \
            if os.path.isdir(base_path) else []
        if top and not os.path.isdir(legacy):
            return (f'Year folders ({", ".join(sorted(top)[:3])}...) are in the creator root but the settings keep the files in '
                    f'{LIB_DIRNAME}/. Turn patreon_data_folder on for this creator (or for this run).')
    return ''


def _ask_sources(st: dict, options: dict, interactive: bool) -> tuple[str, str, bool, bool]:
    """(bot zip path or link, typed Mega link, look in Discord?, no videos this run?) from the options, or asked."""
    if interactive and 'zip' not in options:
        src = _ask('Script zip -- Enter = get it from the Discord bot; or a path / the bot\'s link; "-" = no scripts', BOT_ZIP)
    else:
        src = options.get('zip') or BOT_ZIP           # unattended: the bot unless a zip is set ('' = not set)
    src = '' if src == NO_ZIP else src
    typed, discord, no_videos = options.get('mega_link', ''), False, False
    if interactive:
        saved = mld.canonical(st.get('mega_link', '')) or ''
        ans = input(f'Mega folder link (Enter keeps {saved[:34] + "..." if saved else "none"}; paste a new one; '
                    '"d" = look in the Discord channel; "-" = no videos): ').strip()
        no_videos = ans == '-'
        discord = ans.lower() == 'd'
        typed = '' if (no_videos or discord) else ans
    if src and src != BOT_ZIP and not src.lower().startswith('http'):
        st['zip'] = src
    return src, typed, discord, no_videos


def _mega_videos(base_path, lib, root, link, rows, ledger, save, creator_key, options, interactive, report):
    """Fetch the Mega videos the library lacks (chosen interactively, or by the tier / size options) and report them."""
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


def _finish_undo(ledger_path: str, snapshot: str, had: bool) -> None:
    """Close the run's undo journal; when the run changed anything, undo also rolls the ledger back to *snapshot*."""
    if action_log.has_entries():
        action_log.record('copy', dst=ledger_path)
        if had:
            action_log.prepend('soft_delete', orig_path=ledger_path, trash_path=snapshot)
    elif had and os.path.isfile(snapshot):
        os.remove(snapshot)
    action_log.finish()


def run(base_path: str, options: dict | None = None) -> None:
    root = folder_log.ensure_library(base_path)
    interactive = options is None
    options = options or {}
    base_path = os.path.abspath(base_path)
    creator_key = os.path.basename(os.path.normpath(base_path)).strip().lower()
    lib = creator_config.library_dir(base_path, LIB_DIRNAME, options.get('patreon_data_folder'))
    problem = _layout_problem(base_path, lib)
    if problem:
        print(f'  {problem}')
        return
    if lib == base_path:
        print(f'  Layout: the creator\'s files are in the root; the Patreon post details are in '
              f'{creator_config.patreon_data_dirname(base_path, options.get("patreon_data_folder"))}/.')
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

    src, typed, discord, no_videos = _ask_sources(st, options, interactive)

    report: list[str] = []
    action_log.start(SCRIPT_ID, base_path, journal=SCRIPT_ID)
    try:
        rows, link = None, ''
        if options.get('mega', True) and not no_videos:
            print('\n== Mega folder ==')
            found = _resolve_link(root, lib, creator_key, ledger, save, options, interactive, typed, discord)
            link, rows, why = found['url'], found['rows'], found.get('why', '')
            if link:
                st['mega_link'] = link
            else:
                print(f'  no videos this run: {why}')
                report.append(f'VIDEOS skipped: {why}')
        if link:
            rows = mvs.refresh_listing(root, lib, link, ledger, save, rows=rows)
            print(f'  listed {sum(1 for r in rows if r["is_file"])} file(s) and matched them against the library.')
        if src:
            print('\n== Scripts ==')
            _import_scripts(base_path, lib, ledger, save, src, interactive, options.get('update_changed'), report,
                            creator_key, options.get('discord_channel') or None)
        if link:
            print('\n== Videos ==')
            _mega_videos(base_path, lib, root, link, rows, ledger, save, creator_key, options, interactive, report)
        print('\n== Scripts without a video ==')
        _reconcile_scripts(base_path, lib, ledger, save, report)
        if options.get('post_videos', True):
            print('\n== Videos from the Patreon posts ==')
            _post_videos(base_path, lib, ledger, save, options, interactive, report)
        if options.get('organize', True):
            print('\n== Library layout ==')
            _tidy_layout(base_path, lib, root, ledger, interactive, report)
    finally:
        save()
        _finish_undo(ledger_path, snapshot, had)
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
    shown = current.get('zip') or 'the Discord bot'
    z = input(f'  Scripts from (Enter keeps "{shown}"; "bot" = the Discord bot each run; a zip path; "-" = no scripts): ').strip()
    out['zip'] = BOT_ZIP if z.lower() == 'bot' else (z or current.get('zip', ''))
    m = input(f'  Mega folder link (Enter keeps "{(current.get("mega_link") or "none")[:40]}", "-" clears, "d" = look in the Discord '
              'channel when it stops working, or paste a new one): ').strip()
    out['discord_links'] = m.lower() == 'd' or (not m and bool(current.get('discord_links')))
    out['mega_link'] = '' if m in ('-', ) else (current.get('mega_link', '') if m.lower() in ('', 'd') else m)
    if out['mega_link'] or out['discord_links']:
        cap = input(f'  Max GB of videos per run (Enter keeps "{current.get("mega_max_gb") or "no limit"}", 0 = no limit): ').strip()
        out['mega_max_gb'] = (float(cap) or None) if cap else current.get('mega_max_gb')
    out['patreon_data_folder'] = creator_config.ask_run_override(
        f"  Files in the creator folder's root, Patreon post details in {creator_config.PATREON_DATA_DIRNAME}/?",
        current.get('patreon_data_folder'))
    return out
