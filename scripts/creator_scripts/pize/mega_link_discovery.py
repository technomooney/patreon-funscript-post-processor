"""Find the live Mega folder link in the creator's Discord channel, and settle each candidate once.

Pize only posts the Mega folder link in Discord (next to the bot), and it will change. So the plugin reads the channel's
new messages (discord_history.refresh keeps them in the library database; a later run reads only what is newer), takes
the Mega folder links out of them, newest first, and asks MEGA about each candidate at most once EVER:

    ok       lists archives that belong to this library's videos -> used, and listed again on later runs as before
    dead     no listing could be had: MEGA answers with an error (gone / blocked / expired / anything but "slow down"),
             refuses the request, sends something unreadable, the link is malformed, the key opens nothing, or the
             folder is empty -> never asked about again
    foreign  lists fine but is not this creator's video folder (no archive files, or none of the year/month layout and
             none of the library's videos) -> never asked about again

The answer is in the ledger ('links'), so a dead link costs one request in its life, not one per run. Only "could not
reach MEGA at all" (no connection, timeout, a server error) and "slow down" settle nothing: a link that cannot be listed
while MEGA is answering is as good as dead, but a machine that is offline must not condemn good links. Discovery stops
there and the run goes on without videos, saying why.
The listing of the link that wins is handed back so the run does not list it a second time.
"""
import json
import re
import time
import urllib.error

from creator_scripts.pize import mega_match as mm

ARCHIVE_EXTS = ('.7z', '.zip', '.rar')
_LINK = re.compile(r'https?://(?:www\.)?mega\.(?:nz|co\.nz)/folder/([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)')
SLOW_DOWN_CODES = {-3, -4, -6}      # try again later / rate limited / too many requests: says nothing about the link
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


def pick(candidates: list[str], ledger: dict, list_folder, vids: list[dict], say=print, max_checks: int = MAX_CHECKS) -> dict:
    """Walk *candidates* (links, best first) and return {'url', 'rows'} of the first one that is ok ({'url': None} when
    none is, with 'why'). Links the ledger already calls dead/foreign are skipped without a request; at most *max_checks*
    new ones are asked about. *list_folder*(url) -> rows (mega_public.list_folder)."""
    import mega_public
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
            if e.code in SLOW_DOWN_CODES:
                return {'url': None, 'rows': None, 'why': f'MEGA asked us to slow down ({e}) -- try later'}
            known[url] = {'status': 'dead', 'why': f'MEGA answered {e.code}', 'at': _now()}
            say(f'  {url[:60]}...: dead (MEGA answered {e.code}: gone, expired or blocked) -- will not be tried again')
            continue
        except urllib.error.HTTPError as e:
            if e.code >= 500:                                     # MEGA itself is having trouble
                return {'url': None, 'rows': None, 'why': f'MEGA server error {e.code} -- try later'}
            known[url] = {'status': 'dead', 'why': f'MEGA refused the request ({e.code})', 'at': _now()}
            say(f'  {url[:60]}...: dead (MEGA refused the request, HTTP {e.code}) -- will not be tried again')
            continue
        except OSError as e:                                      # no connection, timeout, ...: says nothing about the link
            return {'url': None, 'rows': None, 'why': f'could not reach MEGA ({e}) -- try later'}
        except (KeyError, IndexError, TypeError) as e:           # an answer that is not a folder listing
            known[url] = {'status': 'dead', 'why': f'unreadable answer ({type(e).__name__})', 'at': _now()}
            say(f'  {url[:60]}...: dead (MEGA\'s answer is not a folder listing) -- will not be tried again')
            continue
        status, why = judge(rows, vids)
        known[url] = {'status': status, 'why': why, 'at': _now()}
        if status == 'ok':
            say(f'  {url[:60]}...: working ({why})')
            return {'url': url, 'rows': rows}
        say(f'  {url[:60]}...: {status} ({why}) -- will not be tried again')
    why = (f'no working Mega folder link among {len(candidates)} candidate(s) '
           f'({skipped} already known dead or not this library\'s)') if candidates else 'no Mega folder link in the channel yet'
    return {'url': None, 'rows': None, 'why': why}
