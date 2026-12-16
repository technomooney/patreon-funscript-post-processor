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
keyed by the entry's path + CRC), and places the rest, grouped by video, with the journaled file operations of package_scripts. A variant already there is replaced (old copy to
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

from creator_scripts.pize import package_scripts as ps


# Axis suffixes of a multi-axis script. The first five are the project-wide set; Lnip/Rnip/raw appear in Pize's
# library and bot zip (kept local: extract_variant_archives' list is shared by older tools).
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


def package_dir(name: str) -> bool:
    """Can a folder of this name hold packages? Not dot or underscore folders (.trash, scratch, _reports, _patreon_data)."""
    return not name.startswith(('.', '_'))


def walk_packages(lib: str):
    """os.walk over *lib* below its top, sorted, into package-holding folders only (package_dir): (dirpath, files)."""
    for dp, dirs, files in os.walk(lib):
        dirs[:] = sorted(d for d in dirs if package_dir(d))
        if dp != lib:
            yield dp, files


def sort_months(months) -> list[str]:
    """Dated 'year/month' entries earliest first; ['undated'] when there are none but UNDATED itself."""
    def order(m):
        y, _, mo = m.partition('/')
        return (int(y), int(mo) if mo.isdigit() else 99) if y.isdigit() else (0, 0)
    return sorted((m for m in months if m != UNDATED), key=order) or [UNDATED]


def stems_by_folder(ledger: dict | None) -> dict[str, str]:
    """Package folder -> the zip stem its scripts are named by (the first one the ledger lists for that folder)."""
    stems: dict[str, str] = {}
    for rec in (ledger or {}).get('scripts', {}).values():
        stems.setdefault(rec.get('folder'), rec.get('stem'))
    return stems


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
        month = f'{dirs[0]}/{UNKNOWN_MONTH if dirs[1] == "?" else dirs[1]}'      # a year with no month: <year>/0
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

CURRENT = 'current'       # nobody has said where the video belongs (yet)
UNDATED = 'undated'       # the source files it with no year or month (the 'free script' tier), next to the year folders
UNKNOWN_MONTH = '0'       # <year>/0/: still in current/ when its year ended


def month_folder(month: str | None, stem: str) -> str:
    """Where a brand-new video's folder goes, relative to the library: <year>/<month>/<video>, the bot zip's layout
    (year and month spelled as the zip spells them, e.g. 2026/4); undated/<video> for month=UNDATED; current/<video>
    for None (pize_layout.tidy files it once a source dates it, or moves it to <year>/0/ when its year is over)."""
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
        for dp, files in walk_packages(lib):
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
    """scripts: zip entry -> what was placed; mega: node handle -> outcome; settings: remembered zip/link;
    months: video name key (norm) -> the year/month folders the zip files it under, earliest first;
    mega_months: the same from the Mega folder's paths (mega_match), which wins because the videos come from there;
    links: Mega folder link -> 'ok' / 'dead' / 'foreign' (mega_link_discovery), so a dead one is asked about once;
    aliases: zip stem -> {'folder', 'stem'} of the video folder its scripts were confirmed to belong to although the names differ
    (script_reconcile), so a later re-import of that stem goes there instead of making the script-only folder again;
    post_links: Patreon post link -> 'ok' / 'wrong' (post_videos.settle: whether its video fitted the scripts);
    unproven: package folder -> the video kept there for review (longer than its scripts, or a loop clip): a Mega copy that
    fits the scripts exactly replaces it (mega_video_sync)."""
    return {'scripts': {}, 'mega': {}, 'settings': {}, 'months': {}, 'mega_months': {}, 'links': {}, 'aliases': {},
            'post_links': {}, 'unproven': {}}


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

def record_months(zip_path: str, ledger: dict) -> int:
    """Remember which year/month the zip files every video under (pize_layout puts the video folders there), or
    ['undated'] for a video it only has outside any year. Returns how many videos' months changed."""
    seen: dict[str, set[str]] = {}
    with zipfile.ZipFile(zip_path) as zf:
        for name in zf.namelist():
            parsed = parse_entry(name)
            if parsed:
                seen.setdefault(norm(parsed['stem']), set()).add(parsed['month'] or UNDATED)
    changed = 0
    for key, months in seen.items():
        new = sort_months(months)
        if ledger['months'].get(key) != new:
            ledger['months'][key] = new
            changed += 1
    return changed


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


def _replace_set(base_path: str, folder: str, file_stem: str, old: dict[str, str], new: dict[str, str],
                 tag: str, from_scratch: bool = True) -> int:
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
        ps.put(path, dst, from_scratch)
    for axis, p in old.items():
        if axis not in new and os.path.exists(p):
            dst = os.path.join(folder, f'{file_stem}{tag}{axis}.funscript')
            if os.path.normcase(dst) != os.path.normcase(p) and not os.path.exists(dst):
                ps.move(p, dst)
    return n


def _place_sets(base_path: str, folder: str, file_stem: str, sets: dict, notes: list[str],
                from_scratch: bool = True) -> tuple[int, int, int]:
    """Put each incoming variant set (tag = the bot's folder name) into *folder*.
    Returns (files added, files replaced, files merged away).

    - variants with identical scripts (tolerant comparison) are merged into one: the first in exciting > medium >
      soothing order stays, the others are dropped -- and so is any older copy of a dropped variant in the folder;
    - the same variant already there (same tag ignoring invisible characters/capitals) is replaced by the bot's;
    - a set matching YOUR untagged scripts replaces them, under the variant's name;
    - otherwise it is added.
    *from_scratch*: the incoming files are new (a scratch folder; undo deletes them). False when they are library files being
    moved from another folder (undo moves them back)."""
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
        existing = ps.folder_sets(folder, file_stem) if os.path.isdir(folder) else {}
        key = tag_key(tag)
        same = next((t for t in existing if tag_key(t) == key), None)
        if same is None and tag and '' in existing and same_set(existing[''], s):
            same = ''
            notes.append(f'{file_stem}: your untagged scripts are the {tag} variant -- renamed')
        if same is not None:
            replaced += _replace_set(base_path, folder, file_stem, existing[same], s, tag, from_scratch)
            continue
        for axis, path in s.items():
            dst = os.path.join(folder, f'{file_stem}{tag}{axis}.funscript')
            if os.path.exists(dst):
                _trash(base_path, dst)                  # a file of this name that no set claimed: the bot's wins
                replaced += 1
            else:
                added += 1
            ps.put(path, dst, from_scratch)
    for tag, keeper in dropped:
        notes.append(f'{file_stem}{tag} is identical to {file_stem}{keeper} -- merged into {keeper}')
        existing = ps.folder_sets(folder, file_stem) if os.path.isdir(folder) else {}
        old = next((t for t in existing if tag_key(t) == tag_key(tag)), None)
        if old is not None and old != '' and tag_key(old) != tag_key(keeper):
            for p in existing[old].values():
                if os.path.exists(p):
                    _trash(base_path, p)
                    merged += 1
    return added, replaced, merged


def import_zip(base_path: str, lib: str, zip_path: str, ledger: dict, save, dry_run: bool = False,
               say=print) -> dict:
    """Place every script of *zip_path* that the ledger has not seen. *save*() persists the ledger after each video so
    Ctrl+C loses nothing. Returns counts plus 'notes' (things worth reading)."""
    import downloadContent as dc
    if record_months(zip_path, ledger) and not dry_run:
        save()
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
            alias = ledger.get('aliases', {}).get(stem)
            if found is None and alias and os.path.isdir(os.path.join(lib, alias['folder'])):
                found = (alias['folder'], alias['stem'])
            month = next((parsed['month'] for _, parsed in items if parsed['month']), UNDATED)
            folder_name = found[0] if found else month_folder(month, stem)
            file_stem = (found[1] if found and found[1] else None) or stem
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
            added, replaced, merged = _place_sets(base_path, folder, file_stem, sets, res['notes'])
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
