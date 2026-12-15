"""Small file operations on a package folder (a video and its scripts) shared by the Pize library tools.

A *set* is one variant's scripts -- tag -> {axis: path}, axis '' being the main script ('X(medium).funscript',
'X(medium).roll.funscript', ...). These were part of the old pixeldrain-archives plugin; the bot-zip importer and the
library layout keep only what they use.
"""
import os
import shutil
from pathlib import Path

import action_log
import extract_variant_archives as eva

ScriptSets = dict[str, dict[str, str]]


def split_axis(stem: str) -> tuple[str, str]:
    for sfx in eva._AXIS_SUFFIXES:
        if stem.endswith(sfx):
            return stem[: -len(sfx)], sfx
    return stem, ''


def funscript_base(name: str) -> str:
    return split_axis(Path(name).stem)[0]


def script_rest(script_name: str, video_stem: str) -> tuple[str, str]:
    """(variant tag, axis) of a funscript relative to the video it belongs to --
    'A(medium).roll.funscript' vs video 'A' -> ('(medium)', '.roll')."""
    base, axis = split_axis(Path(script_name).stem)
    tag = base[len(video_stem):] if base.startswith(video_stem) else ''
    return tag, axis


def script_sets(paths: list[str], video_stem: str, strict: bool = False) -> ScriptSets:
    """Group funscript *paths* belonging to *video_stem* into variant sets. *strict*: skip scripts not named after the
    video (unrelated strays in the same folder) instead of counting them as its untagged set."""
    sets: ScriptSets = {}
    for p in paths:
        base = funscript_base(os.path.basename(p))
        if strict and not base.startswith(video_stem):
            continue
        tag, axis = script_rest(os.path.basename(p), video_stem)
        sets.setdefault(tag, {}).setdefault(axis, p)
    return sets


def scripts_for_video(folder: str, video_stem: str, all_video_stems: list[str]) -> list[str]:
    """The funscripts in *folder* that belong to *video_stem*: in a one-video folder every script; otherwise those whose
    name starts with it -- and with no longer video stem that also matches ('ホシノ' vs 'ホシノ＋')."""
    names = [f for f in os.listdir(folder) if f.lower().endswith('.funscript')]
    if len(all_video_stems) <= 1:
        return sorted(os.path.join(folder, f) for f in names)
    out = []
    for f in names:
        stem = Path(f).stem
        owners = [v for v in all_video_stems if stem.startswith(v)]
        if owners and max(owners, key=len) == video_stem:
            out.append(os.path.join(folder, f))
    return sorted(out)


def folder_sets(folder: str, video_stem: str) -> ScriptSets:
    import downloadContent as dc
    stems = [Path(f).stem for f in os.listdir(folder) if dc._is_video_filename(f)]
    return script_sets(scripts_for_video(folder, video_stem, stems), video_stem, strict=True)


def move(src: str, dst: str) -> None:
    """Move a real library file -- journaled as a rename so undo moves it back instead of deleting the only copy.
    Never overwrites: an occupied name gets ' [2]', ' [3]'..."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.exists(dst):
        stem, ext = os.path.splitext(dst)
        n = 2
        while os.path.exists(f'{stem} [{n}]{ext}'):
            n += 1
        dst = f'{stem} [{n}]{ext}'
    shutil.move(src, dst)
    action_log.record('rename', old_path=src, new_path=dst)


def put(src: str, dst: str, from_scratch: bool) -> None:
    """Place a script/video in the library. From a scratch folder it is a new file (undo deletes it); from another
    library folder it is a journaled move."""
    if from_scratch:
        shutil.move(src, dst)
        action_log.record('copy', dst=dst)
    else:
        move(src, dst)
