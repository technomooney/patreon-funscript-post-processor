"""The folder layout of the Pize library (<creator>/_pixeldrain) and the small upkeep that keeps new arrivals in it.

    _pixeldrain/<year>/<month>/<video>/   the video and all its scripts, variants as (tag) in the file names
    _pixeldrain/undated/<video>/          the sources file it with no year or month at all (the 'free script' tier)
    _pixeldrain/current/<video>/          neither source has said where it belongs (yet)
    _pixeldrain/<year>/0/<video>/         still in current/ when its year ended: month 0 = "no month was ever given"

The videos come from the Mega folder, so its tier/year/month paths say where a video belongs (mega_match, kept in the
ledger as mega_months); the bot zip's year/month folders are the second source. tidy() runs at the end of every plugin
run and only looks at packages that are already inside this layout (current/, undated/, <year>/<month>/): it moves one
whose month has become known or changed, and rolls an old current/ package to <year>/0/. It never touches a folder
outside the layout -- bringing an older library into the layout is a separate one-off job, not part of the program.

Scope: only this one library folder. A folder holding a .manual marker is the user's and is left alone. Every move is a
journaled rename (menu undo puts it back) and the library database rows and AV1 compressor checkpoints that name a moved
file follow it, so a compressed video is never re-processed because it moved; reconcile_db repairs the database after an
undo (undo cannot roll a database back).
"""
import datetime
import os
from pathlib import Path

from creator_scripts.pize import bot_zip_import as bz
from creator_scripts.pize import mega_match as mm

SCRIPT_ID = 'pize_bot_mega_sync'
CURRENT, UNDATED = bz.CURRENT, bz.UNDATED

# Tables other tools key by a path under the library root, and the column holding it. A table that does not exist
# yet (its tool never ran here) has nothing to move. (library_db.py is a shared copy kept identical to the AV1
# compressor's, so the folder moves live here.)
_PATH_TABLES = (('av1compressor_verify_checkpoint', 'enc'), ('av1compressor_verify_large', 'enc'))


def month_of(rel: str) -> str | None:
    """'year/month' when the package folder *rel* sits in a year/month folder, else None."""
    parts = rel.split(os.sep)
    if len(parts) >= 3 and bz._YEAR.match(parts[0]) and bz._MONTH.match(parts[1]):
        return f'{parts[0]}/{parts[1]}'
    return None


def in_layout(rel: str) -> bool:
    """True for a package the program put in the layout (the only ones tidy() ever moves)."""
    top = rel.split(os.sep)[0]
    return top in (CURRENT, UNDATED) or month_of(rel) is not None


def months_for(months: dict, key: str) -> list[str]:
    """What the sources say about a video name: its dated months (the Mega folder's first -- the videos come from
    there -- then the zip's), or ['undated'] when the only thing known is that it is filed with no date."""
    k = bz.norm(key)
    out = list(months['mega'].get(k, []))
    out += [m for m in months['zip'].get(k, []) if m not in out]
    dated = [m for m in out if m != UNDATED]
    return dated or ([UNDATED] if out else [])


def target_for(rel: str, key: str, name: str, months: dict, arrival_year: int, this_year: int) -> str:
    """Where the package at *rel* belongs. *key* is what the sources know it by, *name* the folder's own name.
    A known month wins (the earliest if several are listed, but a package already in one of them stays); 'undated'
    when that is all that is known; a package already in a month folder (or undated/) that the sources no longer
    mention stays; one still in current/ stays until its year is over and then goes to <year>/0/."""
    known = months_for(months, key)
    dated = [m for m in known if m != UNDATED]
    here = month_of(rel)
    if dated:
        return bz.month_folder(here if here in dated else dated[0], name)
    if known:
        return bz.month_folder(UNDATED, name)
    if here or rel.split(os.sep)[0] == UNDATED:
        return rel
    if arrival_year < this_year:
        return bz.month_folder(f'{arrival_year}/{bz.UNKNOWN_MONTH}', name)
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
    """Remove empty current/, undated/ and year/month folders (a move or an undo leaves them behind). Nothing else."""
    n = 0
    for top in sorted(os.listdir(lib)):
        if top not in (CURRENT, UNDATED) and not bz._YEAR.match(top):
            continue
        top_path = os.path.join(lib, top)
        for dp, dirs, files in os.walk(top_path, topdown=False):
            if dp != top_path and not os.listdir(dp):
                os.rmdir(dp)
                n += 1
        if os.path.isdir(top_path) and not os.listdir(top_path):
            os.rmdir(top_path)
            n += 1
    return n


def _arrival_year(folder: str) -> int:
    """The year the package's newest file was written -- when it arrived, for a video nothing has dated."""
    newest = 0.0
    for dp, _dirs, files in os.walk(folder):
        for f in files:
            newest = max(newest, os.path.getmtime(os.path.join(dp, f)))
    return datetime.date.fromtimestamp(newest).year if newest else datetime.date.today().year


def plan(lib: str, ledger: dict, is_video, today: datetime.date | None = None) -> dict:
    """What tidy() would move: {'moves': [{'src', 'dst'}], 'notes': [...], 'fine': n}."""
    months = {'mega': ledger['mega_months'], 'zip': ledger['months']}
    this_year = (today or datetime.date.today()).year
    moves, notes, claimed, fine = [], [], set(), 0
    packages = scan(lib, is_video)
    for rel, info in sorted(packages.items()):
        if not in_layout(rel):
            continue
        if info['manual']:
            notes.append(f'{rel}: marked .manual -- left where it is')
            continue
        if len(info['videos']) > 1:
            notes.append(f'{rel}: holds {len(info["videos"])} videos -- left where it is')
            continue
        key = Path(info['videos'][0]).stem if info['videos'] else os.path.basename(rel)
        dst = target_for(rel, key, bz.clean_filename(key), months, _arrival_year(os.path.join(lib, rel)), this_year)
        if dst == rel:
            fine += 1
        elif dst in claimed or dst in packages or os.path.exists(os.path.join(lib, dst)):
            notes.append(f'{rel}: wants to go to {dst}, but that is taken -- left where it is')
        else:
            claimed.add(dst)
            moves.append({'src': rel, 'dst': dst})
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
                               ((lib_rel + os.sep if lib_rel else '') + '%',)).fetchall():
            if mm.under(lib_rel, row['folder']) is None or os.path.isfile(os.path.join(root, row['folder'], row['cur_name'])):
                continue
            homes = where.get(row['cur_name'], [])
            if len(homes) == 1:
                con.execute('UPDATE files SET folder=?, updated_by=?, updated_at=? WHERE id=?',
                            (os.path.join(lib_rel, homes[0]), SCRIPT_ID, library_db._now(), row['id']))
                fixed += 1
    return fixed


def tidy(base_path: str, lib: str, root: str, ledger: dict, dry_run: bool = False, today: datetime.date | None = None) -> dict:
    """Move every package of the layout to where target_for() puts it. Returns {'moves': ['src -> dst'], 'fine', 'notes'}
    (in a dry run, what would move)."""
    import action_log
    import downloadContent as dc
    res = {'fine': 0, 'notes': [], 'moves': []}
    if not os.path.isdir(lib):
        return res
    if not dry_run:
        prune_empty(lib)
        n = reconcile_db(root, lib, dc._is_video_filename)
        if n:
            res['notes'].append(f'{n} library database row(s) re-pointed at where the video now is')
    p = plan(lib, ledger, dc._is_video_filename, today)
    res['fine'], res['notes'] = p['fine'], res['notes'] + p['notes']
    for m in p['moves']:
        src, dst = os.path.join(lib, m['src']), os.path.join(lib, m['dst'])
        res['moves'].append(f'{m["src"]} -> {m["dst"]}')
        if dry_run:
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.rename(src, dst)
        action_log.record('rename', old_path=src, new_path=dst)
        _db_move_folder(root, _rel(root, src), _rel(root, dst))
    return res
