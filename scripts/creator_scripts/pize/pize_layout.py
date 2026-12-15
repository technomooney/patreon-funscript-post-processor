"""The one folder layout of the Pize library (<creator>/_pixeldrain), kept by the pize_bot_mega_sync plugin on every run.

    _pixeldrain/<year>/<month>/<video>/   the video and all its scripts, variants as (tag) in the file names
    _pixeldrain/current/<video>/          a video no month is known for yet

The videos come from the Mega folder, so its tier/year/month paths say where a video belongs (mega_match, kept in the
ledger as mega_months); the bot zip's year/month folders are the second source. tidy() moves every package that is not
where that puts it -- the library as it was before this layout, a video fetched before its month was known -- and is a
no-op once everything is in place, so running it each time is how the library stays consistent.

It also names things after the Mega files: a library video the Mega folder spells differently (matched by mega_match,
e.g. the library has 'Loli' in the name) is renamed to the Mega name -- an AV1 encode included, it is only ever renamed,
never replaced -- and so are its scripts, plus scripts left in the folder under a name that only relates to the video
when their timing fits it (check_funscripts' rule). The bot zip's scripts are the source of truth: once the encode has
the Mega name, bot_zip_import replaces the old scripts with the zip's.

Scope: only this one library folder; nothing else is read or moved. A folder holding a .manual marker is the user's
and is left alone. Every move is a journaled rename (menu undo puts it back), and the library database rows and AV1
compressor checkpoints that name a moved or renamed file follow it, so a compressed video is never re-processed because it
moved; reconcile_db repairs the database after an undo.
"""
import os
from pathlib import Path

from creator_scripts.pize import bot_zip_import as bz
from creator_scripts.pize import package_scripts as ps

SCRIPT_ID = 'pize_bot_mega_sync'

# Tables other tools key by a path under the library root, and the column holding it. A table that does not exist
# yet (its tool never ran here) has nothing to move. (library_db.py is a shared copy kept identical to the AV1
# compressor's, so the folder moves live here.)
_PATH_TABLES = (('av1compressor_verify_checkpoint', 'enc'), ('av1compressor_verify_large', 'enc'))


def _month_sort(m: str) -> tuple:
    year, _, mon = m.partition('/')
    return int(year), int(mon) if mon.isdigit() else 99


def month_of(rel: str) -> str | None:
    """'year/month' when the package folder *rel* sits in a year/month folder, else None."""
    parts = rel.split(os.sep)
    if len(parts) >= 3 and bz._YEAR.match(parts[0]) and bz._MONTH.match(parts[1]):
        return f'{parts[0]}/{parts[1]}'
    return None


def months_for(months: dict, key: str) -> list[str]:
    """The months known for a video name: from the Mega folder first (the videos come from there), then the zip."""
    k = bz.norm(key)
    out = list(months['mega'].get(k, []))
    out += [m for m in months['zip'].get(k, []) if m not in out]
    return out


def target_for(rel: str, key: str, name: str, months: dict) -> str:
    """Where the package at *rel* belongs. *key* is what the zip knows it by, *name* the folder's own name there.
    A month the zip gave for it wins (the earliest if it lists several, but a package already in one of them stays);
    a package already in some year/month folder the zip no longer knows stays; everything else waits in current/."""
    known = months_for(months, key)
    here = month_of(rel)
    if here in known:
        return bz.month_folder(here, name)
    if known:
        return bz.month_folder(known[0], name)
    if here:
        return rel
    return bz.month_folder(None, name)


def scan(lib: str, is_video) -> dict[str, dict]:
    """Every package folder (one that directly holds a video or a script) under *lib*, by path relative to it."""
    out = {}
    for dp, dirs, files in os.walk(lib):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not d.startswith('_'))
        if dp == lib:
            continue
        vids = sorted(f for f in files if is_video(f))
        scripts = sorted(f for f in files if f.lower().endswith('.funscript'))
        if vids or scripts:
            out[os.path.relpath(dp, lib)] = {'videos': vids, 'scripts': scripts, 'manual': '.manual' in files}
    return out


def prune_empty(lib: str) -> int:
    """Remove empty current/ and year/month folders (a move or an undo leaves them behind). Nothing else is removed."""
    n = 0
    for top in sorted(os.listdir(lib)):
        if top != bz.CURRENT and not bz._YEAR.match(top):
            continue
        for dp, dirs, files in os.walk(os.path.join(lib, top), topdown=False):
            if not dirs and not files:
                os.rmdir(dp)
                n += 1
            elif not files and not os.listdir(dp):
                os.rmdir(dp)
                n += 1
        top_path = os.path.join(lib, top)
        if os.path.isdir(top_path) and not os.listdir(top_path):
            os.rmdir(top_path)
            n += 1
    return n


_ORPHAN_MIN_LEN = 8        # a shorter script name is too easy to confuse to claim a video by name alone


def _timing_fits(video_s: float | None, script_s: float | None) -> bool:
    """A script covers its video: it may end somewhat early, never run past it (check_funscripts' rule)."""
    import check_funscripts
    return bool(video_s and script_s) and check_funscripts._duration_matches(video_s, script_s)


def _tag_and_axis(script: str, old_stem: str, new_stem: str) -> tuple[str, str] | None:
    """(variant tag, axis) of *script* if its name is built on the video's old or new name, or is a leading part of
    either (the encode kept a longer name than its scripts); None when the name says nothing about the video."""
    base, axis = ps.split_axis(Path(script).stem)
    for stem in (new_stem, old_stem):
        if base.startswith(stem):
            return base[len(stem):], axis
    for stem in (new_stem, old_stem):
        if len(base) >= _ORPHAN_MIN_LEN and stem.startswith(base):
            return '', axis
    return None


def _renames(folder: str, vfile: str, new_stem: str, stems: list[str], video_s,
             others_own: set[str] = frozenset()) -> tuple[dict[str, str], list[str]]:
    """Old file name -> new name for a video and its scripts when the video is called *new_stem*. The scripts are the ones
    that already follow the video's name, plus -- in a folder the names alone cannot settle -- those whose name only
    relates to it, or that it has to be assumed to own, AND whose timing fits it (a script's axis files follow its
    main script; the longest of them is judged). *others_own*: files another video of the folder owns. Second value: notes."""
    old_stem = Path(vfile).stem
    notes: list[str] = []
    out: dict[str, str] = {}
    if new_stem != old_stem:
        out[vfile] = new_stem + Path(vfile).suffix
    import check_funscripts
    owned = {os.path.basename(p) for p in ps.scripts_for_video(folder, old_stem, stems)}
    others = [f for f in os.listdir(folder) if f.lower().endswith('.funscript') and f not in owned and f not in others_own]
    length: dict[str, float | None] = {}          # script base (axis stripped) -> its longest axis, in seconds
    for f in sorted(owned) + sorted(others):
        base = ps.split_axis(Path(f).stem)[0]
        d = check_funscripts._funscript_duration(os.path.join(folder, f))
        length[base] = max(length.get(base) or 0, d or 0) or None
    judged: dict[str, bool] = {}
    for f in sorted(owned) + sorted(others):
        ta = _tag_and_axis(f, old_stem, new_stem)
        by_name = ta is not None and f in owned          # named after the video: nothing more to prove
        if ta is None and f in owned:                    # alone in the folder, but called something else entirely
            m = bz._TAG_TAIL.search(ps.split_axis(Path(f).stem)[0])
            ta = (bz.exact_tag(m.group(1)) if m else '', ps.split_axis(Path(f).stem)[1])
        elif ta is None:
            continue
        if not by_name:                                  # the name only suggests it: the timing has to fit the video
            base = ps.split_axis(Path(f).stem)[0]
            if base not in judged:
                judged[base] = _timing_fits(video_s() if callable(video_s) else video_s, length.get(base))
                if not judged[base]:
                    notes.append(f'{base}: could be this video\'s script, but its timing does not fit it -- left alone')
            if not judged[base]:
                continue
        new = f'{new_stem}{ta[0]}{ta[1]}.funscript'
        if new != f or f not in owned:                   # an adopted script goes along with the video even if its name stays
            out[f] = new
    clash = [n for n in set(out.values()) if list(out.values()).count(n) > 1]
    if clash:
        return {}, [f'{vfile}: two files would be renamed to the same name ({clash[0]}) -- not renamed']
    return out, notes


def plan(lib: str, ledger: dict, is_video, video_seconds=None) -> dict:
    """What tidy() would move or rename: {'moves': [...], 'notes': [...], 'fine': n}. A move is
    {'kind': 'folder', 'src', 'dst', 'videos', 'renames'} (the whole package folder is renamed, then the files named in
    *renames* inside it) or {'kind': 'files', 'src', 'items': [(video file, dst folder, renames)]} (a collection folder
    gives up one video, and its scripts, at a time). *video_seconds*(folder, file) -> the video's length, for the timing
    checks; asked only when a name has to be settled by timing."""
    months = {'mega': ledger['mega_months'], 'zip': ledger['months']}
    names = ledger.get('names', {})
    moves, notes, claimed, fine = [], [], set(), 0
    packages = scan(lib, is_video)

    def seconds(rel, f):
        return lambda: video_seconds(rel, f) if video_seconds else None

    for rel, info in sorted(packages.items()):
        if info['manual']:
            notes.append(f'{rel}: marked .manual -- left where it is')
            continue
        vids = info['videos']
        folder = os.path.join(lib, rel)
        stems = [Path(v).stem for v in vids]
        if len(vids) <= 1:
            key = Path(vids[0]).stem if vids else os.path.basename(rel)
            new_stem = names.get(bz.norm(key), key) if vids else key
            dst = target_for(rel, new_stem, bz.clean_filename(new_stem), months)
            if not vids and not months_for(months, new_stem):
                dst = rel           # scripts only and nothing says where they belong
            renames, rn = ({}, [])
            if vids:
                renames, rn = _renames(folder, vids[0], bz.clean_filename(new_stem), stems, seconds(rel, vids[0]))
            notes += [f'{rel}: {n}' for n in rn]
            if dst == rel and not renames:
                fine += 1
            elif dst != rel and (dst in claimed or dst in packages or os.path.exists(os.path.join(lib, dst))):
                notes.append(f'{rel}: wants to go to {dst}, but that is taken -- left where it is')
            else:
                claimed.add(dst)
                moves.append({'kind': 'folder', 'src': rel, 'dst': dst, 'videos': len(vids), 'renames': renames})
            continue
        items = []
        owns = {v: {os.path.basename(p) for p in ps.scripts_for_video(folder, Path(v).stem, stems)} for v in vids}
        others_own = {v: set().union(*(owns[w] for w in vids if w != v)) for v in vids}
        for v in vids:
            stem = Path(v).stem
            new_stem = bz.clean_filename(names.get(bz.norm(stem), stem))
            dst = target_for(rel, new_stem, new_stem, months)
            if dst in claimed or dst in packages or os.path.exists(os.path.join(lib, dst)):
                notes.append(f'{rel}: "{stem}" wants to go to {dst}, but that is taken -- left where it is')
                continue
            claimed.add(dst)
            renames, rn = _renames(folder, v, new_stem, stems, seconds(rel, v), others_own[v])
            notes += [f'{rel}: {n}' for n in rn]
            items.append((v, dst, renames))
        if items:
            moves.append({'kind': 'files', 'src': rel, 'items': items})
    return {'moves': moves, 'notes': notes, 'fine': fine}


# ---------------------------------------------------------------------------
# Database follow-up
# ---------------------------------------------------------------------------

def _rel(root: str, path: str) -> str:
    import library_db
    return library_db.rel_folder(root, path)


def _db_move_folder(root: str, old_rel: str, new_rel: str) -> None:
    """The folder old_rel -> new_rel (relative to the library root) moved whole: its rows, runs and checkpoints."""
    import library_db
    prefix = old_rel + os.sep
    with library_db.db(root, write=True) as con:
        con.execute('UPDATE files SET folder=?, updated_by=?, updated_at=? WHERE folder=?',
                    (new_rel, SCRIPT_ID, library_db._now(), old_rel))
        con.execute('UPDATE runs SET folder=? WHERE folder=?', (new_rel, old_rel))
        have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, col in _PATH_TABLES:
            if table in have:
                con.execute(f'UPDATE {table} SET {col}=? || substr({col}, ?) WHERE substr({col}, 1, ?)=?',
                            (new_rel + os.sep, len(prefix) + 1, len(prefix), prefix))


def _db_move_file(root: str, old_folder: str, new_folder: str, name: str, new_name: str | None = None) -> None:
    """One file old_folder/name -> new_folder/new_name (relative to the library root); the name stays if none is given."""
    import library_db
    new_name = new_name or name
    with library_db.db(root, write=True) as con:
        con.execute('UPDATE files SET folder=?, cur_name=?, updated_by=?, updated_at=? WHERE folder=? AND cur_name=?',
                    (new_folder, new_name, SCRIPT_ID, library_db._now(), old_folder, name))
        have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, col in _PATH_TABLES:
            if table in have:
                con.execute(f'UPDATE {table} SET {col}=? WHERE {col}=?',
                            (os.path.join(new_folder, new_name), os.path.join(old_folder, name)))


def reconcile_db(root: str, lib: str, is_video) -> int:
    """Point library-database rows of videos that are no longer where the row says (a tidy that was undone, or a
    folder moved by hand) at the one place the file now is, under the name it has there. A file found in several places,
    or nowhere, is left."""
    import library_db
    where: dict[str, list[str]] = {}
    for rel, info in scan(lib, is_video).items():
        for v in info['videos']:
            where.setdefault(v, []).append(rel)
    lib_rel = _rel(root, lib)
    fixed = 0
    with library_db.db(root, write=True) as con:
        for row in con.execute('SELECT id, folder, cur_name, orig_name FROM files WHERE folder LIKE ?',
                               (lib_rel + os.sep + '%',)).fetchall():
            if os.path.isfile(os.path.join(root, row['folder'], row['cur_name'])):
                continue
            # the name it has now, else the one it came with (a rename that was undone brings that one back)
            for name in (row['cur_name'], row['orig_name']):
                homes = where.get(name, [])
                if len(homes) == 1:
                    con.execute('UPDATE files SET folder=?, cur_name=?, updated_by=?, updated_at=? WHERE id=?',
                                (os.path.join(lib_rel, homes[0]), name, SCRIPT_ID, library_db._now(), row['id']))
                    fixed += 1
                    break
    return fixed


# ---------------------------------------------------------------------------
# Doing it
# ---------------------------------------------------------------------------

def _video_seconds(root: str, lib: str):
    """(folder relative to lib, file) -> the video's length: the library database's own figure (the AV1 compressor stores
    it for every encode), else ffprobe."""
    import downloadContent as dc
    import library_db
    lib_rel = library_db.rel_folder(root, lib)

    def seconds(rel: str, f: str):
        for row in library_db.find_files(root, folder=os.path.join(lib_rel, rel), cur_name=f):
            if row.get('duration'):
                return row['duration']
        return dc._video_duration(os.path.join(lib, rel, f))
    return seconds


def tidy(base_path: str, lib: str, root: str, ledger: dict, dry_run: bool = False, say=print) -> dict:
    """Move every package to where target_for() puts it, and name each video (an AV1 encode included) and its scripts
    after the Mega file it is. Returns {'folders', 'videos', 'scripts', 'fine', 'notes', 'moves', 'renames'}: counts of
    what moved (in a dry run, would move), the 'src -> dst' and 'old -> new' lines, and things worth reading."""
    import action_log
    import downloadContent as dc
    res = {'folders': 0, 'videos': 0, 'scripts': 0, 'fine': 0, 'notes': [], 'moves': [], 'renames': []}
    if not os.path.isdir(lib):
        return res
    if not dry_run:
        prune_empty(lib)
        n = reconcile_db(root, lib, dc._is_video_filename)
        if n:
            res['notes'].append(f'{n} library database row(s) re-pointed at where the video now is')
    p = plan(lib, ledger, dc._is_video_filename, _video_seconds(root, lib))
    res['fine'], res['notes'] = p['fine'], res['notes'] + p['notes']
    for m in p['moves']:
        src = os.path.join(lib, m['src'])
        if m['kind'] == 'folder':
            dst = os.path.join(lib, m['dst'])
            res['folders'] += 1
            res['videos'] += m['videos']
            res['scripts'] += sum(1 for n in m['renames'] if n.lower().endswith('.funscript'))
            res['moves'].append(f'{m["src"]} -> {m["dst"]}')
            res['renames'] += [f'{m["dst"]}: {a} -> {b}' for a, b in m['renames'].items() if a != b]
            if dry_run:
                continue
            if dst != src:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.rename(src, dst)
                action_log.record('rename', old_path=src, new_path=dst)
                _db_move_folder(root, _rel(root, src), _rel(root, dst))
            for old, new in m['renames'].items():
                if old == new:
                    continue
                os.rename(os.path.join(dst, old), os.path.join(dst, new))
                action_log.record('rename', old_path=os.path.join(dst, old), new_path=os.path.join(dst, new))
                if dc._is_video_filename(old):
                    _db_move_file(root, _rel(root, dst), _rel(root, dst), old, new)
            continue
        stems = [Path(f).stem for f in os.listdir(src) if dc._is_video_filename(f)]
        for vfile, dstrel, renames in m['items']:
            dst = os.path.join(lib, dstrel)
            owned = ps.scripts_for_video(src, Path(vfile).stem, stems)
            names = [vfile] + [os.path.basename(f) for f in owned]
            names += [n for n in renames if n not in names]
            res['folders'] += 1
            res['videos'] += 1
            res['scripts'] += len(names) - 1
            res['moves'].append(f'{m["src"]}/{vfile} -> {dstrel}')
            res['renames'] += [f'{dstrel}: {a} -> {b}' for a, b in renames.items() if a != b]
            if dry_run:
                continue
            for n in names:
                ps.move(os.path.join(src, n), os.path.join(dst, renames.get(n, n)))
            _db_move_file(root, _rel(root, src), _rel(root, dst), vfile, renames.get(vfile))
        if not dry_run and not os.listdir(src):
            os.rmdir(src)
    return res
