"""Mega sync engine: classify what a public MEGA folder / file link holds against what you already own, download the rest.

The counterpart of pixeldrain_sync.py for MEGA, used by the "Mega repo sync" tool (generic_tools/mega_repo_sync.py). MEGA's
listing gives a node handle, a name and a size -- no hash and no duration -- so ownership is decided like this:

  have       the node handle is recorded as done / adopted / the library database knows a file with the same ORIGINAL name
             and size (an AV1 encode keeps that record, whatever it is called or how small it got) / the AV1 compressor's log
             says it processed that original / a file of that name and size is on disk (in the target folder or anywhere
             else in the library)
  ambiguous  same name (or same name with another extension) with a different size: it may be YOUR edited or transcoded
             copy, so it is reported and never overwritten or fetched. verify_ambiguous() can settle it: it downloads
             that one node into a scratch folder and compares it with the local video using the project's duplicate logic
             (downloadContent._videos_are_similar -- length, audio, frames). The same video means the local copy stays and
             is recorded; a different video stays reported
  new        everything else -- only these are downloaded (scratch folder, size-checked, then moved in; never overwrites)
  duplicate  a new file an earlier source of the same run already lists: fetched once

Nothing is ever deleted or replaced. Outcomes are stored per MEGA node in the library database (downloader_mega_links), so a
run that is interrupted, or the next one, carries on with what is left.
"""
import os
import shutil
import time

import action_log
import folder_log
import library_db
import mega_public
import progress
import report_store

SCRIPT_ID = 'mega_repo_sync'            # also the undo-journal / folder_log name
SOURCES_KEY = 'mega_sources'            # in the creator profile: [{'url': ..., 'dest': 'subfolder'}]
SCRATCH_DIRNAME = '_mega_sync'          # '_' prefix: the pipeline's own walkers skip it
MAX_FAIL_STREAK = 2                     # downloads failing this many times in a row mean the link is broken: stop
_VIDEO_EXTS = {'.mp4', '.mkv', '.webm', '.avi', '.mov', '.m4v', '.wmv', '.ts', '.flv', '.mpg', '.mpeg'}

HAVE, AMBIGUOUS, NEW, DUPLICATE = 'have', 'ambiguous', 'new', 'duplicate'


class RateLimited(Exception):
    """MEGA asked us to slow down; the run stops and a later one carries on."""


# ---------------------------------------------------------------------------
# Sources and listing
# ---------------------------------------------------------------------------

def kind(url: str) -> str:
    """'folder' (a whole public folder), 'file' (a stand-alone file link), 'folder_file' (one file inside a folder link), or ''."""
    url = url or ''
    try:
        mega_public.parse_link(url)
    except ValueError:
        return 'file' if mega_public.is_file_link(url) else ''
    return 'folder' if mega_public.is_whole_folder(url) else 'folder_file'


def is_valid(url: str) -> bool:
    return bool(kind(url))


def safe_name(name: str) -> str:
    import pixeldrain_util
    return pixeldrain_util.safe_name(name)


def _entry(url: str, row: dict, subdir: str) -> dict:
    return {'id': row['handle'], 'name': row['name'], 'size': row['size'], 'subdir': subdir, 'path': row.get('path', row['name']),
            'url': mega_public.file_link(url, row['handle']), 'source_url': url}


def list_entries(url: str, list_folder=None, file_info=None) -> list[dict] | None:
    """The files a source holds: {id (node handle), name, size, subdir, path, url (a link mega-get takes), source_url}.
    One metadata request, nothing downloaded. None when MEGA cannot be asked or refuses. *list_folder* / *file_info* are injectable."""
    import urllib.error
    k = kind(url)
    try:
        if k == 'file':
            info = (file_info or mega_public.file_info)(url)
            return [{'id': info['handle'], 'name': info['name'], 'size': info['size'], 'subdir': '', 'path': info['name'],
                     'url': url, 'source_url': url}]
        rows = (list_folder or mega_public.list_folder)(url)
    except (mega_public.MegaRefused, ValueError, OSError, urllib.error.URLError):
        return None
    files = [r for r in rows if r['is_file'] and r['name'] != '?']
    if k == 'folder_file':
        tail = url.rsplit('/file/', 1)[-1]
        return [_entry(url, r, '') for r in files if r['handle'] == tail][:1] or None
    return [_entry(url, r, os.sep.join(r['path'].split('/')[1:-1])) for r in sorted(files, key=lambda r: r['path'])]


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def _ready(root: str) -> None:
    report_store.root_for(root)         # registers the downloader tables (downloader_mega_links is v7)


def get_link(root: str, handle: str) -> dict | None:
    _ready(root)
    with library_db.db(root) as con:
        row = con.execute('SELECT * FROM downloader_mega_links WHERE handle=?', (handle,)).fetchone()
    return dict(row) if row else None


def upsert_link(root: str, handle: str, **fields) -> None:
    _ready(root)
    cols = ['handle'] + list(fields) + ['updated_at']
    vals = [handle] + list(fields.values()) + [library_db._now()]
    updates = ', '.join(f'{c}=excluded.{c}' for c in cols[1:])
    with library_db.db(root, write=True) as con:
        con.execute(f'INSERT INTO downloader_mega_links({",".join(cols)}) VALUES({",".join("?" * len(cols))}) '
                    f'ON CONFLICT(handle) DO UPDATE SET {updates}', vals)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

def _stem(name: str) -> str:
    return os.path.splitext(name)[0].casefold()


def _is_video(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in _VIDEO_EXTS


class LibraryNames:
    """Every file under the library root by name -> [(path, size)], built once per plan (one walk, a stat per file).
    Lets a file that was moved to another folder still be recognised. Skips .trash, .library-data and our scratch folders."""

    def __init__(self, root: str):
        self.by_name: dict[str, list[tuple[str, int]]] = {}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in library_db.SKIP_DIRNAMES and not d.startswith('_mega_sync')
                           and not d.startswith('_pixeldrain_sync')]
            for f in filenames:
                p = os.path.join(dirpath, f)
                try:
                    self.by_name.setdefault(f.casefold(), []).append((p, os.path.getsize(p)))
                except OSError:
                    continue

    def find(self, name: str) -> list[tuple[str, int]]:
        return self.by_name.get(name.casefold(), [])


def classify(root: str, dest_folder: str, remote: dict, names: LibraryNames | None = None) -> tuple[str, str, dict]:
    """(verdict, reason, extra) for one remote file. Read-only. extra['local'] / extra['local_path'] name the local file that
    proves ownership (for the adoption record)."""
    rid, name, size = remote['id'], safe_name(remote['name']), remote.get('size')
    link = get_link(root, rid)
    if link and link['status'] in ('done', 'adopted'):
        return HAVE, 'recorded as ' + link['status'], {}
    rows = [r for r in library_db.find_files(root, orig_name=name) if size is not None and r['orig_size'] == size]
    if rows:
        r = rows[0]
        return HAVE, 'the library records a file with this original name and size', {
            'local': r['cur_name'], 'file_id': r['id'], 'local_path': os.path.join(root, r['folder'], r['cur_name'])}

    on_disk = os.path.join(dest_folder, name)
    if os.path.isfile(on_disk) and (size is None or os.path.getsize(on_disk) == size):
        return HAVE, 'already on disk with the same size', {'local': name, 'local_path': on_disk}

    for rec in folder_log.read(dest_folder):
        if rec.get('script') != 'compress_library' or rec.get('status') != 'compressed':
            continue
        if rec.get('file') == name or (rec.get('file') and _stem(rec['file']) == _stem(name)):
            local = rec.get('final_file') or rec.get('file')
            if size is not None and rec.get('original_size') == size:
                return HAVE, 'the AV1 compressor already processed this original', \
                    {'local': local, 'local_path': os.path.join(dest_folder, local)}
            return AMBIGUOUS, 'the AV1 compressor processed a file of this name but its size does not match', \
                {'local': local, 'local_path': os.path.join(dest_folder, local)}

    if os.path.isfile(on_disk):
        return AMBIGUOUS, 'same name on disk but a different size (edited or transcoded in place?)', \
            {'local': name, 'local_path': on_disk}

    if os.path.isdir(dest_folder):
        for other in os.listdir(dest_folder):
            if _is_video(other) and _is_video(name) and _stem(other) == _stem(name) and other != name:
                return AMBIGUOUS, f'same name with a different extension on disk ({other})', \
                    {'local': other, 'local_path': os.path.join(dest_folder, other)}

    if names is not None:       # the same file filed in another folder of the library
        elsewhere = names.find(name)
        same = [p for p, s in elsewhere if size is not None and s == size]
        if same:
            return HAVE, f'the same file is in {os.path.relpath(os.path.dirname(same[0]), root) or "the library root"}', \
                {'local': os.path.basename(same[0]), 'local_path': same[0]}
        if elsewhere:
            return AMBIGUOUS, 'same name elsewhere in the library but a different size', \
                {'local': os.path.basename(elsewhere[0][0]), 'local_path': elsewhere[0][0]}
    return NEW, 'not found locally', {}


def plan(root: str, base_path: str, sources: list[dict], lister=None) -> list[dict]:
    """Classify every file of every source. Items: {source, dest_folder, remote, verdict, reason, extra}.
    A source that cannot be read yields one item with verdict 'unreadable'."""
    _ready(root)
    lister = lister or list_entries
    names = LibraryNames(root)
    items, claimed = [], set()
    for src in sources:
        dest_folder = os.path.join(base_path, src.get('dest', ''))
        progress.live(f'  listing {src["url"][:60]}...')
        remotes = lister(src['url'])
        progress.clear()
        if remotes is None:
            items.append({'source': src, 'verdict': 'unreadable', 'reason': 'could not list this source'})
            continue
        for n, remote in enumerate(remotes, 1):
            progress.live(f'  checking what you already have... {n}/{len(remotes)}')
            folder = os.path.join(dest_folder, *[safe_name(p) for p in remote.get('subdir', '').split(os.sep) if p])
            verdict, reason, extra = classify(root, folder, remote, names)
            if verdict == NEW:
                key = (safe_name(remote['name']).casefold(), remote.get('size'))
                if key in claimed:
                    verdict, reason = DUPLICATE, 'also listed by an earlier source; fetched once from that one'
                claimed.add(key)
            items.append({'source': src, 'dest_folder': folder, 'remote': remote,
                          'verdict': verdict, 'reason': reason, 'extra': extra})
        progress.clear()
    return items


def summarize(items: list[dict]) -> dict:
    out = {HAVE: 0, AMBIGUOUS: 0, NEW: 0, DUPLICATE: 0, 'unreadable': 0}
    for it in items:
        out[it['verdict']] += 1
    return out


def print_plan(items: list[dict], counts: dict) -> None:
    for it in items:
        if it['verdict'] == 'unreadable':
            print(f'  ? {it["source"]["url"]}: {it["reason"]}')
        elif it['verdict'] != HAVE:
            mark = {NEW: '+', DUPLICATE: '='}.get(it['verdict'], '!')
            print(f'  {mark} {it["remote"]["name"]}: {it["reason"]}')
    print(f'  new: {counts[NEW]}   already have: {counts[HAVE]}   ambiguous (left alone): {counts[AMBIGUOUS]}'
          + (f'   duplicates across sources: {counts[DUPLICATE]}' if counts[DUPLICATE] else '')
          + (f'   unreadable sources: {counts["unreadable"]}' if counts['unreadable'] else ''))


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------

def adopt(root: str, it: dict, now: str, status: str = 'adopted') -> None:
    """Remember a file we already own so later runs find it by node handle without re-checking. Never touches the file."""
    remote, dest_folder, extra = it['remote'], it['dest_folder'], it['extra']
    path = extra.get('local_path')
    fid = extra.get('file_id')
    if fid is None and path and os.path.isfile(path):
        rows = [r for r in library_db.find_files(root, folder=library_db.rel_folder(root, os.path.dirname(path)),
                                                 cur_name=os.path.basename(path))]
        if rows:
            fid = rows[0]['id']
        else:
            cur = os.path.getsize(path)
            smaller = remote.get('size') and cur < remote['size'] and _is_video(path)
            fid = library_db.add_file(
                root, SCRIPT_ID, folder=library_db.rel_folder(root, os.path.dirname(path)),
                orig_name=safe_name(remote['name']), cur_name=os.path.basename(path), orig_size=remote.get('size'),
                cur_size=cur, state='compressed' if smaller else 'downloaded')
    upsert_link(root, remote['id'], source_url=it['source']['url'], path=remote.get('path'), name=remote['name'],
                size=remote.get('size'), status=status, file_id=fid, last_attempt=now)


# ---------------------------------------------------------------------------
# Downloading
# ---------------------------------------------------------------------------

def fetch_to_scratch(remote: dict, scratch_root: str) -> tuple[str | None, str]:
    """Download one node into a scratch folder (login, shared rate-limit cooldown and error logging are the downloader's own).
    (path, reason); path None on failure. Raises RateLimited when MEGA asks us to slow down. The caller removes the folder."""
    import downloadContent as dc
    scratch = os.path.join(scratch_root, SCRATCH_DIRNAME, '.scratch', safe_name(str(remote['id'])))
    shutil.rmtree(scratch, ignore_errors=True)
    os.makedirs(scratch, exist_ok=True)
    try:
        ok = dc.download_mega(None, remote['url'], scratch)
    except dc.MegaRateLimitedError as e:
        raise RateLimited(str(e))
    finally:
        dc._clear_status()
    files = [f for f in os.listdir(scratch) if os.path.isfile(os.path.join(scratch, f)) and not f.endswith('.part')]
    if not ok or not files:
        return None, 'download failed'
    got = os.path.join(scratch, files[0])
    if remote.get('size') and os.path.getsize(got) != remote['size']:
        return None, f'size mismatch (expected {remote["size"]}, got {os.path.getsize(got)})'
    return got, 'ok'


def _clean_scratch(base_path: str) -> None:
    shutil.rmtree(os.path.join(base_path, SCRATCH_DIRNAME), ignore_errors=True)


def download_file(remote: dict, dest_dir: str, base_path: str) -> tuple[str | None, str]:
    """Download one node into *dest_dir* under its real name; never overwrites. (final_path, reason)."""
    try:
        got, why = fetch_to_scratch(remote, base_path)
        if got is None:
            return None, why
        os.makedirs(dest_dir, exist_ok=True)
        final = os.path.join(dest_dir, safe_name(remote['name']))
        if os.path.exists(final):
            stem, ext = os.path.splitext(final)
            final = f'{stem} ({safe_name(str(remote["id"]))[:12]}){ext}'
        shutil.move(got, final)
        return final, 'ok'
    finally:
        shutil.rmtree(os.path.join(base_path, SCRATCH_DIRNAME, '.scratch', safe_name(str(remote['id']))), ignore_errors=True)


def verify_ambiguous(root: str, base_path: str, items: list[dict], fetch=None, similar=None, say=print) -> dict:
    """Settle ambiguous VIDEOS with the project's duplicate logic: download that one node to scratch, compare it with the local
    video. The same video -> the item becomes HAVE (local copy stays, nothing moved or replaced; recorded on execute/adopt);
    a different video stays ambiguous with that reason. Stops at a rate limit (the rest stay ambiguous). Returns counts."""
    import downloadContent as dc
    fetch = fetch or fetch_to_scratch
    similar = similar or dc._videos_are_similar
    res = {'same': 0, 'different': 0, 'skipped': 0}
    todo = [it for it in items if it['verdict'] == AMBIGUOUS and _is_video(it['remote']['name'])
            and it['extra'].get('local_path') and os.path.isfile(it['extra']['local_path'])]
    res['skipped'] = sum(1 for it in items if it['verdict'] == AMBIGUOUS) - len(todo)
    streak = 0
    try:
        for n, it in enumerate(todo, 1):
            remote = it['remote']
            say(f'  [{n}/{len(todo)}] comparing {remote["name"]} ({progress.size(remote.get("size"))}) with {it["extra"]["local_path"]}')
            try:
                got, why = fetch(remote, base_path)
            except RateLimited:
                say('  MEGA asked us to slow down -- the rest stay ambiguous')
                break
            if got is None:
                say(f'  could not fetch it ({why})')
                streak += 1
                if streak >= MAX_FAIL_STREAK:
                    say('  stopping: downloads keep failing')
                    break
                continue
            streak = 0
            try:
                if similar(it['extra']['local_path'], got):
                    it['verdict'], it['reason'] = HAVE, 'same video as your local copy (length / audio / frames); local copy kept'
                    res['same'] += 1
                else:
                    it['reason'] = 'same name but a DIFFERENT video from your local copy -- both left as they are'
                    res['different'] += 1
            finally:
                shutil.rmtree(os.path.dirname(got), ignore_errors=True)
    finally:
        _clean_scratch(base_path)
    return res


def execute(root: str, base_path: str, items: list[dict], download=None) -> dict:
    """Adopt what we already have and download what is new. Resumable: each file's outcome is recorded as it finishes."""
    download = download or download_file
    result = {'adopted': 0, 'downloaded': 0, 'failed': 0, 'stopped': None}
    now = time.strftime('%Y-%m-%dT%H:%M:%S')
    todo = [it for it in items if it['verdict'] == NEW]
    if todo:
        progress.say(f'  downloading {len(todo)} new file(s), {progress.size(sum(it["remote"].get("size") or 0 for it in todo))} in total')
    n_done = streak = 0
    action_log.start(SCRIPT_ID, base_path, journal=SCRIPT_ID)
    try:
        for it in items:
            if it['verdict'] == HAVE:
                adopt(root, it, now)
                result['adopted'] += 1
            elif it['verdict'] == NEW:
                remote, rel = it['remote'], library_db.rel_folder(root, it['dest_folder'])
                upsert_link(root, remote['id'], source_url=it['source']['url'], path=remote.get('path'), name=remote['name'],
                            size=remote.get('size'), status='pending', first_attempt=now, last_attempt=now)
                n_done += 1
                progress.say(f'  [{n_done}/{len(todo)}] {remote["name"]} ({progress.size(remote.get("size"))})')
                try:
                    path, why = download(remote, it['dest_folder'], base_path)
                except RateLimited:
                    upsert_link(root, remote['id'], status='failed')
                    result['stopped'] = 'MEGA rate limited -- stopped; run again later, finished files are kept'
                    break
                if path is None:
                    upsert_link(root, remote['id'], status='failed')
                    progress.say(f'  FAILED ({why}): {remote["name"]}')
                    result['failed'] += 1
                    streak += 1
                    if streak >= MAX_FAIL_STREAK:
                        result['stopped'] = f'{streak} downloads in a row failed -- stopped instead of trying the rest'
                        break
                    continue
                streak = 0
                action_log.record('create_marker', path=path)
                fid = library_db.add_file(root, SCRIPT_ID, folder=rel, orig_name=os.path.basename(path),
                                          cur_name=os.path.basename(path), orig_size=remote.get('size'),
                                          cur_size=os.path.getsize(path), state='downloaded')
                upsert_link(root, remote['id'], status='done', file_id=fid)
                result['downloaded'] += 1
    finally:
        action_log.finish()
        _clean_scratch(base_path)
    return result


def resolve_root(base_path: str) -> str:
    """The library root for base_path, declaring one (and importing old logs) when it has none yet."""
    return folder_log.ensure_library(base_path)
