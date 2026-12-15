"""A record of every failed call into a program or service we do not control (mega-get, mega-login, 7z, ffprobe, ffmpeg,
fpcalc, yt-dlp, MEGA's listing API, ...), kept in their own database file, <app home>/external_errors.db (table external_events), so
random exit codes and tool output never clutter app.db (creator profiles, passwords, ...). It is machine-wide, not
per library, because what these tools do follows the machine, the account and the IP address.

Why: our own code can be read and fixed; these cannot, and their errors are often only a line of text on stderr. The
exit code alone is not enough -- MEGA's exit 6 is "too many concurrent connections or transfers" OR "Terms of Service
breached" (a taken-down link / suspended owner) and only the message tells them apart. So every non-zero exit, timeout,
kill and failure to start is stored with the tool's own words, and `python scripts/external_log.py` summarises them.

Only failures are stored (a success says nothing new). The same failure repeating in a row (a wrong 7z password tried
against one archive 20 times) is one row with a repeat count. Secrets never go in: the command line is not stored,
MEGA's link keys (everything after '#') and anything shaped like password=/token=/cookie= are scrubbed from every
text, URLs lose their query string. Under unittest nothing is written unless LIBRARY_TOOLS_HOME points elsewhere
(most tests exercise code that calls this; none may touch the real database). Recording is best effort and never raises -- a locked or unwritable database
must not stop a download. Old rows are pruned to the newest MAX_ROWS.

    external_log.run(cmd, tool='mega-get', target=url, capture_output=True, text=True, timeout=...)
        -- subprocess.run that also records a failure (exceptions are re-raised after being recorded)
    external_log.record_result(tool, completed_process, target=url)   -- for a result obtained some other way
    external_log.record(tool, outcome, exit_code=..., stderr=..., target=..., note=...)   -- anything else (an API answer)
"""
import os
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

MAX_ROWS = 5000
TEXT_LIMIT = 1500           # characters kept of each tool's output (the end of it: that is where the error is)
_PRUNE_EVERY = 200

_SCHEMA = (
    'CREATE TABLE IF NOT EXISTS external_events ('
    'id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, last_at TEXT, tool TEXT, target TEXT, outcome TEXT, '
    'exit_code INTEGER, stderr TEXT, stdout TEXT, note TEXT, repeats INTEGER DEFAULT 1)',
    'CREATE INDEX IF NOT EXISTS external_events_tool ON external_events(tool, exit_code)',
)

# secrets: MEGA link keys and key=value pairs that look like credentials
_KEY_FRAGMENT = re.compile(r'#[A-Za-z0-9_!\-]{12,}')
_CREDENTIAL = re.compile(r'(?i)\b(password|passwd|pass|pw|token|apikey|api_key|secret|cookie|authorization|sid|session)'
                         r'(\s*[=:]\s*|\s+)([^\s,;&"\']+)')
_URL = re.compile(r'https?://[^\s"\'<>]+')

_counter = 0


def scrub(text) -> str:
    """*text* with MEGA keys, credential-looking values and URL query strings removed."""
    if not text:
        return ''
    if isinstance(text, bytes):
        text = text.decode('utf-8', 'replace')
    text = _URL.sub(lambda m: m.group(0).split('?', 1)[0], str(text))
    text = _KEY_FRAGMENT.sub('#<key>', text)
    return _CREDENTIAL.sub(lambda m: f'{m.group(1)}{m.group(2)}<hidden>', text)


def tail(text, limit: int = TEXT_LIMIT) -> str:
    text = scrub(text).strip()
    return text if len(text) <= limit else '...' + text[-limit:]


def clean_target(target: str) -> str:
    """What a call was about, safe to keep: a URL as host+path (no query, no key), a file as its base name."""
    target = (target or '').strip()
    if not target:
        return ''
    if target.lower().startswith(('http://', 'https://')):
        p = urlsplit(target)
        return scrub(f'{p.netloc}{p.path}')[:200]
    return os.path.basename(target)[:200]


def _tool_of(cmd) -> str:
    args = [str(a) for a in cmd]
    base = os.path.basename(args[0]).lower() if args else ''
    base = re.sub(r'\.(exe|bat|cmd)$', '', base)
    if base.startswith('python'):
        for a, b in zip(args, args[1:]):
            if a == '-m':
                return b.replace('_', '-')
    return base or 'unknown'


def _target_of(cmd, tool: str) -> str:
    args = [str(a) for a in cmd]
    for a in args[1:]:
        if a.lower().startswith(('http://', 'https://')):
            return a
    if tool in ('ffprobe', 'ffmpeg', 'fpcalc', '7z', '7za', '7zz'):
        paths = [a for a in args[1:] if not a.startswith('-')
                 and (os.sep in a or a.lower().endswith(('.mp4', '.mkv', '.webm', '.mov', '.avi', '.7z', '.zip', '.rar')))]
        return paths[-1] if paths else ''
    return ''


DB_NAME = 'external_errors.db'
BUSY_TIMEOUT_MS = 30000


def db_path() -> str:
    import app_paths
    return os.path.join(app_paths.app_home(), DB_NAME)


def _connect():
    import sqlite3
    con = sqlite3.connect(db_path(), timeout=BUSY_TIMEOUT_MS / 1000)
    con.row_factory = sqlite3.Row
    con.execute(f'PRAGMA busy_timeout={BUSY_TIMEOUT_MS}')
    con.execute('PRAGMA journal_mode=WAL')
    for stmt in _SCHEMA:
        con.execute(stmt)
    return con


def record(tool: str, outcome: str, exit_code: int | None = None, stderr='', stdout='', target: str = '',
           note: str = '') -> None:
    """Store one failure. *outcome*: 'exit' (non-zero), 'timeout', 'stalled', 'not_started', 'api_error', 'error'.
    Best effort: never raises."""
    global _counter
    if 'unittest' in sys.modules and not os.environ.get('LIBRARY_TOOLS_HOME', '').strip():
        return          # a test that did not point the app home somewhere private must not write to the real one
    try:
        row = (tool, clean_target(target), outcome, exit_code, tail(stderr), tail(stdout), scrub(note)[:300])
        now = time.strftime('%Y-%m-%dT%H:%M:%S')
        con = _connect()
        try:
            with con:
                last = con.execute('SELECT id, tool, target, outcome, exit_code, stderr, stdout, note FROM external_events '
                                   'ORDER BY id DESC LIMIT 1').fetchone()
                if last and tuple(last)[1:] == row:                      # the same failure again: count it, do not repeat it
                    con.execute('UPDATE external_events SET repeats=repeats+1, last_at=? WHERE id=?', (now, last['id']))
                else:
                    con.execute('INSERT INTO external_events(at, last_at, tool, target, outcome, exit_code, stderr, '
                                'stdout, note) VALUES(?,?,?,?,?,?,?,?,?)', (now, now) + row)
                _counter += 1
                if _counter % _PRUNE_EVERY == 0:
                    con.execute('DELETE FROM external_events WHERE id <= (SELECT MAX(id) FROM external_events) - ?',
                                (MAX_ROWS,))
        finally:
            con.close()
    except Exception:       # noqa: BLE001 -- see the module docstring
        pass


def record_result(tool: str, result, target: str = '', note: str = '') -> None:
    """Record a finished process (subprocess.CompletedProcess or alike) when it did not exit 0. -1 is our own kill."""
    code = getattr(result, 'returncode', None)
    if code == 0:
        return
    record(tool, 'stalled' if code == -1 else 'exit', code, getattr(result, 'stderr', ''), getattr(result, 'stdout', ''),
           target, note)


def run(cmd, *, tool: str | None = None, target: str = '', note: str = '', **kwargs):
    """subprocess.run(cmd, **kwargs) that records a failure. A timeout or a failure to start is recorded and re-raised."""
    tool = tool or _tool_of(cmd)
    target = target or _target_of(cmd, tool)
    try:
        result = subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired as e:
        record(tool, 'timeout', None, e.stderr or '', e.stdout or '', target, f'{note} timed out after {e.timeout}s'.strip())
        raise
    except OSError as e:
        record(tool, 'not_started', None, '', '', target, f'{note} {type(e).__name__}: {e}'.strip())
        raise
    record_result(tool, result, target, note)
    return result


# ---------------------------------------------------------------------------
# Reading it back
# ---------------------------------------------------------------------------

def summary(limit: int = 25) -> list[dict]:
    """Per tool / exit code / message: how many times, first and last seen, newest first."""
    con = _connect()
    try:
        rows = con.execute(
            'SELECT tool, outcome, exit_code, SUBSTR(stderr, -160) AS message, SUM(repeats) AS times, '
            'MIN(at) AS first_seen, MAX(last_at) AS last_seen, COUNT(DISTINCT target) AS targets '
            'FROM external_events GROUP BY tool, outcome, exit_code, SUBSTR(stderr, -160) '
            'ORDER BY last_seen DESC LIMIT ?', (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def _main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description='Failures of outside programs and services (mega-get, 7z, ffprobe, ...).')
    ap.add_argument('--tool', help='only this tool, e.g. mega-get')
    ap.add_argument('--recent', type=int, default=0, metavar='N', help='the newest N rows in full instead of the summary')
    a = ap.parse_args()
    con = _connect()
    try:
        total = con.execute('SELECT COALESCE(SUM(repeats), 0) FROM external_events').fetchone()[0]
    finally:
        con.close()
    if a.recent:
        con = _connect()
        try:
            q = 'SELECT * FROM external_events' + (' WHERE tool=?' if a.tool else '') + ' ORDER BY id DESC LIMIT ?'
            for r in con.execute(q, ((a.tool, a.recent) if a.tool else (a.recent,))):
                print(f'{r["last_at"]}  {r["tool"]}  {r["outcome"]}  exit={r["exit_code"]}  x{r["repeats"]}  {r["target"]}')
                for label in ('stderr', 'stdout', 'note'):
                    if r[label]:
                        print(f'    {label}: {r[label][-400:]}')
        finally:
            con.close()
        return
    print(f'{total} recorded failure(s) in total.')
    for r in summary(200):
        if a.tool and r['tool'] != a.tool:
            continue
        print(f'  {r["last_seen"]}  {r["tool"]:10} {r["outcome"]:11} exit={r["exit_code"]!s:5} x{r["times"]:<4} '
              f'({r["targets"]} target(s), since {r["first_seen"][:10]})  {r["message"].strip()[-120:]!r}')


if __name__ == '__main__':
    try:
        _main()
    except KeyboardInterrupt:
        print('\nCancelled.')
        sys.exit(130)
