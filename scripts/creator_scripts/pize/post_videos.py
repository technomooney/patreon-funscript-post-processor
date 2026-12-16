"""Videos for script-only packages, fetched from the Patreon post that announced them.

A creator's Patreon post names the video and links its SOURCE (iwara, hanime1.me, rule34video, ...). When the bot zip has
scripts for a video that is not in the library -- and the Mega folder has not got it either -- the post is where to get it.
This module only PLANS: it pairs each script-only package with its post and hands the downloader (downloadContent.
find_and_download, which already picks the best version up to MAX_RESOLUTION, retries, logs failures and resumes by folder)
a task per package: download into the package folder, named after the scripts' stem so the files pair up.

A package and a post are paired only when it is certain, never by fuzzy similarity:
  1. the package name carries a site video id ('[V48YD8xF7QSQ94]') that one of the post's links also carries; or
  2. the package name equals the post title (punctuation, case and invisible characters ignored); or
  3. they differ by deleted words only (mega_match.trimmed_equal -- the same rule as script_reconcile).
Zero or several posts: nothing is fetched and the package is listed (no post / review). Links to Patreon itself and Pize's
own pixeldrain/mega links (old, dead routes -- the Mega folder is the source of those) are never tried; only links of a site
the downloader supports are. The eroscripts script thread is tried LAST (its handler fetches the one video the thread's
first post links, never scripts): after the direct links, because it needs the forum login.

A post often links more than one video (a VR version, an older video by the same artist), and its first link is not always
the one the scripts were made for (seen live: the 春原シュン_春原ココナ post's first iwara link was another character's
video; the rule34.us link of 'annie and zoey' was a 42 s clip of a 300 s video). So the plugin hands the downloader ONE link
per package at a time and settle() judges each download by length (script_reconcile.confirm, the same 1 s rule): the video
that fits gets the scripts' name; one a script runs PAST goes to .trash and its link is remembered in the ledger
('post_links', link -> 'wrong'), so it is never fetched again and the post's next link is tried instead. A video LONGER than
its scripts is kept for review, never trashed (user: a script may just have no point at the very end of the video).
"""
import os
import re
from pathlib import Path
from urllib.parse import urlparse

from creator_scripts.pize import bot_zip_import as bz
from creator_scripts.pize import mega_match as mm
from creator_scripts.pize import script_reconcile as rc

SKIP_DOMAINS = ('patreon.com', 'pixeldrain.com', 'mega.nz', 'mega.co.nz', 'discord.com', 'discord.gg')
LAST_DOMAINS = ('eroscripts.com',)   # the script thread: links the right video too (live: annie and zoey), but via a login -- last
_POST = re.compile(r'^\W*\[(\d+)\]\s+(\d{4}-\d{2}-\d{2})\s+(.*)$')
_SITE_ID = re.compile(r'\[([A-Za-z0-9_-]{10,16})\]')
_LINK_ID = re.compile(r'iwara\.(?:tv|ai)/video/([A-Za-z0-9]+)', re.I)


def posts(posts_root: str) -> list[dict]:
    """The post folders under *posts_root*: {'folder' (absolute), 'id', 'date', 'title', 'desc'}."""
    out = []
    if not os.path.isdir(posts_root):
        return out
    for name in sorted(os.listdir(posts_root)):
        m = _POST.match(name)
        path = os.path.join(posts_root, name)
        if m and os.path.isdir(path):
            out.append({'folder': path, 'id': m.group(1), 'date': m.group(2), 'title': m.group(3).strip(),
                        'desc': os.path.join(path, 'description.json')})
    return out


def video_links(links: list[str], supported, wrong=()) -> list[str]:
    """The links worth trying, in the post's order, without repeats: a supported site, not one of SKIP_DOMAINS, and not a
    link that already gave a video the scripts do not fit (*wrong*). *supported*(link) -> bool tells whether the downloader
    has a handler for it."""
    out, seen = [], set(wrong)
    for link in links:
        if link in seen or _host_in(link, SKIP_DOMAINS):
            continue
        if supported(link):
            seen.add(link)
            out.append(link)
    return sorted(out, key=lambda link: _host_in(link, LAST_DOMAINS))     # stable: the post's order otherwise


def _host_in(link: str, domains) -> bool:
    host = urlparse(link).netloc.lower()
    return any(host == d or host.endswith('.' + d) for d in domains)


def _title_match(stem: str, title: str) -> bool:
    return bz.skey(stem) == bz.skey(title) or mm.near_name(stem, title)


def match(stem: str, candidates: list[dict], links_of) -> list[dict]:
    """The posts that certainly are *stem*'s. Posts with the same title (or one deleted words away) win over posts that merely
    mention the video's id -- a vote post lists candidate videos' links -- and only when there are none do the id hits count."""
    titled = [p for p in candidates if _title_match(stem, p['title'])]
    if titled:
        return titled
    ids = set(_SITE_ID.findall(stem))
    if not ids:
        return []
    by_id = [p for p in candidates if any(i in ids for link in links_of(p) for i in _LINK_ID.findall(link))]
    if len(by_id) > 1:      # the package name is the post's title plus the site's tags ('[id] [Source]'): the post it starts with
        starts = [p for p in by_id if bz.skey(p['title']) and bz.skey(stem).startswith(bz.skey(p['title']))]
        if starts:
            return starts
    return by_id


def id_links(stem: str) -> list[str]:
    """The video's own page when the scripts' name carries its Iwara id ('Iwara - <title> [l2optgvyRt2hxx] [Source]'): the bot
    names scripts after the video they were made for, so this is tried before the post's links (seen live: a post linked
    another character's video by mistake, while its scripts named the right id)."""
    if 'iwara' not in stem.casefold():
        return []
    return [f'https://www.iwara.tv/video/{i}' for i in dict.fromkeys(_SITE_ID.findall(stem)) if not i.isdigit()]


def wrong_links(ledger: dict | None) -> set[str]:
    """Links that gave a video the scripts do not fit (settle), never to be fetched again."""
    return {k for k, v in (ledger or {}).get('post_links', {}).items() if v == 'wrong'}


def length_verdict(script_seconds: list[float], video_seconds: float) -> tuple[str, str]:
    """'fits' (the longest script ends within script_reconcile.CONFIRM_SECONDS of the video's end), 'wrong' (a script runs
    past the video's end: impossible for the scripts' own video) or 'longer' (the video goes on after the scripts end:
    proves nothing -- a script may simply have no point at the very end, so it is never treated as the wrong video)."""
    longest = max(script_seconds)
    if longest > video_seconds + rc.CONFIRM_SECONDS:
        return 'wrong', f'a script runs {longest - video_seconds:.1f} s past the video ({longest:.1f} s against {video_seconds:.1f} s)'
    if video_seconds - longest > rc.CONFIRM_SECONDS:
        return 'longer', f'the video runs {video_seconds - longest:.1f} s past the scripts ({video_seconds:.1f} s against {longest:.1f} s)'
    return 'fits', ''


LOOP_CORRELATION = 0.9   # scripts whose motion repeats this closely at the video's length are a loop of it


def _loops_every(folder: str, names: list[str], period: float) -> bool:
    """Do the main scripts repeat with *period* seconds (the video's length)? A script made for a short animation played on
    repeat runs far past the clip's end (live: 'annie and zoey', 300 s of script for a 42 s clip, repeating every 10.5 s)."""
    import bisect
    import json
    import statistics
    mains = [f for f in names if f.lower().endswith('.funscript') and bz.split_axis(Path(f).stem)[1] == '']
    for f in mains:
        try:
            with open(os.path.join(folder, f), encoding='utf-8') as fh:
                acts = sorted((a['at'] / 1000, a['pos']) for a in json.load(fh)['actions'])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if len(acts) < 4 or acts[-1][0] < 2 * period:
            continue
        t = [a[0] for a in acts]

        def pos(x):
            i = bisect.bisect_left(t, x)
            if i <= 0 or i >= len(t):
                return acts[0][1] if i <= 0 else acts[-1][1]
            (t0, p0), (t1, p1) = acts[i - 1], acts[i]
            return p0 + (p1 - p0) * (x - t0) / ((t1 - t0) or 1)
        grid = [pos(i / 10) for i in range(int(t[-1] * 10))]
        lag = int(round(period * 10))
        try:
            if statistics.correlation(grid[:-lag], grid[lag:]) >= LOOP_CORRELATION:
                return True
        except statistics.StatisticsError:
            continue
    return False


def settle(base_path: str, folder: str, stem: str, before: set, is_video, video_seconds, script_seconds) -> dict:
    """After one download into package *folder* (*before* = its file names beforehand): keep the video the scripts fit, named
    after them (*stem* + its extension); move the ones a script runs past (length_verdict 'wrong') to .trash. A video that
    is longer than the scripts, or whose length cannot be read, is left where it is and reported for review. Journaled, so undo puts everything back.
    Returns {'fitted': file name or None, 'wrong': [(name, why)], 'unsure': [(name, why)]}."""
    import action_log
    names = os.listdir(folder)
    lengths = [d for d in (script_seconds(os.path.join(folder, f)) for f in names if f.lower().endswith('.funscript')) if d]
    res = {'fitted': None, 'wrong': [], 'unsure': []}
    fits = []
    for f in sorted(n for n in names if n not in before and is_video(n)):
        seconds = video_seconds(os.path.join(folder, f))
        if not seconds or not lengths:
            res['unsure'].append((f, "the video's length could not be read" if not seconds else 'the scripts have no length'))
            continue
        kind, why = length_verdict(lengths, seconds)
        if kind == 'wrong' and _loops_every(folder, names, seconds):
            kind, why = 'loop', why + f', but the scripts repeat every {seconds:.1f} s: a loop of this video'
        if kind == 'loop':
            res['unsure'].append((f, why + ' -- kept'))
        elif kind == 'fits':
            fits.append(f)
        elif kind == 'longer':
            res['unsure'].append((f, why + ' -- kept: a script without a point at the very end looks like this too'))
        else:
            res['wrong'].append((f, why))
            bz._trash(base_path, os.path.join(folder, f))
    if len(fits) > 1:
        res['unsure'] += [(f, 'several downloads fit the scripts -- left as they are') for f in fits]
    elif fits:
        f = fits[0]
        target = stem + os.path.splitext(f)[1]
        if f != target and not os.path.exists(os.path.join(folder, target)):
            os.rename(os.path.join(folder, f), os.path.join(folder, target))
            action_log.record('rename', old_path=os.path.join(folder, f), new_path=os.path.join(folder, target))
            f = target
        res['fitted'] = f
    return res


def plan(lib: str, posts_root: str, is_video, links_of, supported, ledger: dict | None = None) -> dict:
    """{'tasks': [{'folder', 'basename', 'links', 'post'}], 'no_post': [folder], 'no_link': [(folder, post title)],
    'review': [(folder, why)]} for every script-only package under *lib*."""
    res = {'tasks': [], 'no_post': [], 'no_link': [], 'review': []}
    all_posts = posts(posts_root)
    stems = bz.stems_by_folder(ledger)
    for pkg in rc.script_only_folders(lib, is_video):
        if pkg['manual']:
            continue
        stem = stems.get(pkg['folder']) or os.path.basename(pkg['folder'])
        hits = match(stem, all_posts, links_of)
        own = id_links(stem)
        if len(hits) > 1 and not own:
            res['review'].append((pkg['folder'], 'several posts could be this video: ' + '; '.join(h['title'][:50] for h in hits)))
            continue
        if not hits and not own:
            res['no_post'].append(pkg['folder'])
            continue
        post = hits[0] if len(hits) == 1 else None
        links = video_links(own + (links_of(post) if post else []), supported, wrong_links(ledger))
        if not links:
            res['no_link'].append((pkg['folder'], post['title'] if post else stem))
            continue
        res['tasks'].append({'folder': os.path.join(lib, pkg['folder']), 'basename': stem, 'links': links,
                             'post': post['folder'] if post else None})
    return res
