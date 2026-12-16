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
import functools
import os
from collections import Counter
from pathlib import Path

from creator_scripts.pize import bot_zip_import as bz

_MIN_LEN = 8          # shorter names are too easy to confuse
_MIN_LETTERS = 2      # letters in the differing text; 'v2', '2', ' (3)' are not enough
_MAX_CUT = 0.45       # at most this share of the longer name may be the differing text


def path_month(path: str) -> str | None:
    """'year/month' out of a MEGA path like 'tier/2026/8/name.7z' ('year/0' when the month is '?'), or None (the 'free
    script' tier has no year at all)."""
    parts = path.split('/')
    for a, b in zip(parts, parts[1:-1]):
        if bz._YEAR.match(a) and ((b.isdigit() and len(b) <= 2) or b == '?'):
            return f'{a}/{bz.UNKNOWN_MONTH if b == "?" else b}'
    return None


def tier_of(path: str) -> str:
    parts = path.split('/')
    return parts[1] if len(parts) > 2 else ''


@functools.lru_cache(maxsize=8192)
def _keyed(name: str) -> tuple[str, Counter]:
    """skey(name) and its character counts, worked out once per name (the same names are compared hundreds of times)."""
    k = bz.skey(name)
    return k, Counter(k)


def trimmed_equal(a: str, b: str) -> bool:
    """True when one name is the other with some words deleted (see the module docstring)."""
    (ka, ca), (kb, cb) = _keyed(a), _keyed(b)
    if ka == kb or min(len(ka), len(kb)) < _MIN_LEN:
        return False
    # Cheap rejection before difflib: every character one name has more of than the other must be part of the cut, so a
    # character-count difference over the limit can never pass (most pairs of unrelated names stop here).
    limit = _MAX_CUT * max(len(ka), len(kb))
    if abs(len(ka) - len(kb)) > limit or (ca - cb).total() + (cb - ca).total() > limit:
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


def near_name(a: str, b: str) -> bool:
    """*a* and *b* differ by deleted words only, whichever of the two is the longer one."""
    return trimmed_equal(a, b) or trimmed_equal(b, a)


def under(lib_rel: str, folder: str) -> str | None:
    """*folder* (a library-database path, relative to the creator folder) relative to the library dir *lib_rel*, or None when it
    is not inside it. *lib_rel* is '' when the library IS the creator folder (patreon_data_folder on): then everything counts
    except the creator folder's own bookkeeping -- top-level folders starting with '_' or '.' (_patreon_data, _reports, .trash)."""
    if lib_rel:
        return os.path.relpath(folder, lib_rel) if folder.startswith(lib_rel + os.sep) else None
    if not folder or not bz.package_dir(folder.split(os.sep)[0]):
        return None
    return folder


def library_videos(root: str, lib: str, is_video) -> list[dict]:
    """Every video under *lib* with every name the library knows it by: {'folder' (relative to lib), 'file', 'names'}."""
    import library_db
    names_by_file: dict[tuple[str, str], set[str]] = {}
    lib_rel = library_db.rel_folder(root, lib)
    for row in library_db.find_files(root):
        inside = under(lib_rel, row['folder'])
        if inside is None:
            continue
        for n in (row.get('orig_name'), row.get('cur_name')):
            if n:
                names_by_file.setdefault((inside, row['cur_name']), set()).add(Path(n).stem)
    out = []
    for dp, files in bz.walk_packages(lib):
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
    """norm(name) -> ['year/month', ...], earliest first, for every name a matched Mega file is known by (the library
    video's names) and for every Mega file's own name; ['undated'] where the path has no year/month (the 'free script'
    tier). A name that is dated somewhere is not undated."""
    found: dict[str, set[str]] = {}
    for info in m['pairs'].values():
        for n in videos[info['video']]['names']:
            found.setdefault(bz.norm(n), set()).add(info['month'] or bz.UNDATED)
    for r in archives:
        found.setdefault(bz.norm(Path(r['name']).stem), set()).add(path_month(r['path']) or bz.UNDATED)
    return {k: bz.sort_months(v) for k, v in found.items()}
