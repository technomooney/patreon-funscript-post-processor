"""Bring the videos of a creator's public MEGA folder into the package library, only the ones that are new.

Downloads go through downloadContent.download_mega, i.e. through the user's logged-in MEGAcmd session (account
transfer quota, the project's shared rate-limit cooldown) -- not anonymously. The only anonymous call is the single
folder listing, which is metadata and uses no transfer quota.

The folder is a tree of password-protected .7z files, one video each (tier / year / month / <name>.7z). A run:

  1. lists the folder once (mega_public, no login change),
  2. drops everything already settled: files this ledger has finished, and every video the library already has --
     found by name in a package folder, or in the library database (a video the AV1 compressor has since renamed or
     re-encoded still counts). A video the library has is NEVER downloaded and NEVER replaced, compressed or not,
  3. lets the caller choose which of the rest to fetch (by tier, by size) -- nothing is downloaded unasked,
  4. per chosen file: download just that node (mega-get on a single-file link) into a scratch folder, open it with the
     creator's known passwords (extract_variant_archives.open_archive: none, history, one Discord fetch per run), and move
     the video beside its scripts in the package folder (named after the .7z, which is what the scripts are named after;
     the video's own name only when no package matches).
  5. records the outcome per node, so the next run only sees what was added since.

An archive no known password opens is kept in .pending-mega (not downloaded again) and retried on later runs.
A video whose own name turns out -- only visible once opened -- to be one the library already has is dropped, not placed.
"""
import os
import shutil
import time
from pathlib import Path

import action_log
from creator_scripts.pize import bot_zip_import as bz
import library_db
from creator_scripts.pize import mega_match as mm
import mega_public

SCRIPT_ID = 'pize_bot_mega_sync'
SCRATCH = '.scratch-mega'
PENDING = '.pending-mega'
ARCHIVE_EXTS = ('.7z', '.zip', '.rar')


class RateLimited(Exception):
    """MEGA asked us to slow down; the run stops and a later one carries on."""


def _now() -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%S')


def stem_of(name: str) -> str:
    return os.path.splitext(name)[0]


def known_video_names(root: str) -> set[str]:
    """Normalised names of videos the library database knows about -- including the ORIGINAL name of one that was
    compressed (and maybe renamed) since."""
    out = set()
    for row in library_db.find_files(root):
        for n in (row.get('orig_name'), row.get('cur_name')):
            if n and os.path.splitext(n)[1].lower() in bz_video_exts():
                out.add(bz.skey(stem_of(n)))
    return out


def bz_video_exts() -> tuple[str, ...]:
    import downloadContent as dc
    return tuple(dc._VIDEO_EXTENSIONS)


MAX_FAIL_STREAK = 2     # downloads failing this many times in a row mean the link itself is broken: stop the run


def plan(rows: list[dict], ledger: dict, idx: bz.LibIndex, known: set[str], matches: dict | None = None,
         vids: list[dict] | None = None) -> dict:
    """Sort the folder's files into settled / already in the library / candidates to download. *matches* is
    mega_match.match() of the folder against the library's videos (*vids*): a matched file is present, however the
    library's copy is named or compressed."""
    out = {'candidates': [], 'present': 0, 'settled': 0, 'unreadable': 0, 'not_archives': 0, 'same_name': [],
           'trimmed': [], 'unmatched_videos': []}
    pairs = (matches or {}).get('pairs', {})
    if matches:
        out['unmatched_videos'] = [f"{vids[i]['folder']}/{vids[i]['file']}" for i in matches['unmatched_videos']]
    seen: dict[str, dict] = {}
    for r in sorted((r for r in rows if r['is_file']), key=lambda r: r['path']):
        if not r['name'].lower().endswith(ARCHIVE_EXTS):
            out['not_archives'] += 1
            continue
        if r['name'] == '?':
            out['unreadable'] += 1
        led = ledger['mega'].get(r['handle'])
        if led and led.get('status') in ('done', 'present', 'empty', 'not_better'):
            out['settled'] += 1
            continue
        stem = stem_of(r['name'])
        pair = pairs.get(r['handle'])
        weak = _unproven_match(stem, pair, vids, idx, ledger)
        if weak:            # the library only has a video kept for review here: this copy may be the scripts' own
            parts = r['path'].split('/')
            out['candidates'].append(dict(r, tier=parts[1] if len(parts) > 2 else '', stem=stem, replaces=weak,
                                          locked=bool(led and led.get('status') == 'locked')))
            continue
        if pair or bz.skey(stem) in known or idx.has_video(stem):
            out['present'] += 1
            entry = {'name': r['name'], 'size': r['size'], 'status': 'present', 'at': _now(), 'path': r['path']}
            if pair:
                have = f"{vids[pair['video']]['folder']}/{vids[pair['video']]['file']}"
                entry.update(matched=have, how=pair['how'])
                if pair['how'] == 'trimmed':
                    out['trimmed'].append((have, r['path']))
            ledger['mega'][r['handle']] = entry
            continue
        k = bz.skey(stem)
        if k in seen and r['name'] != '?':
            out['same_name'].append((r['path'], seen[k]['path']))
            continue
        seen[k] = r
        parts = r['path'].split('/')
        r = dict(r, tier=parts[1] if len(parts) > 2 else '', stem=stem,
                 locked=bool(led and led.get('status') == 'locked'))
        out['candidates'].append(r)
    return out


def summarize(candidates: list[dict]) -> list[tuple[str, int, int]]:
    """[(tier, files, bytes)] largest tier first."""
    agg: dict[str, list[int]] = {}
    for c in candidates:
        a = agg.setdefault(c['tier'], [0, 0])
        a[0] += 1
        a[1] += c['size']
    return sorted(((t, n, b) for t, (n, b) in agg.items()), key=lambda x: -x[2])


def choose(candidates: list[dict], tiers: list[str] | None = None, max_bytes: int | None = None) -> list[dict]:
    """The candidates to fetch: only these tiers (None = all), oldest folder path first, until *max_bytes* is used."""
    picked, total = [], 0
    for c in candidates:
        if tiers is not None and c['tier'] not in tiers:
            continue
        if max_bytes is not None and picked and total + c['size'] > max_bytes:
            continue
        picked.append(c)
        total += c['size']
    return picked


# ---------------------------------------------------------------------------
# Fetching and placing
# ---------------------------------------------------------------------------

def mega_download(url: str, dest_dir: str) -> str | None:
    """Download one MEGA link into *dest_dir* with the project's mega-get handling (login, rate-limit cooldown)."""
    import downloadContent as dc
    os.makedirs(dest_dir, exist_ok=True)
    try:
        ok = dc.download_mega(None, url, dest_dir)
    except dc.MegaRateLimitedError as e:
        raise RateLimited(str(e))
    files = [f for f in os.listdir(dest_dir) if os.path.isfile(os.path.join(dest_dir, f))]
    return os.path.join(dest_dir, files[0]) if ok and files else None


def _unproven_match(stem: str, pair: dict | None, vids: list[dict] | None, idx: bz.LibIndex, ledger: dict) -> str | None:
    """'folder/file' of the library video this Mega file matches when that video is only kept for review
    (ledger['unproven']), else None."""
    unproven = ledger.get('unproven') or {}
    if not unproven:
        return None
    if pair and vids:
        v = vids[pair['video']]
        if unproven.get(v['folder']) == v['file']:
            return f"{v['folder']}/{v['file']}"
    found = idx.find(stem)
    if found and found[1] and Path(unproven.get(found[0], '')).stem == found[1]:
        return f"{found[0]}/{unproven[found[0]]}"
    return None


def replace_unproven(base_path: str, lib: str, root: str, extracted: str, target: str, notes: list[str]) -> list[str]:
    """A Mega copy of a video kept for review (*target* = 'folder/file' under *lib*): it takes the old one's place only when
    its length fits the scripts exactly (post_videos.length_verdict 'fits') AND it is not the same video as the old one
    (downloadContent._videos_are_similar: then the library's copy, usually the AV1 encode, stays -- user's rule); the old one
    goes to .trash (journaled). Otherwise nothing changes. Returns the paths placed (relative to *lib*)."""
    import check_funscripts as cf
    import downloadContent as dc
    from creator_scripts.pize import post_videos as pv      # (not at the top: post_videos -> pize_layout -> this module)
    folder_rel, old_name = os.path.split(target)
    folder = os.path.join(lib, folder_rel)
    lengths = [d for d in (cf._funscript_duration(os.path.join(folder, f)) for f in os.listdir(folder)
                           if f.lower().endswith('.funscript')) if d]
    vids = sorted(p for p in _walk(extracted) if dc._is_video_filename(os.path.basename(p)))
    for v in vids:
        seconds = dc._video_duration(v)
        kind, why = pv.length_verdict(lengths, seconds) if (seconds and lengths) else ('unknown', 'no length to compare')
        if kind != 'fits':
            notes.append(f'{target}: the Mega copy {os.path.basename(v)} does not fit the scripts either ({why or kind}) -- '
                         'the old one stays')
            continue
        old = os.path.join(folder, old_name)
        if os.path.exists(old) and dc._videos_are_similar(old, v):
            # The same video (length, sound / frames): the library's copy -- usually the AV1 encode -- is kept, never
            # replaced by a re-download; the bot zip's scripts are already the ones used.
            notes.append(f'{target}: the Mega copy is the same video as the one kept -- the library copy stays')
            return []
        dst = os.path.join(folder, Path(old_name).stem + os.path.splitext(v)[1])
        if os.path.exists(old):
            bz._trash(base_path, old)
        shutil.move(v, dst)
        action_log.record('copy', dst=dst)
        size = os.path.getsize(dst)
        library_db.add_file(root, SCRIPT_ID, folder=library_db.rel_folder(root, folder), orig_name=os.path.basename(dst),
                            cur_name=os.path.basename(dst), orig_size=size, cur_size=size, state='downloaded')
        notes.append(f'{target}: replaced by the Mega copy, whose length fits the scripts')
        return [os.path.relpath(dst, lib)]
    return []


def _walk(root_dir: str) -> list[str]:
    return [os.path.join(dp, f) for dp, dirs, fs in os.walk(root_dir) for f in fs if not f.startswith('._')]


def place_videos(base_path: str, lib: str, root: str, idx: bz.LibIndex, extracted: str, archive_stem: str,
                 known: set[str], notes: list[str], month: str | None = None) -> list[str]:
    """Move the videos found in *extracted* beside their scripts. A video with no package yet gets
    <year>/<month>/<name>/ -- *month* ('year/month') is the one in its Mega path -- or undated/<name>/ when the path
    has none (the 'free script' tier). Never overwrites, never touches a video the library already has. Returns the package-relative paths
    placed."""
    import downloadContent as dc
    vids = sorted(p for p in _walk(extracted) if dc._is_video_filename(os.path.basename(p)))
    placed = []
    for v in vids:
        vstem, ext = os.path.splitext(os.path.basename(v))
        by_archive, by_video = idx.find(archive_stem), idx.find(vstem)
        if bz.skey(vstem) in known or idx.has_video(vstem):
            notes.append(f'{archive_stem}: its video "{vstem}" is already in the library -- not placed')
            continue
        single = len(vids) == 1
        found = by_archive or by_video
        folder_name = found[0] if found else bz.month_folder(month, archive_stem if single else vstem)
        file_stem = archive_stem if (single and by_archive) else vstem
        folder = os.path.join(lib, folder_name)
        dst = os.path.join(folder, bz.clean_filename(file_stem) + ext)
        if os.path.exists(os.path.join(folder, '.manual')):
            notes.append(f'{folder_name}: marked .manual -- video left unplaced')
            continue
        if os.path.exists(dst):
            notes.append(f'{os.path.relpath(dst, lib)} already exists -- not overwritten')
            continue
        os.makedirs(folder, exist_ok=True)
        shutil.move(v, dst)
        action_log.record('copy', dst=dst)
        size = os.path.getsize(dst)
        library_db.add_file(root, SCRIPT_ID, folder=library_db.rel_folder(root, folder), orig_name=os.path.basename(dst),
                            cur_name=os.path.basename(dst), orig_size=size, cur_size=size, state='downloaded')
        idx.add(file_stem, folder_name)
        idx.add_video(file_stem, folder_name)
        placed.append(os.path.relpath(dst, lib))
    return placed


def refresh_listing(root: str, lib: str, link: str, ledger: dict, save, rows: list[dict] | None = None) -> list[dict]:
    """List the Mega folder (one request unless *rows* are given), match it against the library's videos and remember what
    that says: the month of every video (mega_months), which pize_layout.tidy files by. Returns the rows."""
    import downloadContent as dc
    rows = rows if rows is not None else mega_public.list_folder(link)
    archives = [r for r in rows if r['is_file'] and r['name'].lower().endswith(ARCHIVE_EXTS)]
    vids = mm.library_videos(root, lib, dc._is_video_filename)
    m = mm.match(archives, vids)
    ledger['mega_months'] = mm.months_by_name(archives, vids, m)
    save()
    return rows


def sync_videos(base_path: str, lib: str, root: str, link: str, ledger: dict, save, creator_key: str, select,
                say=print, rows: list[dict] | None = None, download=None, extract=None, dry_run: bool = False) -> dict:
    """List the folder, work out what is new, let *select*(plan) pick (it returns the candidates to fetch), fetch them.
    *download*(url, dir) -> archive path and *extract*(archive, dest, creator_key) -> (ok, password) are injectable."""
    import extract_variant_archives as eva
    import downloadContent as dc
    download = download or mega_download
    extract = extract or (lambda a, d, k: eva.open_archive(a, d, k))
    os.makedirs(lib, exist_ok=True)
    rows = refresh_listing(root, lib, link, ledger, save, rows)
    idx = bz.LibIndex(lib, dc._is_video_filename)
    known = known_video_names(root)
    archives = [r for r in rows if r['is_file'] and r['name'].lower().endswith(ARCHIVE_EXTS)]
    vids = mm.library_videos(root, lib, dc._is_video_filename)
    matches = mm.match(archives, vids)
    pl = plan(rows, ledger, idx, known, matches, vids)
    save()
    res = {'plan': pl, 'chosen': 0, 'placed': [], 'locked': [], 'failed': [], 'notes': [], 'stopped': None}
    if dry_run:
        return res
    chosen = select(pl)
    res['chosen'] = len(chosen)
    scratch = os.path.join(lib, SCRATCH)
    pending = os.path.join(lib, PENDING)
    streak = 0                  # downloads failed in a row
    try:
        for n, c in enumerate(chosen, 1):
            led = ledger['mega'].get(c['handle']) or {}
            say(f'\n[{n}/{len(chosen)}] {c["path"]}  ({c["size"] / 1e6:.0f} MB)')
            archive = led.get('archive') if c['locked'] and os.path.isfile(led.get('archive') or '') else None
            if archive is None:
                shutil.rmtree(scratch, ignore_errors=True)
                try:
                    archive = download(mega_public.file_link(link, c['handle']), os.path.join(scratch, 'dl'))
                except RateLimited:
                    res['stopped'] = 'MEGA rate limited -- stopped; run again later, finished files are kept'
                    break
                if not archive:
                    ledger['mega'][c['handle']] = {'name': c['name'], 'size': c['size'], 'status': 'failed',
                                                   'at': _now(), 'path': c['path']}
                    res['failed'].append(c['path'])
                    save()
                    streak += 1
                    if streak >= MAX_FAIL_STREAK:
                        res['stopped'] = (f'{streak} downloads in a row failed through this link -- stopped instead of '
                                          'trying the rest; the next run looks for a newer link in Discord')
                        break
                    continue
                streak = 0
            out_dir = os.path.join(scratch, 'out')
            shutil.rmtree(out_dir, ignore_errors=True)
            ok, _pw = extract(archive, out_dir, creator_key)
            if not ok:
                os.makedirs(pending, exist_ok=True)
                keep = os.path.join(pending, f'{c["handle"]}{os.path.splitext(archive)[1]}')
                if os.path.abspath(archive) != os.path.abspath(keep):
                    shutil.move(archive, keep)
                ledger['mega'][c['handle']] = {'name': c['name'], 'size': c['size'], 'status': 'locked',
                                               'at': _now(), 'path': c['path'], 'archive': keep}
                res['locked'].append(c['path'])
                say('  no known password opens it -- kept in .pending-mega, retried next run')
                save()
                continue
            if c.get('replaces'):
                placed = replace_unproven(base_path, lib, root, out_dir, c['replaces'], res['notes'])
                if placed:
                    ledger['unproven'].pop(os.path.dirname(c['replaces']), None)
                status = 'done' if placed else 'not_better'
            else:
                placed = place_videos(base_path, lib, root, idx, out_dir, c['stem'], known, res['notes'],
                                      mm.path_month(c['path']) or bz.UNDATED)
                status = 'done' if placed else 'empty'
            if led.get('archive') and os.path.isfile(led['archive']):
                os.remove(led['archive'])
            ledger['mega'][c['handle']] = {'name': c['name'], 'size': c['size'], 'status': status,
                                           'at': _now(), 'path': c['path'], 'placed': placed}
            res['placed'].extend(placed)
            say(f'  -> {", ".join(placed) if placed else "nothing new inside (video already present)"}')
            save()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        if os.path.isdir(pending) and not os.listdir(pending):
            os.rmdir(pending)
    return res
