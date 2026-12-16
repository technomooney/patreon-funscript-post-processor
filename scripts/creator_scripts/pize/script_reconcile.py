"""Scripts that landed in a folder of their own although their video is in a near-named folder.

The bot zip names a video one way ('[FXX] 【MP4】発情ネコと正常位(完)') and the library may know the same video by another
('[FXX] 発情ネコと正常位(完)': a label added or dropped somewhere along the way). The importer files by exact name, so the
new scripts make a script-only folder next to the video's own folder. This step finds those and, when it can PROVE they
belong together, moves the scripts into the video's folder:

  1. the names differ only by DELETED words (mega_match.trimmed_equal: not one word replaced by another -- 'マジカルレイサ'
     and 'ココナ' are different titles, however alike the rest of the name is), and exactly one video folder qualifies;
  2. the scripts' length fits the video: the longest script ends within CONFIRM_SECONDS of the video's end and none runs
     past it. Bot scripts end exactly with the video (measured on the first 10 pairs: to the tenth of a second).

Name alone is not enough and neither is length alone (two Harechippai titles share a 112.5 s video), so both are needed.
What cannot be proven is listed for review and left exactly as it is; a script-only folder with no near-named video simply
waits for its video. The move uses the importer's own rules (same variant replaces the old one, identical variants merge,
old files go to .trash) and is journaled, so undo moves everything back. The decision is remembered in the ledger
('aliases'), so a later re-import of that zip stem goes to the video's folder instead of re-making the script-only one.
"""
import os
from pathlib import Path

from creator_scripts.pize import bot_zip_import as bz
from creator_scripts.pize import mega_match as mm
from creator_scripts.pize import package_scripts as ps

CONFIRM_SECONDS = 1.0


def _packages(lib: str, is_video) -> tuple[list[dict], list[dict]]:
    """(script-only folders, video folders), relative to *lib*. Dot and underscore folders (.trash, scratch) are skipped."""
    orphans, videos = [], []
    for dp, dirs, files in os.walk(lib):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not d.startswith('_'))
        if dp == lib:
            continue
        vids = sorted(f for f in files if is_video(f))
        scripts = sorted(f for f in files if f.lower().endswith('.funscript'))
        rel = os.path.relpath(dp, lib)
        if vids:
            videos.append({'folder': rel, 'videos': vids, 'manual': '.manual' in files})
        elif scripts:
            orphans.append({'folder': rel, 'scripts': scripts, 'manual': '.manual' in files})
    return orphans, videos


def script_only_folders(lib: str, is_video) -> list[dict]:
    """The script-only package folders under *lib* ({'folder', 'scripts', 'manual'}), dot and underscore folders skipped."""
    return _packages(lib, is_video)[0]


def _candidates(orphan_name: str, videos: list[dict]) -> list[tuple[dict, str]]:
    """(video folder, video stem) pairs whose video name differs from *orphan_name* by deleted words only."""
    out = []
    for v in videos:
        hit = None
        for f in v['videos']:
            stem = Path(f).stem
            if mm.trimmed_equal(orphan_name, stem) or mm.trimmed_equal(stem, orphan_name):
                hit = stem
                break
        if hit is None and (mm.trimmed_equal(orphan_name, os.path.basename(v['folder']))
                            or mm.trimmed_equal(os.path.basename(v['folder']), orphan_name)):
            hit = Path(v['videos'][0]).stem
        if hit is not None:
            out.append((v, hit))
    return out


def confirm(script_seconds: list[float], video_seconds: float | None) -> tuple[bool, str]:
    """Do these script lengths fit a video of *video_seconds*? (ok, why not)"""
    if not video_seconds:
        return False, "the video's length could not be read"
    if not script_seconds:
        return False, 'the scripts have no readable length'
    longest = max(script_seconds)
    if longest > video_seconds + CONFIRM_SECONDS:
        return False, f'a script runs {longest - video_seconds:.1f} s past the video ({longest:.1f} s against {video_seconds:.1f} s)'
    if video_seconds - longest > CONFIRM_SECONDS:
        return False, f'the longest script ends {video_seconds - longest:.1f} s before the video ({longest:.1f} s against {video_seconds:.1f} s)'
    return True, ''


def reconcile(base_path: str, lib: str, is_video, video_seconds, script_seconds, ledger: dict, save,
              dry_run: bool = False) -> dict:
    """Move provable script-only folders into their video's folder. *video_seconds*(path) and *script_seconds*(path) read the
    lengths. Returns {'moved': [(from, to, files)], 'review': [(folder, why)], 'waiting': [folder], 'notes': [...]}."""
    orphans, videos = _packages(lib, is_video)
    res = {'moved': [], 'review': [], 'waiting': [], 'notes': []}
    stems: dict = {}                                        # script folder -> the zip stem its scripts are named by
    for rec in ledger.get('scripts', {}).values():
        stems.setdefault(rec.get('folder'), rec.get('stem'))
    for o in orphans:
        if o['manual']:
            continue
        ostem = stems.get(o['folder']) or os.path.basename(o['folder'])
        cands = _candidates(ostem, videos)
        if not cands:
            res['waiting'].append(o['folder'])
            continue
        if len(cands) > 1:
            res['review'].append((o['folder'], 'several video folders have a near name: ' + '; '.join(v['folder'] for v, _ in cands)))
            continue
        target, vstem = cands[0]
        if target['manual']:
            res['review'].append((o['folder'], f'{target["folder"]} is marked .manual'))
            continue
        vpath = os.path.join(lib, target['folder'], next(f for f in target['videos'] if Path(f).stem == vstem))
        paths = [os.path.join(lib, o['folder'], f) for f in o['scripts']]
        ok, why = confirm([d for d in (script_seconds(p) for p in paths) if d], video_seconds(vpath))
        if not ok:
            res['review'].append((o['folder'], f'near-named video {target["folder"]}, but {why}'))
            continue
        if not dry_run:
            bz._place_sets(base_path, os.path.join(lib, target['folder']), vstem, ps.script_sets(paths, ostem), res['notes'],
                           from_scratch=False)
            for rec in ledger.get('scripts', {}).values():
                if rec.get('folder') == o['folder']:
                    rec['folder'] = target['folder']
            ledger.setdefault('aliases', {})[ostem] = {'folder': target['folder'], 'stem': vstem}
            save()
        res['moved'].append((o['folder'], target['folder'], len(paths)))
    return res
