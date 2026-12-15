"""The one folder layout of the Pize library (<creator>/_pixeldrain), kept by the pize_bot_mega_sync plugin on every run.

    _pixeldrain/<year>/<month>/<video>/   the video and all its scripts, variants as (tag) in the file names
    _pixeldrain/current/<video>/          a video the funscript bot zip has not filed under a month yet

The bot zip is the only authority on a video's month (its year/month folders are recorded in the ledger by
bot_zip_import.record_months). tidy() moves every package that is not where that puts it -- the library as it was
before this layout, videos fetched from Mega before their scripts were filed, and a video the zip moved to another
month -- and is a no-op once everything is in place, so running it each time is how the library stays consistent.

Scope: only this one library folder; nothing else is read or moved. A folder holding a .manual marker is the user's
and is left alone. Every move is a journaled rename (menu undo puts it back), and the library database rows and AV1
compressor checkpoints that name a moved file follow it, so a compressed video is never re-processed because it moved.
"""
import os
from pathlib import Path

import bot_zip_import as bz
import package_scripts as ps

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


def plan(lib: str, ledger: dict, is_video) -> dict:
    """What tidy() would move: {'moves': [...], 'notes': [...], 'fine': n}. A move is
    {'kind': 'folder', 'src', 'dst'} (the whole package folder is renamed) or
    {'kind': 'files', 'src', 'items': [(video file name, dst folder)]} (a collection folder gives up one video, and
    its scripts, at a time)."""
    months = {'mega': ledger['mega_months'], 'zip': ledger['months']}
    moves, notes, claimed, fine = [], [], set(), 0
    packages = scan(lib, is_video)
    for rel, info in sorted(packages.items()):
        if info['manual']:
            notes.append(f'{rel}: marked .manual -- left where it is')
            continue
        vids = info['videos']
        if len(vids) <= 1:
            key = Path(vids[0]).stem if vids else os.path.basename(rel)
            dst = target_for(rel, key, bz.clean_filename(key), months)
            if not vids and not months_for(months, key):
                dst = rel           # scripts only and the zip does not know them: nothing says where they belong
            if dst == rel:
                fine += 1
            elif dst in claimed or dst in packages or os.path.exists(os.path.join(lib, dst)):
                notes.append(f'{rel}: wants to go to {dst}, but that is taken -- left where it is')
            else:
                claimed.add(dst)
                moves.append({'kind': 'folder', 'src': rel, 'dst': dst, 'videos': len(vids)})
            continue
        items = []
        for v in vids:
            stem = Path(v).stem
            dst = target_for(rel, stem, bz.clean_filename(stem), months)
            if dst in claimed or dst in packages or os.path.exists(os.path.join(lib, dst)):
                notes.append(f'{rel}: "{stem}" wants to go to {dst}, but that is taken -- left where it is')
                continue
            claimed.add(dst)
            items.append((v, dst))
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


def _db_move_file(root: str, old_folder: str, new_folder: str, name: str) -> None:
    """One file old_folder/name -> new_folder/name (relative to the library root)."""
    import library_db
    with library_db.db(root, write=True) as con:
        con.execute('UPDATE files SET folder=?, updated_by=?, updated_at=? WHERE folder=? AND cur_name=?',
                    (new_folder, SCRIPT_ID, library_db._now(), old_folder, name))
        have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, col in _PATH_TABLES:
            if table in have:
                con.execute(f'UPDATE {table} SET {col}=? WHERE {col}=?',
                            (os.path.join(new_folder, name), os.path.join(old_folder, name)))


def reconcile_db(root: str, lib: str, is_video) -> int:
    """Point library-database rows of videos that are no longer where the row says (a tidy that was undone, or a
    folder moved by hand) at the one place the file now is. A file found in several places, or nowhere, is left."""
    import library_db
    where: dict[str, list[str]] = {}
    for rel, info in scan(lib, is_video).items():
        for v in info['videos']:
            where.setdefault(v, []).append(rel)
    lib_rel = _rel(root, lib)
    fixed = 0
    with library_db.db(root, write=True) as con:
        for row in con.execute('SELECT id, folder, cur_name FROM files WHERE folder LIKE ?',
                               (lib_rel + os.sep + '%',)).fetchall():
            if os.path.isfile(os.path.join(root, row['folder'], row['cur_name'])):
                continue
            homes = where.get(row['cur_name'], [])
            if len(homes) == 1:
                new = os.path.join(lib_rel, homes[0])
                con.execute('UPDATE files SET folder=?, updated_by=?, updated_at=? WHERE id=?',
                            (new, SCRIPT_ID, library_db._now(), row['id']))
                fixed += 1
    return fixed


# ---------------------------------------------------------------------------
# Doing it
# ---------------------------------------------------------------------------

def tidy(base_path: str, lib: str, root: str, ledger: dict, dry_run: bool = False, say=print) -> dict:
    """Move every package to where target_for() puts it. Returns {'folders', 'videos', 'scripts', 'fine', 'notes',
    'moves'}: counts of what moved (in a dry run, would move), the 'src -> dst' lines, and things worth reading."""
    import action_log
    import downloadContent as dc
    res = {'folders': 0, 'videos': 0, 'scripts': 0, 'fine': 0, 'notes': [], 'moves': []}
    if not os.path.isdir(lib):
        return res
    if not dry_run:
        prune_empty(lib)
        n = reconcile_db(root, lib, dc._is_video_filename)
        if n:
            res['notes'].append(f'{n} library database row(s) re-pointed at where the video now is')
    p = plan(lib, ledger, dc._is_video_filename)
    res['fine'], res['notes'] = p['fine'], res['notes'] + p['notes']
    for m in p['moves']:
        src = os.path.join(lib, m['src'])
        if m['kind'] == 'folder':
            dst = os.path.join(lib, m['dst'])
            res['folders'] += 1
            res['videos'] += m['videos']
            res['moves'].append(f'{m["src"]} -> {m["dst"]}')
            if dry_run:
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.rename(src, dst)
            action_log.record('rename', old_path=src, new_path=dst)
            _db_move_folder(root, _rel(root, src), _rel(root, dst))
            continue
        stems = [Path(f).stem for f in os.listdir(src) if dc._is_video_filename(f)]
        for vfile, dstrel in m['items']:
            dst = os.path.join(lib, dstrel)
            res['folders'] += 1
            res['videos'] += 1
            scripts = ps.scripts_for_video(src, Path(vfile).stem, stems)
            res['scripts'] += len(scripts)
            res['moves'].append(f'{m["src"]}/{vfile} -> {dstrel}')
            if dry_run:
                continue
            for f in [os.path.join(src, vfile)] + scripts:
                ps.move(f, os.path.join(dst, os.path.basename(f)))
            _db_move_file(root, _rel(root, src), _rel(root, dst), vfile)
        if not dry_run and not os.listdir(src):
            os.rmdir(src)
    return res
