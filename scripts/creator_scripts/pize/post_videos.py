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
Zero or several posts: nothing is fetched and the package is listed (no post / review). Links to Patreon itself, the
eroscripts thread, Pize's own pixeldrain/mega links (old, dead routes -- the Mega folder is the source of those) are never
tried; only links of a site the downloader supports are.
"""
import os
import re
from urllib.parse import urlparse

from creator_scripts.pize import bot_zip_import as bz
from creator_scripts.pize import mega_match as mm
from creator_scripts.pize import script_reconcile as rc

SKIP_DOMAINS = ('patreon.com', 'eroscripts.com', 'pixeldrain.com', 'mega.nz', 'mega.co.nz', 'discord.com', 'discord.gg')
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


def video_links(links: list[str], supported) -> list[str]:
    """The links worth trying, in the post's order, without repeats: a supported site, and not one of SKIP_DOMAINS.
    *supported*(link) -> bool tells whether the downloader has a handler for it."""
    out, seen = [], set()
    for link in links:
        host = urlparse(link).netloc.lower()
        if link in seen or any(host == d or host.endswith('.' + d) for d in SKIP_DOMAINS):
            continue
        if supported(link):
            seen.add(link)
            out.append(link)
    return out


def _title_match(stem: str, title: str) -> bool:
    return bz.skey(stem) == bz.skey(title) or mm.trimmed_equal(stem, title) or mm.trimmed_equal(title, stem)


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


def plan(base_path: str, lib: str, posts_root: str, is_video, links_of, supported, ledger: dict | None = None) -> dict:
    """{'tasks': [{'folder', 'basename', 'links', 'post'}], 'no_post': [folder], 'no_link': [(folder, post title)],
    'review': [(folder, why)]} for every script-only package under *lib*."""
    res = {'tasks': [], 'no_post': [], 'no_link': [], 'review': []}
    all_posts = posts(posts_root)
    stems = {}
    for rec in (ledger or {}).get('scripts', {}).values():
        stems.setdefault(rec.get('folder'), rec.get('stem'))
    for pkg in rc.script_only_folders(lib, is_video):
        if pkg['manual']:
            continue
        stem = stems.get(pkg['folder']) or os.path.basename(pkg['folder'])
        hits = match(stem, all_posts, links_of)
        if not hits:
            res['no_post'].append(pkg['folder'])
            continue
        if len(hits) > 1:
            res['review'].append((pkg['folder'], 'several posts could be this video: ' + '; '.join(h['title'][:50] for h in hits)))
            continue
        links = video_links(links_of(hits[0]), supported)
        if not links:
            res['no_link'].append((pkg['folder'], hits[0]['title']))
            continue
        res['tasks'].append({'folder': os.path.join(lib, pkg['folder']), 'basename': stem, 'links': links, 'post': hits[0]['folder']})
    return res
