"""Merge the scripts from a funscript-bot zip into a creator's flat package library, a little at a time.

Pize's Discord bot hands out one zip of every script the member's tier may have. It is laid out per release, not per
video folder of the library:

    2026/<month>/<video name>/<variant>/<video name>[.axis].funscript
    2026/<month>/<video name>/<video name>[.axis].funscript                (a video with only one script set)
    2026/<month>/<video name>/（Soothing）/<video name>（Soothing）/<video name>.roll.funscript   (doubled folder)
    <video name>/<video name>.funscript                                    (the free-script collection, no year)

while the library keeps one flat folder per video and puts the variant in the file name:

    _pixeldrain/<video name>/<video name>.mp4
    _pixeldrain/<video name>/<video name>(medium).funscript, <video name>(medium).pitch.funscript, ...

This module reads the zip's central directory (no extraction), skips every entry it has already imported (a ledger
keyed by the entry's path + CRC), and hands the rest, grouped by video, to the pixeldrain_archives helpers (_folder_sets, _put, _move, _soft_delete) --
the same journaled file operations the pixeldrain flow uses. A variant already there is replaced (old copy to
.trash), never silently overwritten.

The variant tag is the variant folder's name, exactly ('(exciting)', '(Stimulating)', '(hight)' -- nothing is mapped
or merged; only the brackets are made plain ASCII). The same variant already in a package -- found ignoring invisible
characters and capitals -- is replaced by the bot's version (the old file goes to .trash, so undo restores it).
"""
import json
import os
import re
import shutil
import unicodedata
import urllib.request
import zipfile
from pathlib import Path


# Axis suffixes of a multi-axis script. The first five are the project-wide set; Lnip/Rnip/raw appear in Pize's
# library and bot zip (not in pixeldrain_archives._AXIS_SUFFIXES, which is shared by older tools, so kept local).
AXES = ('.surge', '.pitch', '.roll', '.twist', '.sway', '.Lnip', '.Rnip', '.raw')
_TAG_TAIL = re.compile(r'[(（]([^()（）]*)[)）]\s*$')
_YEAR = re.compile(r'^\d{4}$')
_MONTH = re.compile(r'^(\d{1,2}|\?)$')
SCRATCH = '.scratch-botzip'


def _strip_invisible(text: str) -> str:
    return ''.join(c for c in unicodedata.normalize('NFKC', text) if unicodedata.category(c) != 'Cf')


def exact_tag(raw: str) -> str:
    """The variant folder's own name as a tag: '(\u200cmedium)' stays '(\u200cmedium)', '（Moderate）' -> '(Moderate)'.
    Nothing is mapped, merged or re-cased -- the tag IS the folder name (only the brackets are made plain)."""
    inner = raw.strip()
    return f'({inner})' if inner else ''


def tag_key(tag: str) -> str:
    """What two spellings of one tag share: '(‌medium)', '（Medium）' and '(medium)' all give 'medium'."""
    t = ' '.join(_strip_invisible(tag).split())
    if t.startswith('(') and t.endswith(')'):
        t = t[1:-1]
    return ' '.join(t.split()).casefold()


def skey(name: str) -> str:
    """Strict name key: width/case folded, invisible characters dropped, whitespace collapsed -- punctuation KEPT, so
    'ホシノ' and 'ホシノ＋' stay two videos. Used wherever a wrong match means a video is not fetched or is dropped."""
    return ' '.join(_strip_invisible(name).casefold().split())


def norm(name: str) -> str:
    """Name for matching a video across spellings: full-width folded, invisible characters and punctuation dropped."""
    return re.sub(r'[\W_]+', '', _strip_invisible(name).casefold())


def split_axis(base: str) -> tuple[str, str]:
    for sfx in AXES:
        if base.endswith(sfx):
            return base[: -len(sfx)], sfx
    return base, ''


def parse_entry(name: str) -> dict | None:
    """Break one zip path into {stem, tag, axis, month}. None for anything that is not a funscript."""
    if not name.lower().endswith('.funscript') or any(p == '__MACOSX' for p in name.split('/')):
        return None
    parts = name.split('/')
    file, dirs = parts[-1], parts[:-1]
    if file.startswith('._'):
        return None
    month = None
    if len(dirs) >= 3 and _YEAR.match(dirs[0]) and _MONTH.match(dirs[1]):
        month = f'{dirs[0]}/{dirs[1]}'
        dirs = dirs[2:]
    stem, axis = split_axis(file[: -len('.funscript')])
    tag = ''
    if len(dirs) >= 2:            # <video folder>/<variant folder>[/<video folder + variant again>]/<file>
        m = _TAG_TAIL.search(dirs[1])
        if m:
            tag = exact_tag(m.group(1))
    if not stem:
        return None
    return {'stem': stem, 'tag': tag, 'axis': axis, 'month': month}


def clean_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip().rstrip('.')
    return name or 'unnamed'


# ---------------------------------------------------------------------------
# The library: which package folder does a video's script belong in?
# ---------------------------------------------------------------------------

CURRENT = 'current'


def month_folder(month: str | None, stem: str) -> str:
    """Where a brand-new video's folder goes, relative to the library: <year>/<month>/<video>, the bot zip's layout
    (year and month spelled as the zip spells them, e.g. 2026/4). The month is the bot zip's to give: a video it has
    not filed yet waits in current/<video>/ and is moved out by import_zip once the zip does file it."""
    name = clean_filename(stem)
    if not month:
        return os.path.join(CURRENT, name)
    return os.path.join(*[clean_filename(p) for p in month.split('/')], name)


class LibIndex:
    """Package folders under the library dir, found by package name or by the name of a video inside.

    A package is any folder that directly holds a video or a script, at any depth, so both the flat layout
    (<lib>/<video>/) and the bot's (<lib>/<year>/<month>/<video>/) are found. Folders are named by their path
    relative to the library."""

    def __init__(self, lib: str, is_video):
        self.lib = lib
        self._is_video = is_video
        self.by_package: dict[str, str] = {}
        self.by_video: dict[str, tuple[str, str]] = {}
        self.video_keys: set[str] = set()
        if not os.path.isdir(lib):
            return
        for dp, dirs, files in os.walk(lib):
            dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not d.startswith('_'))
            if dp == lib:
                continue
            vids = sorted(f for f in files if self._is_video(f))
            if not vids and not any(f.lower().endswith('.funscript') for f in files):
                continue
            rel = os.path.relpath(dp, lib)
            self.by_package.setdefault(norm(os.path.basename(dp)), rel)
            for f in vids:
                self.by_video.setdefault(norm(Path(f).stem), (rel, Path(f).stem))
                self.video_keys.add(skey(Path(f).stem))

    def find(self, stem: str) -> tuple[str, str | None] | None:
        """(package folder, the stem of the video already there or None) for a script stem, or None if new."""
        k = norm(stem)
        if k in self.by_video:
            folder, vstem = self.by_video[k]
            return folder, vstem
        if k in self.by_package:
            return self.by_package[k], None
        return None

    def has_video(self, stem: str) -> bool:
        """True when a video of exactly this name (strict key) is in some package."""
        return skey(stem) in self.video_keys

    def refresh(self, old: str, new: str) -> None:
        """A package folder moved from *old* to *new*: point every name that led to it at the new place."""
        self.by_package = {k: (new if v == old else v) for k, v in self.by_package.items()}
        self.by_video = {k: ((new, s) if f == old else (f, s)) for k, (f, s) in self.by_video.items()}

    def add_video(self, stem: str, folder: str) -> None:
        self.video_keys.add(skey(stem))
        self.by_video.setdefault(norm(stem), (folder, stem))

    def add(self, stem: str, folder: str) -> None:
        self.by_package.setdefault(norm(stem), folder)


# ---------------------------------------------------------------------------
# "Same script" -- with a little tolerance
# ---------------------------------------------------------------------------
#
# The bot's copy of a script the library already has is not byte- or point-identical: same number of actions, but
# times a few ms off (measured: at most 9 ms) and positions off by 1. Genuinely different variants of one video
# differ by 10+ position units. So "same" here is: equal action count, every time within AT_TOL ms and every
# position within POS_TOL.

AT_TOL = 15
POS_TOL = 2
_ACTIONS: dict[tuple, list | None] = {}


def load_actions(path: str) -> list[tuple[int, int]] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_size, st.st_mtime_ns)
    if key not in _ACTIONS:
        try:
            with open(path, 'r', encoding='utf-8') as f:
                _ACTIONS[key] = [(int(a['at']), int(a['pos'])) for a in json.load(f)['actions']]
        except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError):
            _ACTIONS[key] = None
    return _ACTIONS[key]


def actions_close(a: list, b: list) -> bool:
    return (len(a) == len(b) and all(abs(x[0] - y[0]) <= AT_TOL and abs(x[1] - y[1]) <= POS_TOL
                                     for x, y in zip(a, b)))


def same_script(path_a: str, path_b: str) -> bool:
    a, b = load_actions(path_a), load_actions(path_b)
    return a is not None and b is not None and actions_close(a, b)


def same_set(a: dict[str, str], b: dict[str, str]) -> bool:
    """One variant's scripts ({axis: path}) are the same variant: the main scripts match -- or, with no main on
    either side, every axis they share does."""
    if '' in a or '' in b:
        return '' in a and '' in b and same_script(a[''], b[''])
    common = set(a) & set(b)
    return bool(common) and all(same_script(a[x], b[x]) for x in common)


def fingerprint(data: bytes) -> str | None:
    """A coarse identity for a script that survives the bot's tiny jitter: action count + length in seconds."""
    try:
        acts = json.loads(data)['actions']
        return f'{len(acts)}:{round(max(int(a["at"]) for a in acts) / 1000)}'
    except (ValueError, KeyError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------

def new_ledger() -> dict:
    """scripts: zip entry -> what was placed; mega: node handle -> outcome; settings: remembered zip/link."""
    return {'scripts': {}, 'mega': {}, 'settings': {}}


def load_ledger(path: str) -> dict:
    ledger = new_ledger()
    try:
        with open(path, 'r', encoding='utf-8') as f:
            loaded = json.load(f)
        for k in ledger:
            ledger[k] = loaded.get(k) or {}
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        raise RuntimeError(f'{path} is unreadable ({e}); fix or move it rather than start over, or every script and '
                           'video would be processed again') from e
    return ledger


def save_ledger(path: str, ledger: dict) -> None:
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(ledger, f, ensure_ascii=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Getting the zip
# ---------------------------------------------------------------------------

def download_zip(url: str, dest: str, say=print) -> str:
    """Fetch the bot's download link (a signed, short-lived plain https link) to *dest*."""
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    tmp = dest + '.part'
    with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, 'wb') as f:
        total = int(resp.headers.get('Content-Length') or 0)
        done = 0
        while chunk := resp.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
    os.replace(tmp, dest)
    say(f'  downloaded {done / 1e6:.1f} MB' + (f' of {total / 1e6:.1f} MB' if total else ''))
    return dest


# ---------------------------------------------------------------------------
# The import itself
# ---------------------------------------------------------------------------

def plan(zip_path: str, ledger: dict) -> dict:
    """Classify every zip entry against the ledger without touching the library.
    Returns {'new': {stem: [(info, parsed)]}, 'unchanged': n, 'changed': [entry], 'ignored': n}.
    An entry the ledger knows is unchanged when its CRC matches, or -- the bot may jitter a script slightly between
    downloads -- when its fingerprint (action count + length) does."""
    out = {'new': {}, 'unchanged': 0, 'changed': [], 'ignored': 0}
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            parsed = parse_entry(info.filename)
            if parsed is None:
                out['ignored'] += 1
                continue
            prev = ledger['scripts'].get(info.filename)
            if prev is None:
                out['new'].setdefault(parsed['stem'], []).append((info, parsed))
            elif prev.get('crc') == info.CRC or prev.get('fp') == fingerprint(zf.read(info)):
                out['unchanged'] += 1
            else:
                out['changed'].append(info.filename)
    return out


# Order variants of one video are placed in, so which spelling survives when two are identical never depends on the
# alphabet: the intensity words Pize uses, strongest first, then anything else by name.
_TAG_ORDER = ('exciting', 'stimulating', 'hight', 'high', 'medium', 'moderate', 'soothing')


def _tag_rank(tag: str) -> tuple:
    k = tag_key(tag)
    return (0, -1, '') if not k else (1, _TAG_ORDER.index(k) if k in _TAG_ORDER else len(_TAG_ORDER), k)


def _trash(base_path: str, path: str) -> None:
    """Move *path* to .trash and journal it. Unlike action_log.soft_delete this never overwrites an earlier trashed
    file of the same name (a file replaced twice in one run would otherwise lose its original for good)."""
    import action_log
    dest = action_log.trash_path(base_path, path)
    base, n = dest, 1
    while os.path.exists(dest):
        n += 1
        dest = f'{base}.{n}'
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    os.rename(path, dest)
    action_log.record('soft_delete', orig_path=path, trash_path=dest)


def _replace_set(pa, base_path: str, folder: str, file_stem: str, old: dict[str, str], new: dict[str, str],
                 tag: str) -> int:
    """Put the bot's *new* variant set in place of *old* (the same variant already in the folder). Old files go to
    .trash (undo brings them back); old axes the bot has no counterpart for are kept, renamed to the tag's new
    spelling so the set stays together. Returns files replaced."""
    n = 0
    for axis, path in new.items():
        dst = os.path.join(folder, f'{file_stem}{tag}{axis}.funscript')
        if axis in old and os.path.exists(old[axis]):
            _trash(base_path, old[axis])
            n += 1
        elif os.path.exists(dst):
            _trash(base_path, dst)
            n += 1
        pa._put(base_path, path, dst, True)
    for axis, p in old.items():
        if axis not in new and os.path.exists(p):
            dst = os.path.join(folder, f'{file_stem}{tag}{axis}.funscript')
            if os.path.normcase(dst) != os.path.normcase(p) and not os.path.exists(dst):
                pa._move(p, dst)
    return n


def _place_sets(pa, base_path: str, folder: str, file_stem: str, sets: dict, notes: list[str]) -> tuple[int, int, int]:
    """Put each incoming variant set (tag = the bot's folder name) into *folder*.
    Returns (files added, files replaced, files merged away).

    - variants with identical scripts (tolerant comparison) are merged into one: the first in exciting > medium >
      soothing order stays, the others are dropped -- and so is any older copy of a dropped variant in the folder;
    - the same variant already there (same tag ignoring invisible characters/capitals) is replaced by the bot's;
    - a set matching YOUR untagged scripts replaces them, under the variant's name;
    - otherwise it is added."""
    added = replaced = merged = 0
    kept: list[tuple[str, dict]] = []
    dropped: list[tuple[str, str]] = []
    for tag in sorted(sets, key=_tag_rank):
        s = sets[tag]
        keeper = next((k for k, ks in kept if same_set(ks, s)), None)
        if keeper is None:
            kept.append((tag, s))
        else:
            dropped.append((tag, keeper))
    for tag, s in kept:
        existing = pa._folder_sets(folder, file_stem) if os.path.isdir(folder) else {}
        key = tag_key(tag)
        same = next((t for t in existing if tag_key(t) == key), None)
        if same is None and tag and '' in existing and same_set(existing[''], s):
            same = ''
            notes.append(f'{file_stem}: your untagged scripts are the {tag} variant -- renamed')
        if same is not None:
            replaced += _replace_set(pa, base_path, folder, file_stem, existing[same], s, tag)
            continue
        for axis, path in s.items():
            dst = os.path.join(folder, f'{file_stem}{tag}{axis}.funscript')
            if os.path.exists(dst):
                _trash(base_path, dst)                  # a file of this name that no set claimed: the bot's wins
                replaced += 1
            else:
                added += 1
            pa._put(base_path, path, dst, True)
    for tag, keeper in dropped:
        notes.append(f'{file_stem}{tag} is identical to {file_stem}{keeper} -- merged into {keeper}')
        existing = pa._folder_sets(folder, file_stem) if os.path.isdir(folder) else {}
        old = next((t for t in existing if tag_key(t) == tag_key(tag)), None)
        if old is not None and old != '' and tag_key(old) != tag_key(keeper):
            for p in existing[old].values():
                if os.path.exists(p):
                    _trash(base_path, p)
                    merged += 1
    return added, replaced, merged


# Tables other tools key by a path under the library root, and the column that holds it. A table that does not exist
# yet (its tool never ran here) has nothing to move. (library_db.py is a shared copy kept identical to the AV1
# compressor's, so this lives here.)
_PATH_TABLES = (('av1compressor_verify_checkpoint', 'enc'), ('av1compressor_verify_large', 'enc'))


def move_folder_in_db(root: str, old_rel: str, new_rel: str, updated_by: str) -> int:
    """Follow a folder moved on disk (old_rel -> new_rel, relative to *root*): its files and runs rows, and every
    compressor checkpoint of a file under it, now point at the new place. Returns the files rows moved."""
    import library_db
    prefix = old_rel + os.sep
    with library_db.db(root, write=True) as con:
        n = con.execute('UPDATE files SET folder=?, updated_by=?, updated_at=? WHERE folder=?',
                        (new_rel, updated_by, library_db._now(), old_rel)).rowcount
        con.execute('UPDATE runs SET folder=? WHERE folder=?', (new_rel, old_rel))
        have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, col in _PATH_TABLES:
            if table in have:
                con.execute(f'UPDATE {table} SET {col}=? || substr({col}, ?) WHERE substr({col}, 1, ?)=?',
                            (new_rel + os.sep, len(prefix) + 1, len(prefix), prefix))
    return n


def _relocate(base_path: str, lib: str, root: str | None, old: str, new: str, notes: list[str]) -> str:
    """Move a package folder from *old* to *new* (relative to *lib*), journaled so undo moves it back, and follow it in
    the library database. Returns the folder the package is in afterwards."""
    import action_log
    import library_db
    src, dst = os.path.join(lib, old), os.path.join(lib, new)
    if os.path.exists(dst):
        notes.append(f'{old}: cannot move to {new} -- that folder exists; left in place')
        return old
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.rename(src, dst)
    action_log.record('rename', old_path=src, new_path=dst)
    if root:
        move_folder_in_db(root, library_db.rel_folder(root, src), library_db.rel_folder(root, dst), 'pize_bot_mega_sync')
    notes.append(f'{old} -> {new} (the zip has filed it)')
    return new


def import_zip(base_path: str, lib: str, zip_path: str, ledger: dict, save, pa, dry_run: bool = False,
               say=print, root: str | None = None) -> dict:
    """Place every script of *zip_path* that the ledger has not seen. *pa* is the pixeldrain_archives module (its
    place_scripts does the placing); *save*() persists the ledger after each video so Ctrl+C loses nothing.
    Returns counts plus 'notes' (things worth reading)."""
    import downloadContent as dc
    p = plan(zip_path, ledger)
    res = {'videos': len(p['new']), 'entries': sum(len(v) for v in p['new'].values()), 'unchanged': p['unchanged'],
           'changed': p['changed'], 'ignored': p['ignored'], 'new_folders': 0, 'existing_folders': 0,
           'added': 0, 'replaced': 0, 'merged': 0, 'manual': [], 'notes': []}
    if not p['new']:
        return res
    os.makedirs(lib, exist_ok=True)
    idx = LibIndex(lib, dc._is_video_filename)
    scratch = os.path.join(lib, SCRATCH)
    zf = zipfile.ZipFile(zip_path)
    try:
        for n, (stem, items) in enumerate(sorted(p['new'].items()), 1):
            found = idx.find(stem)
            month = next((parsed['month'] for _, parsed in items if parsed['month']), None)
            folder_name = found[0] if found else month_folder(month, stem)
            file_stem = (found[1] if found and found[1] else None) or stem
            if found and month and folder_name.split(os.sep)[0] == CURRENT:
                target = month_folder(month, os.path.basename(folder_name))
                if dry_run:
                    res['notes'].append(f'{folder_name} would move to {target}')
                else:
                    moved = _relocate(base_path, lib, root, folder_name, target, res['notes'])
                    idx.refresh(folder_name, moved)
                    folder_name = moved
            folder = os.path.join(lib, folder_name)
            res['existing_folders' if found else 'new_folders'] += 1
            if os.path.exists(os.path.join(folder, '.manual')):
                res['manual'].append(folder_name)
                continue
            if dry_run:
                continue
            sets: dict[str, dict[str, str]] = {}
            shutil.rmtree(scratch, ignore_errors=True)
            os.makedirs(scratch)
            fps = {}
            for i, (info, parsed) in enumerate(items):
                tag = parsed['tag']
                axes = sets.setdefault(tag, {})
                if parsed['axis'] in axes:
                    res['notes'].append(f'{stem}: {info.filename} repeats {tag or "the main script set"}'
                                        f'{parsed["axis"]} -- first copy kept')
                    continue
                path = os.path.join(scratch, f'{i}.funscript')
                data = zf.read(info)
                with open(path, 'wb') as dst:
                    dst.write(data)
                fps[info.filename] = fingerprint(data)
                axes[parsed['axis']] = path
            os.makedirs(folder, exist_ok=True)
            idx.add(stem, folder_name)
            added, replaced, merged = _place_sets(pa, base_path, folder, file_stem, sets, res['notes'])
            res['added'] += added
            res['replaced'] += replaced
            res['merged'] += merged
            for info, parsed in items:
                ledger['scripts'][info.filename] = {'crc': info.CRC, 'fp': fps.get(info.filename), 'folder': folder_name,
                                                    'stem': stem, 'tag': parsed['tag'], 'axis': parsed['axis']}
            save()
            if n % 100 == 0:
                say(f'  ... {n}/{len(p["new"])} videos')
    finally:
        zf.close()
        shutil.rmtree(scratch, ignore_errors=True)
    return res
