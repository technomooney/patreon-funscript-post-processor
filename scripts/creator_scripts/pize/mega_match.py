"""Which library videos are which files of the Mega folder -- the confirmation step before anything is downloaded or filed.

The Mega folder is the source of the videos, so it also says where each belongs (tier / year / month) and whether a
video is already here. A library video is matched to a Mega archive by
  1. its exact name (strict key -- punctuation counts, so 'ホシノ' and 'ホシノ＋' stay two videos), using every name the library
     has known the file by (the one on disk and the library database's original and current names), or
  2. the same name with words taken out of one of them: 'Iwara - A Loli PMV 6' vs 'Iwara - A PMV 6', '[FXX] 【MP4】X' vs
     '[FXX] X'. Only deletions count; a replaced or added character, a number, a single letter ('A' vs 'B', 'X' vs 'X2')
     is a different video. And only when it is unambiguous both ways: that library video fits exactly one Mega file and
     that Mega file fits exactly one library video.
Matched videos are never downloaded. An AV1-compressed library file stays the library's file; the Mega original is just the
confirmation.
"""
import difflib
import os
from pathlib import Path

from creator_scripts.pize import bot_zip_import as bz

_MIN_LEN = 8          # shorter names are too easy to confuse
_MIN_LETTERS = 2      # letters in the differing text; 'v2', '2', ' (3)' are not enough
_MAX_CUT = 0.45       # at most this share of the longer name may be the differing text


def path_month(path: str) -> str | None:
    """'year/month' out of a MEGA path like 'tier/2026/8/name.7z', or None (the 'free script' tier has none)."""
    parts = path.split('/')
    for a, b in zip(parts, parts[1:-1]):
        if bz._YEAR.match(a) and b.isdigit() and len(b) <= 2:
            return f'{a}/{b}'
    return None


def tier_of(path: str) -> str:
    parts = path.split('/')
    return parts[1] if len(parts) > 2 else ''


def trimmed_equal(a: str, b: str) -> bool:
    """True when one name is the other with some words deleted (see the module docstring)."""
    ka, kb = bz.skey(a), bz.skey(b)
    if ka == kb or min(len(ka), len(kb)) < _MIN_LEN:
        return False
    cut = 0
    letters = 0
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ka, kb, autojunk=False).get_opcodes():
        if op == 'equal':
            continue
        if op == 'replace':
            return False
        text = ka[i1:i2] if op == 'delete' else kb[j1:j2]
        cut += len(text)
        letters += sum(c.isalpha() for c in text)
    return letters >= _MIN_LETTERS and cut <= _MAX_CUT * max(len(ka), len(kb))


def library_videos(root: str, lib: str, is_video) -> list[dict]:
    """Every video under *lib* with every name the library knows it by: {'folder' (relative to lib), 'file', 'names'}."""
    import library_db
    names_by_file: dict[tuple[str, str], set[str]] = {}
    lib_rel = library_db.rel_folder(root, lib)
    for row in library_db.find_files(root):
        folder = row['folder']
        if folder == lib_rel or not folder.startswith(lib_rel + os.sep):
            continue
        for n in (row.get('orig_name'), row.get('cur_name')):
            if n:
                names_by_file.setdefault((os.path.relpath(folder, lib_rel), row['cur_name']), set()).add(Path(n).stem)
    out = []
    for dp, dirs, files in os.walk(lib):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not d.startswith('_'))
        if dp == lib:
            continue
        rel = os.path.relpath(dp, lib)
        for f in sorted(files):
            if is_video(f):
                out.append({'folder': rel, 'file': f,
                            'names': {Path(f).stem} | names_by_file.get((rel, f), set())})
    return out


def match(archives: list[dict], videos: list[dict]) -> dict:
    """Pair library *videos* with Mega *archives* (rows of mega_public.list_folder that are archives).
    Returns {'pairs': {handle: {'video': index, 'how': 'exact'|'trimmed', 'month', 'tier'}}, 'unmatched_videos': [index],
    'unmatched_archives': [handle]}. One Mega file can match several library videos (a repost) and the reverse."""
    by_key: dict[str, list[dict]] = {}
    for r in archives:
        by_key.setdefault(bz.skey(Path(r['name']).stem), []).append(r)
    pairs: dict[str, dict] = {}
    loose = []
    for i, v in enumerate(videos):
        hit = {r['handle']: r for n in v['names'] for r in by_key.get(bz.skey(n), [])}
        if not hit:
            loose.append(i)
        for h, r in hit.items():
            pairs.setdefault(h, {'video': i, 'how': 'exact', 'month': path_month(r['path']), 'tier': tier_of(r['path']),
                                 'path': r['path']})
    free = [r for r in archives if r['handle'] not in pairs and r['name'] != '?']
    cand: dict[int, list[dict]] = {}
    rev: dict[str, list[int]] = {}
    for i in loose:
        for r in free:
            if any(trimmed_equal(n, Path(r['name']).stem) for n in videos[i]['names']):
                cand.setdefault(i, []).append(r)
                rev.setdefault(r['handle'], []).append(i)
    unmatched_videos = []
    for i in loose:
        c = cand.get(i, [])
        if len(c) == 1 and len(rev[c[0]['handle']]) == 1:
            r = c[0]
            pairs[r['handle']] = {'video': i, 'how': 'trimmed', 'month': path_month(r['path']),
                                  'tier': tier_of(r['path']), 'path': r['path']}
        else:
            unmatched_videos.append(i)
    return {'pairs': pairs, 'unmatched_videos': unmatched_videos,
            'unmatched_archives': [r['handle'] for r in archives if r['handle'] not in pairs]}


def months_by_name(archives: list[dict], videos: list[dict], m: dict) -> dict[str, list[str]]:
    """norm(name) -> ['year/month', ...] for every name a matched or unmatched Mega file is known by: the library video's
    names for a match, the archive's own name for any file. The earliest month first."""
    found: dict[str, set[str]] = {}
    by_handle = {r['handle']: r for r in archives}
    for h, info in m['pairs'].items():
        if info['month']:
            for n in videos[info['video']]['names']:
                found.setdefault(bz.norm(n), set()).add(info['month'])
    for r in archives:
        mo = path_month(r['path'])
        if mo:
            found.setdefault(bz.norm(Path(r['name']).stem), set()).add(mo)
    key = lambda mo: (int(mo.split('/')[0]), int(mo.split('/')[1]) if mo.split('/')[1].isdigit() else 99)  # noqa: E731
    return {k: sorted(v, key=key) for k, v in found.items()}


def canonical_names(videos: list[dict], m: dict) -> dict[str, str]:
    """norm(name the library knew a video by) -> the Mega file's name, for the videos matched by 'trimmed' (the library
    spells them differently). The tidy step renames those videos, and the scripts of the AV1 encode, to the Mega name."""
    out = {}
    for info in m['pairs'].values():
        if info['how'] == 'trimmed':
            canon = Path(info['path'].rsplit('/', 1)[-1]).stem
            for n in videos[info['video']]['names']:
                out[bz.norm(n)] = canon
    return out
