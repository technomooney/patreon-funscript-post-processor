"""Find the live Mega folder link in the creator's Discord channel, and settle each candidate once.

Pize only posts the Mega folder link in Discord (next to the bot), and it will change. So the plugin reads the channel's
new messages (discord_history.refresh keeps them in the library database; a later run reads only what is newer), takes
the Mega folder links out of them, newest first, and asks MEGA about each candidate at most once EVER:

    ok       lists archives that belong to this library's videos -> used, and listed again on later runs as before
    dead     MEGA says so for good (not found -9 / unknown folder -15 (seen live), administratively blocked -16 = taken
             down or the owner's account disabled, expired -8, bad key -14, access denied -11, failed permanently -5,
             bad arguments -2), the link
             is malformed, the key opens nothing, the folder is empty -- or it could not be listed three runs in a
             row for some other reason -> never asked about again
    foreign  lists fine but is not this creator's video folder (no archive files, or none of the year/month layout and
             none of the library's videos) -> never asked about again

The answer is in the ledger ('links'), so a dead link costs one request in its life, not one per run. The error numbers
are the MEGA SDK's (include/megaapi.h, MegaError); an answer that is not one of the permanent ones is not taken as proof:
"try again later" kinds (-1 -3 -4 -13 -17 -18 -19 -22 -23 -24), no connection, a timeout and a 5xx settle nothing --
the run goes on without videos, saying why -- and any other failure to list is a strike against the link (three in a
row = dead; one good listing clears them). -6 is one of those: OBSERVED LIVE (2026-12-15) the public-node API answers -6
for removed links, again and again for the same link while other links answer normally -- a takedown / suspended owner
(the SDK's "Terms of Service breached"), not a rate limit. The listing of the link that wins is handed back so the run does not list it a
second time.
"""
import json
import re
import time
import urllib.error

import external_log
from creator_scripts.pize import mega_match as mm

ARCHIVE_EXTS = ('.7z', '.zip', '.rar')
_LINK = re.compile(r'https?://(?:www\.)?mega\.(?:nz|co\.nz)/folder/([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)')
PERMANENT_CODES = {-2, -5, -8, -9, -11, -14, -15, -16}   # bad args, failed permanently, expired, not found, denied, bad key,
#   "bad session" (OBSERVED LIVE 2026-12-15: a folder handle MEGA does not know answers [-15] to the anonymous listing, which
#   uses no session -- so here it means "no such folder"), blocked
RETRY_LATER_CODES = {-1, -3, -4, -13, -17, -18, -19, -22, -23, -24}   # internal, again, rate limit, incomplete, over quota,
#   temporarily unavailable, too many connections, ...   (-6 is deliberately not here: see the module docstring)
STRIKES_TO_DEAD = 3
MAX_CHECKS = 3                      # new candidates asked about per run, newest first


def canonical(url: str) -> str | None:
    """https://mega.nz/folder/<id>#<key> for any spelling of a folder link (a /file/ or sub-folder tail is dropped)."""
    m = _LINK.search(url or '')
    return f'https://mega.nz/folder/{m.group(1)}#{m.group(2)}' if m else None


def folder_links(messages: list[dict]) -> list[dict]:
    """Distinct Mega folder links in stored Discord messages, newest first: [{'url', 'message_id', 'ts'}]. Looks at the
    visible hyperlinks, the base64-hidden ones (decoded when the message was stored) and the plain text."""
    out, seen = [], set()
    for m in sorted(messages, key=lambda m: int(m['message_id']) if str(m['message_id']).isdigit() else 0, reverse=True):
        found = list(json.loads(m.get('decoded_links_json') or '[]')) + list(json.loads(m.get('hrefs_json') or '[]'))
        found += [x.group(0) for x in _LINK.finditer(m.get('text') or '')]
        for u in found:
            c = canonical(u)
            if c and c not in seen:
                seen.add(c)
                out.append({'url': c, 'message_id': str(m['message_id']), 'ts': m.get('ts', '')})
    return out


def _now() -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%S')


def judge(rows: list[dict], vids: list[dict]) -> tuple[str, str]:
    """('ok'|'dead'|'foreign', why) for a folder listing, against the library's videos."""
    files = [r for r in rows if r['is_file']]
    if not files:
        return 'dead', 'the folder is empty'
    if sum(1 for r in files if r['name'] == '?') * 2 > len(files):
        return 'dead', 'the key does not open the file names'
    archives = [r for r in files if r['name'].lower().endswith(ARCHIVE_EXTS)]
    if not archives:
        return 'foreign', 'no archive files in it'
    if any(mm.path_month(r['path']) for r in archives) or mm.match(archives, vids)['pairs']:
        return 'ok', f'{len(archives)} archive(s)'
    return 'foreign', f'{len(archives)} archive(s), but no year/month folders and none of the library\'s videos'


def _recorded(list_folder):
    """*list_folder* that writes every failure to external_log first (MEGA's own error number and words are the only
    evidence of what happened to a link), then re-raises it."""
    def call(url):
        try:
            return list_folder(url)
        except Exception as e:      # noqa: BLE001 -- whatever it is, it is written down
            code = getattr(e, 'code', None)
            external_log.record('mega-api', 'api_error', code if isinstance(code, int) else None,
                                stderr=f'{type(e).__name__}: {e}', target=url, note='folder listing')
            raise
    return call


def _strike(known: dict, url: str, why: str, say) -> None:
    """One failure to list that proves nothing by itself; the third in a row makes the link dead."""
    prev = known.get(url) or {}
    n = (prev.get('strikes', 0) if prev.get('status') == 'suspect' else 0) + 1
    if n >= STRIKES_TO_DEAD:
        known[url] = {'status': 'dead', 'why': f'{why} ({n} runs in a row)', 'at': _now()}
        say(f'  {url[:60]}...: dead ({why}, {n} runs in a row) -- will not be tried again')
    else:
        known[url] = {'status': 'suspect', 'strikes': n, 'why': why, 'at': _now()}
        say(f'  {url[:60]}...: could not be listed ({why}) -- strike {n} of {STRIKES_TO_DEAD}')


def pick(candidates: list[str], ledger: dict, list_folder, vids: list[dict], say=print, max_checks: int = MAX_CHECKS) -> dict:
    """Walk *candidates* (links, best first) and return {'url', 'rows'} of the first one that is ok ({'url': None} when
    none is, with 'why'). Links the ledger already calls dead/foreign are skipped without a request; at most *max_checks*
    new ones are asked about. *list_folder*(url) -> rows (mega_public.list_folder)."""
    import mega_public
    list_folder = _recorded(list_folder)
    known = ledger.setdefault('links', {})
    asked, skipped = 0, 0
    for url in candidates:
        if (known.get(url) or {}).get('status') in ('dead', 'foreign'):
            skipped += 1
            continue
        if asked >= max_checks:
            say(f'  checked {asked} new link(s) this run -- the rest wait for the next one')
            break
        asked += 1
        try:
            rows = list_folder(url)
        except ValueError as e:
            known[url] = {'status': 'dead', 'why': str(e), 'at': _now()}
            say(f'  {url[:60]}...: dead ({e}) -- will not be tried again')
            continue
        except mega_public.MegaRefused as e:
            if e.code in PERMANENT_CODES:
                known[url] = {'status': 'dead', 'why': f'MEGA answered {e.code}', 'at': _now()}
                say(f'  {url[:60]}...: dead (MEGA answered {e.code}: gone, blocked or expired) -- will not be tried again')
            elif e.code in RETRY_LATER_CODES:
                return {'url': None, 'rows': None, 'transient': True, 'why': f'MEGA says try again later ({e}) -- try later'}
            else:
                _strike(known, url, f'MEGA answered {e.code}', say)
            continue
        except urllib.error.HTTPError as e:
            if e.code >= 500:                                     # MEGA itself is having trouble
                return {'url': None, 'rows': None, 'transient': True, 'why': f'MEGA server error {e.code} -- try later'}
            _strike(known, url, f'MEGA refused the request (HTTP {e.code})', say)
            continue
        except OSError as e:                                      # no connection, timeout, ...: says nothing about the link
            return {'url': None, 'rows': None, 'transient': True, 'why': f'could not reach MEGA ({e}) -- try later'}
        except (KeyError, IndexError, TypeError) as e:           # an answer that is not a folder listing
            _strike(known, url, f'unreadable answer ({type(e).__name__})', say)
            continue
        status, why = judge(rows, vids)
        known[url] = {'status': status, 'why': why, 'at': _now()}
        if status == 'ok':
            say(f'  {url[:60]}...: working ({why})')
            return {'url': url, 'rows': rows}
        external_log.record('mega-api', 'verdict', None, target=url, note=f'listing judged {status}: {why}')
        say(f'  {url[:60]}...: {status} ({why}) -- will not be tried again')
    why = (f'no working Mega folder link among {len(candidates)} candidate(s) '
           f'({skipped} already known dead or not this library\'s)') if candidates else 'no Mega folder link in the channel yet'
    return {'url': None, 'rows': None, 'why': why}
