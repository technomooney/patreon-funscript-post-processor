import base64
import concurrent.futures
import queue
import tempfile
import threading
import hashlib
import re
import json
import mimetypes
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import types
import glob
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from urllib.parse import urlparse, quote, unquote, parse_qs
from dotenv import load_dotenv
import undetected_chromedriver as uc
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, WebDriverException
import urllib3.exceptions
import action_log
import markers
import creator_config
import collection_redownload_queue
import external_links
import folder_log
import library_db
import report_store
import net_stats
import remote_cache_relay
import run_stats
import link_probe
import link_probe_browser
import external_log
import mega_cooldown
import mega_public
import browser_defaults
import browser_session
import funscript_utils
import fetch_diagnostics
import link_decoder

load_dotenv(os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.env')))

# Prepend the venv bin directory to PATH so that ffmpeg/ffprobe installed there
# by setup_config.py are found by shutil.which even when the venv isn't activated.
_VENV_BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         '.venv',
                         'Scripts' if sys.platform == 'win32' else 'bin')
if os.path.isdir(_VENV_BIN) and _VENV_BIN not in os.environ.get('PATH', ''):
    os.environ['PATH'] = _VENV_BIN + os.pathsep + os.environ.get('PATH', '')

# Ensure stdout is UTF-8 on all platforms so Unicode filenames print cleanly.
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

# Matches any ANSI/VT escape sequence (e.g. ESC[8m makes text invisible).
_ANSI_ESCAPE_RE = re.compile(r'\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')


def _safe(s: str) -> str:
    """Strip ANSI escape sequences and C0/C1 control characters from *s*.

    Strips C0 (U+0000-U+001F), DEL (U+007F), and C1 (U+0080-U+009F).
    C1 characters are particularly dangerous: U+0090 (DCS) and U+009D (ST)
    appear in mojibake filenames and put the terminal into a hidden-input state,
    making all subsequent output invisible.
    Printable Unicode (CJK, emoji, etc.) is preserved.
    """
    s = _ANSI_ESCAPE_RE.sub('', s)
    return ''.join(c for c in s if not (ord(c) < 0x20 or 0x7f <= ord(c) <= 0x9f) or c in '\n\t')

# ---------------------------------------------------------------------------
# In-place status line — updates a single terminal line without scrolling.
# A monkey-patched print() clears the status before every real log line.
# Disabled automatically when stdout is not a TTY (e.g. log files, CI).
# ---------------------------------------------------------------------------

_STATUS_TTY: bool = sys.stdout.isatty()
_status_active: str = ''        # current status text, '' means nothing shown
_builtin_print = print          # save reference before we shadow it


def _set_status(msg: str) -> None:
    """Write *msg* as an overwriting status line (no newline, TTY only)."""
    global _status_active
    if not _STATUS_TTY:
        return
    cols = shutil.get_terminal_size(fallback=(120, 24)).columns
    line = msg[:cols - 1].ljust(cols - 1)
    sys.stdout.write(f'\r{line}')
    sys.stdout.flush()
    _status_active = msg


def _clear_status() -> None:
    """Erase the status line so a regular print can take its place."""
    global _status_active
    if not _STATUS_TTY or not _status_active:
        return
    cols = shutil.get_terminal_size(fallback=(120, 24)).columns
    sys.stdout.write('\r' + ' ' * (cols - 1) + '\r')
    sys.stdout.flush()
    _status_active = ''


def print(*args, **kwargs):  # noqa: A001
    _clear_status()
    _builtin_print(*args, **kwargs)


_KEYRING_SERVICE = 'patreon-funscript-video-downloader'


def _get_secret(key: str, default: str = '') -> str:
    """Read a secret from the OS keyring, falling back to .env / environment variables."""
    try:
        import keyring
        value = keyring.get_password(_KEYRING_SERVICE, key)
        if value:
            return value
    except Exception:
        pass
    return os.getenv(key, default)


# ------------------------------------------------------------------------
# File hashing — used for duplicate detection within a session and on disk.
# ---------------------------------------------------------------------------

def _file_hash(path: str, block_size: int = 1 << 20, show_progress: bool = True) -> str:
    """Return the SHA-256 hex digest of *path*, reading in 1 MB chunks."""
    h = hashlib.sha256()
    name = os.path.basename(path)
    done = 0
    last_reported = -1
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(block_size), b''):
            h.update(chunk)
            done += len(chunk)
            if show_progress:
                mb = done // (1 << 20)
                if mb // 50 != last_reported // 50:
                    _set_status(f'  hashing {_safe(name)}... {mb} MB')
                    last_reported = mb
    return h.hexdigest()


# Maps hash → final saved path for every file downloaded in this session.
# Lets us detect when two different links resolve to the exact same content.
_session_hashes: dict[str, str] = {}

# Original filename captured by _direct_fetch from Content-Disposition or URL.
# Reset before each download attempt; read by find_and_download after the handler returns.
_last_fetch_original_name: str | None = None
# Set by download_mega on failure so the caller can include it in the report.
_last_mega_filename_hint: str = 'unknown'

# Set True by _direct_fetch when a pre-download check determines the file already exists.
# find_and_download reads this to distinguish "skipped duplicate" from "download failed".
_last_download_skipped: bool = False

# Set by _precheck_url when the remote file is the same content but a better candidate
# (smaller size at equal/better quality).  _direct_fetch reads this after a successful
# download and deletes the old file so the new one takes its place.
_precheck_replace_target: str | None = None

# Extensions that mimetypes may not register on all systems (e.g. .mkv on Linux)
# but are unambiguously video containers, including common AV1 delivery formats.
_VIDEO_EXTENSIONS: frozenset[str] = frozenset({
    '.mp4', '.m4v', '.mkv', '.webm', '.avi', '.mov', '.wmv',
    '.flv', '.ts', '.m2ts', '.mts', '.mpg', '.mpeg', '.3gp',
})


def _is_video_filename(filename: str) -> bool:
    """Return True if *filename* appears to be a video file.

    Uses mimetypes first, then falls back to a known-extension set so that
    containers like .mkv (often unregistered on Linux) and AV1-in-WebM are
    not missed.
    """
    mime, _ = mimetypes.guess_type(filename)
    if mime and mime.startswith('video/'):
        return True
    _, ext = os.path.splitext(filename)
    return ext.lower() in _VIDEO_EXTENSIONS


# Add new domains here along with a handler function in DOMAIN_HANDLERS below.
# If a URL's domain is not listed, the script will raise an error and skip it.
KNOWN_DOMAINS = [
    'hanime1.me',
    'hanime.tv',
    'gofile.io',
    'iwara.tv',
    'iwara.ai',
    'pixeldrain.com',
    'rule34video.com',
    'rule34.xxx',
    'rule34.us',
    'fap-nation.org',
    'eporner.com',
    'disk.yandex.com',
    'disk.yandex.ru',
    'mega.nz',
    'mega.co.nz',
    'rule34video.party',
    'spankbang.com',
    'faptap.net',
    'e621.net',
    'the-joi-database.com',
    'joi.moe',
    'discuss.eroscripts.com',
]

# mega.nz link handling (password-protected links, task ordering) needs to
# recognise mega domains outside of the KNOWN_DOMAINS/DOMAIN_HANDLERS lookup.
_MEGA_DOMAINS = ('mega.nz', 'mega.co.nz')

# Domains downloaded first within a task, ahead of every other link (see
# their use in collect_tasks' validated_links.sort()) -- creators most often
# use these for a lower-quality bundle (video+funscript together, sometimes
# as a password-protected archive) alongside a separate higher-quality
# source link in the same post. Downloading them first means any video they
# carry (loose, or extracted from an archive -- see the inline extraction
# step in find_and_download) is already sitting in the folder by the time a
# later link's own video downloads, so the existing AV-similarity check can
# compare the two and keep whichever fits MAX_RESOLUTION better instead of
# ending up with both.
_PRIORITY_DOWNLOAD_DOMAINS = _MEGA_DOMAINS + ('pixeldrain.com', 'disk.yandex.com', 'disk.yandex.ru')


def _is_mega_domain(url: str) -> bool:
    d = get_domain(url)
    return any(d == m or d.endswith('.' + m) for m in _MEGA_DOMAINS)


def _is_priority_download_domain(url: str) -> bool:
    d = get_domain(url)
    return any(d == m or d.endswith('.' + m) for m in _PRIORITY_DOWNLOAD_DOMAINS)


# Links to these domains are creator pages / social profiles — no file to download.
# They are silently skipped without an error.
SKIP_DOMAINS = {
    'patreon.com',
    'subscribestar.adult',
    'fanbox.cc',
    'carrd.co',
    'discord.gg',    # invite/server links — not downloadable (CDN links are fine)
    'discordapp.net',  # not an official Discord domain
    'thehandy.com',  # toy-store affiliate links — SpiritJOI links these in nearly every post
}


class UnknownDomainError(Exception):
    pass


class CloudflareBlockedError(Exception):
    """Raised when a handler detects a Cloudflare challenge page."""
    pass


class MegaRateLimitedError(Exception):
    """Raised by download_mega on exit 6 ("too many requests for this resource"), or when a recent exit 6 has MEGA
    on cooldown and no mega-get was started at all.

    *remaining_delays* has one entry per retry still available; the worker pops from the front on each attempt
    (the actual waiting is the shared cooldown, see mega_cooldown.py).
    """
    def __init__(self, remaining_delays: list[int]):
        self.remaining_delays = remaining_delays


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def read_links_filter(path: str) -> list[str]:
    """Read handler-name patterns from a .links file: one per line, blank lines and # comments ignored."""
    patterns = []
    try:
        with open(path, encoding='utf-8') as f:
            for line in f:
                line = line.strip().lower()
                if line and not line.startswith('#'):
                    patterns.append(line)
    except OSError:
        pass
    return list(dict.fromkeys(patterns))


def _is_supported_domain(url: str) -> bool:
    """True if *url*'s domain is one we can download from (see check_domain)."""
    try:
        check_domain(url)
        return True
    except UnknownDomainError:
        return False


def _walk_description(data) -> tuple[list[dict], str]:
    """Walk a parsed ProseMirror description doc, collecting links and plain text.

    Handles the two node shapes Patreon uses for links:
      - inline text runs carrying a 'link' mark (attrs.href), text in node['text']
      - 'cta' button blocks (attrs.button_link / attrs.button_text)

    Returns (entries, full_text):
      entries   — [{'href': str, 'text': str}, ...] deduplicated by href (first-seen
                  order); 'text' is the link's own visible text (button label or
                  linked run), concatenated across split runs sharing the same href.
      full_text — every visible text run in the whole document, in order, joined
                  with spaces.  Used as a fallback when info (e.g. a password) is
                  written near a link rather than inside its own label — not every
                  creator puts it in the button.
    """
    entries: list[dict] = []
    index_by_href: dict[str, int] = {}
    text_parts: list[str] = []

    def add_link(href, text):
        if not href:
            return
        if href in index_by_href:
            if text:
                entries[index_by_href[href]]['text'] += text
            return
        index_by_href[href] = len(entries)
        entries.append({'href': href, 'text': text or ''})

    def traverse(node):
        if isinstance(node, dict):
            if node.get('type') == 'cta':
                attrs = node.get('attrs', {})
                button_text = attrs.get('button_text')
                add_link(attrs.get('button_link'), button_text)
                if button_text:
                    text_parts.append(button_text)
            for mark in node.get('marks', []):
                if mark.get('type') == 'link':
                    add_link(mark.get('attrs', {}).get('href'), node.get('text'))
            if node.get('type') == 'text' and node.get('text'):
                text_parts.append(node['text'])
            for value in node.values():
                if isinstance(value, (dict, list)):
                    traverse(value)
        elif isinstance(node, list):
            for item in node:
                traverse(item)

    traverse(data)
    full_text = ' '.join(text_parts)
    # Links a creator hid as base64 text (any creator, any post). Only URLs on a supported domain count, so a
    # long word that happens to decode cleanly can never become a bogus "unknown domain" download.
    for hidden in link_decoder.find_encoded_urls(full_text, accept=_is_supported_domain):
        if hidden['href'] not in index_by_href:
            add_link(hidden['href'], '')
            entries[-1]['decoded_from_base64'] = True
    return entries, full_text


def extract_link_entries_from_description(desc_path: str) -> list[dict]:
    """Extract links and their own visible text from a ProseMirror JSON file.

    Returns a list of {'href': str, 'text': str} dicts. See _walk_description
    for the node shapes handled and what 'text' contains.
    """
    with open(desc_path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    entries, _ = _walk_description(data)
    return entries


def extract_description_text(desc_path: str) -> str:
    """Return all visible text from a description.json, in document order.

    Fallback source for info (e.g. a mega.nz password) written near a link
    rather than inside its own button/link text.
    """
    with open(desc_path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    _, full_text = _walk_description(data)
    return full_text


def extract_links_from_description(desc_path: str) -> list:
    """Recursively extract all link hrefs (inline link marks and cta buttons) from a
    ProseMirror JSON file. See extract_link_entries_from_description for the node
    shapes handled."""
    return [entry['href'] for entry in extract_link_entries_from_description(desc_path)]


def _extract_link_paragraph_text(desc_path: str) -> dict[str, str]:
    """Map each link href to the visible text of its containing paragraph/heading.

    Unlike extract_link_entries_from_description (which only captures a link's
    own marked text), this also captures qualifying text that sits next to the
    link as a separate, unmarked node -- e.g. "Funscripts on JOI.moe (With
    handy 2 PRO compatibility.)", where the parenthetical isn't part of the
    link itself. Used to disambiguate multiple funscript links for the same
    video -- see _prefer_marked_funscript_links.
    """
    with open(desc_path, 'r', encoding='utf-8') as f:
        data = json.load(f)

    result: dict[str, str] = {}

    def collect(node, hrefs: list, text_parts: list):
        if isinstance(node, dict):
            if node.get('type') == 'cta':
                attrs = node.get('attrs', {})
                if attrs.get('button_link'):
                    hrefs.append(attrs['button_link'])
                if attrs.get('button_text'):
                    text_parts.append(attrs['button_text'])
            for mark in node.get('marks', []):
                if mark.get('type') == 'link':
                    href = mark.get('attrs', {}).get('href')
                    if href:
                        hrefs.append(href)
            if node.get('type') == 'text' and node.get('text'):
                text_parts.append(node['text'])
            for value in node.values():
                if isinstance(value, (dict, list)):
                    collect(value, hrefs, text_parts)
        elif isinstance(node, list):
            for item in node:
                collect(item, hrefs, text_parts)

    def walk_blocks(node):
        if isinstance(node, dict):
            if node.get('type') in ('paragraph', 'heading'):
                hrefs: list = []
                text_parts: list = []
                collect(node, hrefs, text_parts)
                full_text = ''.join(text_parts)
                for href in hrefs:
                    result[href] = (result.get(href, '') + ' ' + full_text).strip()
                return
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk_blocks(value)
        elif isinstance(node, list):
            for item in node:
                walk_blocks(item)

    walk_blocks(data)
    return result


def _funscript_link_preference_marker() -> str:
    """FUNSCRIPT_LINK_PREFERENCE from the environment: when a post offers more
    than one funscript-producing link, keep only the one(s) whose containing
    paragraph mentions this phrase (case-insensitive) and drop the rest.

    Default targets SpiritJOI's recurring pattern: a plain "Funscripts" link
    alongside a second "Funscripts (... handy 2 PRO compatibility)" link, both
    pointing at the same video -- downloading both leaves two non-identical
    .funscript files for one video instead of one. '' disables this entirely.
    """
    return os.getenv('FUNSCRIPT_LINK_PREFERENCE', 'handy 2 pro').strip().lower()


def _prefer_joimoe_mirror(links: list[str]) -> list[str]:
    """Prefer joi.moe over the-joi-database.com when a post links both.

    joi.moe mirrors the same videos and funscripts as the-joi-database.com
    but downloads faster, so when a post links both, the-joi-database.com
    copies are dropped outright rather than downloading both mirrors of the
    same content. A post that links only the-joi-database.com (no joi.moe
    account, or joi.moe simply isn't offered for it) is untouched -- this
    only ever removes a link when a working joi.moe alternative is right
    there in the same post, never the creator's only copy of anything
    (including bonus/DLC videos, which each get their own joi.moe link when
    joi.moe is offered for the post at all).
    """
    if not any(get_domain(l) == 'joi.moe' for l in links):
        return links
    dropped = [l for l in links if get_domain(l) == 'the-joi-database.com']
    if not dropped:
        return links
    for l in dropped:
        print(f'  [mirror-preference] dropping the-joi-database.com link — joi.moe mirror preferred: {l}')
    return [l for l in links if l not in dropped]


def _prefer_marked_funscript_links(links: list[str], paragraph_text: dict[str, str]) -> list[str]:
    """Drop redundant funscript-link duplicates within the same post.

    A link counts as a "funscript candidate" when its own paragraph's text
    mentions "funscript" -- true for every source seen so far (mega.nz, the
    joi database, joi.moe). If the preference marker matches some candidates
    but not all, keep only the matching ones (e.g. a plain "Funscripts" link
    vs a second "Funscripts (... handy 2 PRO compatibility)" link for the
    same video). A single candidate, or a post where every/no candidate
    matches, is untouched -- this is what keeps genuinely different scripts
    (e.g. "regular" vs "halftime" speed variants, or a main video's script
    vs a separate DLC video's own script) from being collapsed into one.
    """
    candidates = [l for l in links if 'funscript' in paragraph_text.get(l, '').lower()]
    marker = _funscript_link_preference_marker()
    if not marker or len(candidates) <= 1:
        return links
    marked = [l for l in candidates if marker in paragraph_text.get(l, '').lower()]
    if not marked or len(marked) == len(candidates):
        return links
    dropped = [l for l in candidates if l not in marked]
    for l in dropped:
        print(f'  [funscript-preference] dropping duplicate funscript link (another matches "{marker}"): {l}')
    return [l for l in links if l not in dropped]


def get_funscript_basename(folder: str):
    """
    Return the stem (no extension) of the primary .funscript in *folder*.
    Axis-variant scripts (.surge, .pitch, .roll, .twist, .sway) are deprioritised
    so the main script name is used as the download basename.
    Returns None if no .funscript files exist.
    """
    funscripts = glob.glob(os.path.join(glob.escape(folder), '*.funscript'))
    if not funscripts:
        return None

    axis_suffixes = ('.surge', '.pitch', '.roll', '.twist', '.sway')
    main_scripts = [
        fs for fs in funscripts
        if not any(Path(fs).stem.endswith(s) for s in axis_suffixes)
    ]

    chosen = main_scripts[0] if main_scripts else funscripts[0]
    return Path(chosen).stem


def get_domain(url: str) -> str:
    """Extract the registrable domain (strips leading www.)."""
    return urlparse(url).netloc.removeprefix('www.')


def check_domain(url: str) -> str:
    """
    Return the matched KNOWN_DOMAINS entry for *url*, or raise UnknownDomainError.
    Raises UnknownDomainError with an actionable message so the caller knows
    what to add to KNOWN_DOMAINS and DOMAIN_HANDLERS.
    """
    domain = get_domain(url)
    for known in KNOWN_DOMAINS:
        if domain == known or domain.endswith('.' + known):
            return known
    raise UnknownDomainError(
        f"Domain '{domain}' is not supported. "
        f"To add support: (1) append '{domain}' to KNOWN_DOMAINS, "
        f"(2) write a handler function download_{domain.replace('.', '_')}(driver, url), "
        f"(3) add it to DOMAIN_HANDLERS."
    )


# ---------------------------------------------------------------------------
# Selenium / Chrome helpers
# ---------------------------------------------------------------------------

def _find_browser() -> str | None:
    """Return the path to a Brave (preferred) or Chromium-compatible browser."""
    # Check PATH names first (Linux / when Brave is on PATH)
    for name in ('brave', 'brave-browser', 'brave-bin', 'chromium', 'chromium-browser'):
        path = shutil.which(name)
        if path:
            return path
    # Hardcoded install locations for Windows and macOS where Brave isn't on PATH
    candidates = []
    if sys.platform == 'win32':
        for base in (os.environ.get('PROGRAMFILES', r'C:\Program Files'),
                     os.environ.get('LOCALAPPDATA', '')):
            candidates.append(os.path.join(base, r'BraveSoftware\Brave-Browser\Application\brave.exe'))
    elif sys.platform == 'darwin':
        candidates.append('/Applications/Brave Browser.app/Contents/MacOS/Brave Browser')
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def _get_browser_major_version(browser_path: str) -> int | None:
    """Return the major version number of the browser at *browser_path*, or None on failure."""
    try:
        result = subprocess.run(
            [browser_path, '--version'],
            capture_output=True, text=True, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0,
        )
        # Output is typically "Brave Browser 147.0.7727.117" or "Chromium 147.0.7727.117"
        match = re.search(r'(\d+)\.', result.stdout or result.stderr)
        if match:
            return int(match.group(1))
    except Exception:
        pass
    return None


def _cached_chromedriver(version: int) -> str | None:
    """Return the path to an already-patched chromedriver matching *version*, if cached.

    undetected_chromedriver deletes and re-downloads+re-patches its chromedriver
    binary on *every single launch* unless given an explicit driver_executable_path
    — see Patcher.auto() in its source. That unconditional network round-trip
    (and the file being unlinked/rewritten while a just-finished launch's process
    may still reference it) is a real source of intermittent launch failures:
    hangs, "chrome not reachable", dropped connections. If a binary matching the
    browser's version is already cached and patched, reuse it directly instead —
    this makes Patcher.auto() take its fast "already patched, skip" path with no
    network call at all.
    """
    try:
        patcher = uc.Patcher()
    except Exception:
        return None
    path = patcher.executable_path
    if not os.path.isfile(path):
        return None
    try:
        result = subprocess.run(
            [path, '--version'], capture_output=True, text=True, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    match = re.search(r'ChromeDriver (\d+)\.', result.stdout)
    if not match or int(match.group(1)) != version:
        return None
    if not patcher.is_binary_patched(path):
        return None
    return path


def _stripped_test_type_browser(browser: str) -> str:
    """Return a path to launch *browser* through that filters chromedriver's
    hardcoded --test-type=webdriver flag out of the command line.

    chromedriver unconditionally injects --test-type=webdriver into every
    WebDriver session it starts — baked into the binary itself, not something
    selenium/undetected_chromedriver expose a way to suppress. Confirmed by
    isolating flags one at a time: Brave 151.1.93.129 segfaults on
    --test-type=webdriver alone (crashpad's ELF snapshot code faults trying
    to read the crashing process), while --remote-debugging-port and the
    rest of the normal launch flags are fine on their own. This is no longer
    the occasional flake earlier builds had — it's a 100% crash on this
    build, so retries alone (see max_attempts below) can't get past it.

    There's no way to stop chromedriver from passing the flag, so instead we
    hand it a small wrapper script as the "browser" to exec: the wrapper
    drops --test-type from argv and then execs the real browser with
    everything else untouched. Cached on disk and only rewritten if the
    target browser path changes.

    The wrapper also sends the browser's stdout/stderr to /dev/null: uc starts it with pipes nobody reads, and once
    the pipe buffer fills (hours into a run) the browser blocks on a log write and freezes completely — seen live,
    main process stuck in anon_pipe_write.

    Windows isn't covered — the crash is in crashpad's ELF-specific snapshot
    code (Linux/macOS only), so Windows builds aren't expected to hit it.
    """
    if sys.platform == 'win32':
        return browser

    # undetected_chromedriver appends --no-sandbox to every launch whatever we ask, which makes Brave show its
    # "unsupported command-line flag" banner (and runs the renderer unsandboxed). Unprivileged user namespaces are
    # on here, so the sandbox works: strip the flag too, unless BROWSER_NO_SANDBOX=true (root / container).
    no_sandbox = os.getenv('BROWSER_NO_SANDBOX', 'false').strip().lower() == 'true'

    try:
        cache_dir = os.path.dirname(uc.Patcher().executable_path)
    except Exception:
        cache_dir = tempfile.gettempdir()
    wrapper_path = os.path.join(cache_dir, 'brave_test_type_wrapper.sh')

    script = (
        '#!/bin/sh\n'
        '# Auto-generated — strips chromedriver\'s hardcoded --test-type flag\n'
        '# before exec\'ing the real browser. See _stripped_test_type_browser().\n'
        'args=""\n'
        'for a in "$@"; do\n'
        '  case "$a" in\n'
        '    --test-type|--test-type=*) continue ;;\n'
        + ('' if no_sandbox else '    --no-sandbox) continue ;;\n') +
        '  esac\n'
        '  args="$args \\"$a\\""\n'
        'done\n'
        '# undetected_chromedriver gives the browser stdout/stderr pipes it never reads, plus --log-level=0; once the\n'
        '# 64 KB pipe buffer fills the browser blocks on its next log write and the whole UI freezes. Discard it.\n'
        f'eval exec "{browser}" $args >/dev/null 2>&1\n'
    )
    try:
        if not os.path.isfile(wrapper_path) or open(wrapper_path).read() != script:
            with open(wrapper_path, 'w') as f:
                f.write(script)
            os.chmod(wrapper_path, 0o755)
        return wrapper_path
    except OSError:
        return browser


def setup_driver(initial_download_dir: str):
    """Create an undetected Chrome WebDriver that saves files to *initial_download_dir*.

    The first launch occasionally fails with a transient crash — chromedriver's
    local HTTP server dropping the connection mid-handshake, or the browser not
    answering the debug port in time — even when the browser and chromedriver
    versions match. A plain relaunch usually succeeds, so this retries a few
    times before giving up.
    """
    # One browser per process (see browser_session.py): if something already started it -- the Discord reader,
    # a plugin -- use it instead of launching a second one on the same profile.
    existing = browser_session.current()
    if existing is not None:
        return existing

    headless = os.getenv('BROWSER_HEADLESS', 'false').strip().lower() == 'true'

    def _build_options() -> uc.ChromeOptions:
        # ChromeOptions can't be reused across uc.Chrome() calls (it raises if
        # you try), so each retry attempt needs a fresh instance.
        options = uc.ChromeOptions()
        prefs = {
            'download.default_directory': os.path.abspath(initial_download_dir),
            'download.prompt_for_download': False,
            'download.directory_upgrade': True,
            'safebrowsing.enabled': True,
            'credentials_enable_service': False,
            'profile.password_manager_enabled': False,
        }
        options.add_experimental_option('prefs', prefs)
        browser_defaults.apply(options)      # software rendering by default (see browser_defaults.py)

        if headless:
            options.add_argument('--headless=new')
            # Make headless Chrome look as close to a real browser as possible.
            # Cloudflare and similar bot-detection systems fingerprint window size,
            # the automation flag, and WebGL renderer strings.
            options.add_argument('--window-size=1920,1080')
            options.add_argument('--disable-blink-features=AutomationControlled')
            options.add_argument('--disable-dev-shm-usage')
            options.add_argument('--no-sandbox')
        return options

    browser = _find_browser()
    if browser is None:
        raise RuntimeError('Brave Browser not found. Install it from https://brave.com — or install Chromium as a fallback.')

    version = _get_browser_major_version(browser)
    print(f'Using browser: {browser} v{version} ({"headless" if headless else "windowed"})')

    # Launch through a wrapper that strips chromedriver's hardcoded --test-type
    # flag — see _stripped_test_type_browser() for why. Falls back to the real
    # browser path unchanged on Windows or if the wrapper can't be written.
    launch_browser = _stripped_test_type_browser(browser)

    # Kept as a safety net for other transient launch failures (a stuck debug
    # port, a dropped connection mid-handshake) — no longer load-bearing for
    # the --test-type crash now that the wrapper above avoids it outright.
    max_attempts = 5
    for attempt in range(1, max_attempts + 1):
        # Recomputed each attempt: a prior failed attempt may have still
        # downloaded and patched the binary before the launch itself failed,
        # so a retry can skip the network fetch too.
        cached_driver = _cached_chromedriver(version) if version else None

        # A stuck launch (browser never answers the debug port) can otherwise
        # hang forever — the handshake has no timeout of its own — so bound it
        # with the socket default timeout, which turns a hang into a retryable
        # TimeoutError instead.
        prev_socket_timeout = socket.getdefaulttimeout()
        socket.setdefaulttimeout(60)
        try:
            kwargs = dict(options=_build_options(), browser_executable_path=launch_browser, version_main=version)
            # The last attempt goes without the saved profile: a profile another browser process still holds
            # (or a corrupted one) must not stop the run, it only costs the saved logins for this launch.
            if attempt < max_attempts:
                kwargs['user_data_dir'] = browser_session.profile_dir()
                if browser_session.fresh_start(kwargs['user_data_dir']):     # no tabs left over from a crash / sudden close
                    print('  [browser] cleared the previous session (old tabs) -- starting with a single window')
            else:
                print('  [browser] last attempt: starting with a temporary profile (saved logins unavailable)')
            if cached_driver:
                kwargs['driver_executable_path'] = cached_driver
            driver = uc.Chrome(**kwargs)
            browser_session.register(driver)
            if browser_session.close_extra_tabs(driver):                      # restored anyway: keep one page
                print('  [browser] closed tabs left over from the last run')
            return driver
        except (WebDriverException, urllib3.exceptions.ProtocolError,
                urllib3.exceptions.MaxRetryError, TimeoutError, urllib.error.URLError) as e:
            # URLError: undetected_chromedriver's driver-version lookup timed out / failed (no cached driver)
            if attempt == max_attempts:
                raise
            print(f'  [browser] launch attempt {attempt}/{max_attempts} failed '
                  f'({e.__class__.__name__}) — retrying...')
            time.sleep(3)
        finally:
            socket.setdefaulttimeout(prev_socket_timeout)


def _ensure_driver_alive(driver, folder: str):
    """Probe the driver; if it is not responding, quit and return a fresh instance.

    Uses driver.current_url as a lightweight liveness check — it exercises the
    WebDriver wire protocol without causing any navigation.  Any exception
    (WebDriverException, connection refused, process dead, etc.) triggers a
    restart.

    The new driver has its download directory set to *folder* via CDP so the
    caller does not need to call set_download_dir() again for that task.
    """
    try:
        _ = driver.current_url   # lightweight probe — no navigation
        return driver
    except (WebDriverException, urllib3.exceptions.MaxRetryError, urllib3.exceptions.ReadTimeoutError,
            urllib3.exceptions.ProtocolError):
        print('  [browser] driver not responding — restarting...')
        try:
            driver.quit()
        except (WebDriverException, urllib3.exceptions.MaxRetryError, urllib3.exceptions.ReadTimeoutError):
            pass
        new_driver = setup_driver(folder)
        set_download_dir(new_driver, folder)
        return new_driver


def _is_cloudflare_blocked(driver) -> bool:
    """Return True if the current page is a Cloudflare challenge/block page."""
    title = driver.title or ''
    return any(phrase in title for phrase in (
        'Attention Required! | Cloudflare',
        'Just a moment',
        'Access denied',
        'Checking your browser',
    ))


def set_download_dir(driver, download_dir: str):
    """Change the Chrome download directory on-the-fly via CDP (no restart needed)."""
    driver.execute_cdp_cmd('Browser.setDownloadBehavior', {
        'behavior': 'allow',
        'downloadPath': os.path.abspath(download_dir),
    })


def _switch_to_new_tab(driver, original_handles: set, timeout: int = 8) -> bool:
    """
    Poll until a new tab appears, then switch to it. Returns True if switched.
    A single snapshot check misses tabs that open slightly after the click;
    polling up to *timeout* seconds handles slow servers reliably.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        new_handles = set(driver.window_handles) - original_handles
        if new_handles:
            driver.switch_to.window(next(iter(new_handles)))
            time.sleep(1)
            return True
        time.sleep(0.5)
    return False


def wait_for_download(download_dir: str, before_files: set[str],
                      timeout: int | None = None, label: str = ''):
    """
    Poll *download_dir* until a new fully written file appears.
    Temporary browser download files (.part, .crdownload, .tmp) are ignored.

    timeout controls the idle deadline — how long to wait with NO sign of
    progress (no partial file growing).  Whenever a partial file is detected
    and is larger than on the previous check, the idle deadline resets, so a
    genuinely active download is never cancelled no matter how large the file.
    Pass timeout=None to wait indefinitely even when idle.

    Returns the full path of the downloaded file, or None if timed out.
    """
    idle_deadline = time.time() + timeout if timeout is not None else None
    t0 = time.time()
    prefix = f'  [{label}] ' if label else '  '
    last_partial_size: int = 0
    while True:
        current: set[str] = set(os.listdir(download_dir))
        new_files = current - before_files
        # Show size of the largest in-progress partial file so we know it's moving.
        partials = [f for f in new_files if f.endswith(('.part', '.crdownload', '.tmp'))]
        if partials:
            try:
                current_size = max(
                    os.path.getsize(os.path.join(download_dir, p)) for p in partials
                )
                partial_mb = current_size / (1 << 20)
                _set_status(f'{prefix}downloading... {partial_mb:.1f} MB'
                            f' ({int(time.time() - t0)}s)')
                # Reset the idle deadline whenever the partial file is growing
                if timeout is not None and current_size > last_partial_size:
                    idle_deadline = time.time() + timeout
                last_partial_size = current_size
            except OSError:
                _set_status(f'{prefix}waiting for download... ({int(time.time() - t0)}s)')
        else:
            _set_status(f'{prefix}waiting for download... ({int(time.time() - t0)}s)')
        complete = [
            f for f in new_files
            if not f.endswith(('.part', '.crdownload', '.tmp'))
            and os.path.isfile(os.path.join(download_dir, f))
        ]
        if complete:
            return os.path.join(download_dir, complete[0])
        if idle_deadline is not None and time.time() >= idle_deadline:
            return None
        time.sleep(1)


def _wait_for_download_to_start(download_dir: str, before_files: set[str], timeout: int = 60) -> bool:
    """Poll *download_dir* until any new file (even a .part/.crdownload) appears.

    Some sites process a download request server-side (e.g. building a zip)
    before the browser's actual file transfer begins, so a fixed sleep after
    clicking isn't reliable -- the handler would report success before the
    browser has done anything, and the caller's own wait_for_download() (built
    to wait out an already-started transfer, not this pre-download delay)
    could then time out for nothing. Returns False if nothing ever appears.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if set(os.listdir(download_dir)) - before_files:
            return True
        time.sleep(1)
    return False


# Once joi.moe's in-button progress reaches this percentage, start checking
# download_dir for the actual file on every poll (see _wait_for_joimoe_download)
# -- no point looking any earlier, since it can't have landed yet. 98, not
# 100: some UIs never actually render the last couple of %.
_JOIMOE_PROGRESS_NEAR_DONE = 98

# Seconds of no change in the observed percentage (a genuinely new value, or
# the indicator disappearing after being seen) before giving up. This check
# runs constantly for the whole wait, not just past _JOIMOE_PROGRESS_NEAR_DONE
# -- a stall at 45% for 90s is just as much a failure as one at 99%.
_JOIMOE_STALL_TIMEOUT = 90


def _wait_for_joimoe_download(driver, download_dir: str, before_files: set[str]) -> bool:
    """Track joi.moe's in-button download percentage until the file lands.

    joi.moe processes large video downloads server-side and shows a
    percentage inside the button itself while it works (e.g. a <span>13%
    </span>), only handing the finished file to the browser once that's
    done -- the-joi-database.com has no such indicator, and neither does
    joi.moe itself for a small funscript zip (confirmed live: no percentage
    ever appears on those pages, presumably because there's no server-side
    work to show progress on). This deliberately has no raw wall-clock
    timeout: a large file can take a long time to climb from 0-98%, and
    that's fine as long as the percentage keeps changing -- the
    _JOIMOE_STALL_TIMEOUT check (see its own docstring) is what catches a
    genuine hang, at any point, not a fixed overall duration. Once the
    percentage crosses _JOIMOE_PROGRESS_NEAR_DONE (or the indicator
    disappears after being seen at all, which usually means the same thing
    -- handoff to the browser), this also starts checking download_dir for
    the actual file on every poll -- and if no percentage shows up at all
    within a short grace window, download_dir gets checked from then on
    regardless, since a page with no progress indicator at all still needs
    *something* watching for the file to land.
    """
    prev_state: int | str | None = None  # a percentage, 'gone', or None (never seen yet)
    last_change = time.time()
    ever_seen_pct = False
    near_done = False
    no_indicator_grace_deadline = time.time() + 5

    while True:
        if near_done and (set(os.listdir(download_dir)) - before_files):
            return True

        spans = driver.find_elements(By.XPATH, '//span[contains(text(),"%")]')
        pct_values = []
        for s in spans:
            m = re.fullmatch(r'(\d{1,3})%', (s.get_attribute('textContent') or '').strip())
            if m:
                pct_values.append(int(m.group(1)))
        current_pct = max(pct_values) if pct_values else None

        if current_pct is not None:
            ever_seen_pct = True
            if current_pct >= _JOIMOE_PROGRESS_NEAR_DONE:
                near_done = True
        elif ever_seen_pct:
            near_done = True  # indicator was there and is now gone -- likely mid-handoff
        elif time.time() >= no_indicator_grace_deadline:
            near_done = True  # no progress indicator on this page at all -- watch the filesystem instead

        state = current_pct if current_pct is not None else ('gone' if ever_seen_pct else None)
        if state != prev_state:
            prev_state = state
            last_change = time.time()

        if (time.time() - last_change) >= _JOIMOE_STALL_TIMEOUT:
            return False

        time.sleep(1)


# ---------------------------------------------------------------------------
# Shared download utilities
# ---------------------------------------------------------------------------

def _ext_from_response(response, url: str) -> str:
    """Determine the file extension from response headers or URL, defaulting to .mp4.

    Priority:
    1. Content-Disposition filename (has the original name the server chose)
    2. Extension present in the URL path
    3. mimetypes guess from Content-Type
    4. Fall back to .mp4
    """
    cd = response.headers.get('Content-Disposition', '')
    if cd:
        # RFC 5987 encoded form: filename*=UTF-8''name.ext
        m = re.search(r"filename\*=[^']*''([^\s;]+)", cd, re.IGNORECASE)
        if not m:
            m = re.search(r'filename=["\']?([^"\';\r\n]+)["\']?', cd, re.IGNORECASE)
        if m:
            ext = os.path.splitext(m.group(1).strip())[1]
            if ext:
                return ext

    ext = os.path.splitext(urlparse(url).path)[1]
    if ext:
        return ext

    ct = response.headers.get('Content-Type', '').split(';')[0].strip()
    if ct:
        guessed = mimetypes.guess_extension(ct)
        if guessed:
            return guessed

    return '.mp4'


def _decode_filename(name: str) -> str:
    """Decode all known encoding layers a filename might have picked up.

    Applies in order:
      1. Percent-decoding  (%E3%80%8C → 「)
      2. Mojibake reversal — if the string looks like UTF-8 bytes that were
         misread as cp1252/Latin-1 (e.g. ãé¸£æ½® → 「鸣潮), re-encode as
         cp1252 and decode as UTF-8.  Accepted only when the result is shorter
         (multi-byte sequences collapsed into single codepoints) so plain ASCII
         or already-correct Unicode passes through unchanged.
    """
    # Step 1: percent-decode (idempotent for strings without %)
    decoded = unquote(name)
    # Step 2: mojibake reversal
    for encoding in ('cp1252', 'latin-1'):
        try:
            fixed = decoded.encode(encoding).decode('utf-8')
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        if fixed != decoded and len(fixed) < len(decoded):
            decoded = fixed
            break
    return decoded


def _name_from_response(response, url: str) -> str | None:
    """Extract the original filename from Content-Disposition, falling back to the URL path.

    Returns None if no meaningful name can be found.
    Both percent-encoding and cp1252/Latin-1 mojibake are corrected.
    """
    cd = response.headers.get('Content-Disposition', '')
    if cd:
        m = re.search(r"filename\*=[^']*''([^\s;]+)", cd, re.IGNORECASE)
        if not m:
            m = re.search(r'filename=["\']?([^"\';\r\n]+)["\']?', cd, re.IGNORECASE)
        if m:
            return _decode_filename(m.group(1).strip())
    # Fall back to the last path component of the URL when it has an extension.
    url_basename = urlparse(url).path.rstrip('/').split('/')[-1]
    if url_basename and '.' in url_basename:
        return _decode_filename(url_basename)
    return None


_ILLEGAL_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _sanitize_filename_stem(name: str) -> str:
    """Strip characters illegal in Windows/Linux filenames and collapse whitespace."""
    cleaned = _ILLEGAL_FILENAME_CHARS.sub('', name)
    return re.sub(r'\s+', ' ', cleaned).strip()


def _page_title_override(title: str, site_suffix_re: re.Pattern | None = None) -> str | None:
    """Turn a page/video title into an override_name for _direct_fetch (or, for a
    non-_direct_fetch handler like iwara's yt-dlp path, straight into
    _last_fetch_original_name).

    Strips a trailing site-name suffix (e.g. ' - Hanime1.me') when
    *site_suffix_re* is given -- a browser <title> tag carries one, a yt-dlp
    metadata title doesn't -- sanitizes the result for filesystem use, and
    appends a harmless placeholder extension so downstream Path(...).stem
    calls don't truncate at an internal dot in the real title (e.g. 'Vol. 2').
    Returns None if nothing usable is left.
    """
    text = site_suffix_re.sub('', title or '') if site_suffix_re else (title or '')
    cleaned = _sanitize_filename_stem(text)
    return f'{cleaned}.title' if cleaned else None


def _truncate_filename(name: str, max_bytes: int = 255) -> str:
    """Shorten *name* so the UTF-8-encoded form fits within *max_bytes*.

    The file extension is preserved; only the stem is cut.
    Avoids splitting mid-codepoint by decoding with errors='ignore'.
    """
    if len(name.encode('utf-8')) <= max_bytes:
        return name
    stem, ext = os.path.splitext(name)
    ext_bytes = ext.encode('utf-8')
    allowed = max_bytes - len(ext_bytes)
    truncated_stem = stem.encode('utf-8')[:allowed].decode('utf-8', errors='ignore')
    return truncated_stem + ext


_AUDIO_ONLY_EXTENSIONS: frozenset[str] = frozenset({'.m4a', '.aac', '.mp3', '.ogg', '.opus', '.flac', '.wav'})


def _fix_av_extension(path: str) -> str:
    """If *path* has an audio-only extension but actually contains a video stream, rename to .mp4.

    Returns the (possibly new) path.  No-ops when ffprobe is unavailable or the extension is fine.
    """
    ext = os.path.splitext(path)[1].lower()
    if ext not in _AUDIO_ONLY_EXTENSIONS:
        return path
    ffprobe = shutil.which('ffprobe')
    if ffprobe is None:
        return path
    cmd = [ffprobe, '-v', 'error', '-select_streams', 'v:0',
           '-show_entries', 'stream=codec_type', '-of', 'json', path]
    try:
        result = external_log.run(cmd, capture_output=True, text=True, timeout=30)
        data = json.loads(result.stdout)
        if data.get('streams'):
            new_path = path[:-len(ext)] + '.mp4'
            os.rename(path, new_path)
            print(f'  [ext-fix] renamed {os.path.basename(path)} → {os.path.basename(new_path)} (has video stream)')
            return new_path
    except (subprocess.SubprocessError, OSError, ValueError):
        pass
    return path


def _video_quality(path_or_url: str, headers: dict[str, str] | None = None) -> dict | None:
    """Return video quality info for a local file or remote URL via ffprobe.

    Returns a dict with keys: width, height, bitrate (bps), codec.
    Any unavailable field is absent from the dict.  Returns None if ffprobe
    is missing or the probe completely fails.
    """
    ffprobe = shutil.which('ffprobe')
    if ffprobe is None:
        return None
    cmd = [ffprobe, '-v', 'error']
    if headers:
        cmd += ['-headers', ''.join(f'{k}: {v}\r\n' for k, v in headers.items())]
    cmd += ['-select_streams', 'v:0',
            '-show_entries', 'stream=width,height,bit_rate,codec_name:format=bit_rate',
            '-of', 'json', path_or_url]
    remote = path_or_url.startswith(('http://', 'https://'))
    try:
        with net_stats.timed_process(path_or_url if remote else 'local', 'ffprobe') as _run:
            result = external_log.run(cmd, capture_output=True, text=True, timeout=_scaled_timeout(30) if remote else 30)
            _run.exit_code = result.returncode
        data = json.loads(result.stdout)
        out: dict = {}
        streams = data.get('streams', [])
        if streams:
            s = streams[0]
            if s.get('width'):
                out['width'] = int(s['width'])
            if s.get('height'):
                out['height'] = int(s['height'])
            if s.get('codec_name'):
                out['codec'] = s['codec_name']
            br = s.get('bit_rate') or data.get('format', {}).get('bit_rate')
            if br and str(br).isdigit():
                out['bitrate'] = int(br)
        elif data.get('format', {}).get('bit_rate'):
            br = data['format']['bit_rate']
            if str(br).isdigit():
                out['bitrate'] = int(br)
        return out if out else None
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def _protect_av1_enabled() -> bool:
    """PROTECT_AV1_FROM_REPLACE from the environment (default off)."""
    return os.getenv('PROTECT_AV1_FROM_REPLACE', 'false').strip().lower() in ('true', '1', 'yes')


def _overwrite_compressed_enabled() -> bool:
    """OVERWRITE_COMPRESSED from the environment (default off): lets a download replace a compressed video."""
    return os.getenv('OVERWRITE_COMPRESSED', 'false').strip().lower() in ('true', '1', 'yes')


def _is_marked_compressed(path: str) -> bool:
    """True if the library database says the AV1 compressor produced *path* (files.state = 'compressed').

    Replacement rules compare size/resolution and are codec-blind, so they would happily swap a compressed
    video back for the bigger original. Outside a library database nothing is marked, so this is False."""
    folder = os.path.dirname(os.path.abspath(path))
    root = library_db.find_root(folder)
    if not os.path.isdir(os.path.join(root, library_db.DATA_DIRNAME)):
        return False
    rows = library_db.find_files(root, folder=library_db.rel_folder(root, folder), cur_name=os.path.basename(path))
    return any(r.get('state') == 'compressed' for r in rows)


def _protected_from_replace(path: str) -> bool:
    """A compressed video is left alone by every replace rule unless OVERWRITE_COMPRESSED is on."""
    if _overwrite_compressed_enabled() or not _is_marked_compressed(path):
        return False
    print(f'  [protect] {_safe(os.path.basename(path))} was compressed — not replacing '
          '(set OVERWRITE_COMPRESSED=true to allow)')
    return True


def _quality_is_replacement_candidate(remote_q: dict, local_q: dict,
                                       remote_size: int, local_size: int) -> bool:
    """Return True if the remote file is worth downloading to replace the local one.

    Replacement is warranted in two cases, both bounded by MAX_RESOLUTION:
      * the remote is a higher resolution than the local file AND fits within
        MAX_RESOLUTION (an upgrade towards the requested resolution);
      * the remote is the same resolution (within 2 %) and strictly smaller in
        file size, i.e. better-compressed same content.
    A local file already above MAX_RESOLUTION is never replaced, and a remote
    above MAX_RESOLUTION is never an upgrade.  Resolution is the short side
    (1080 for 1920x1080 and for 1080x1920).

    remote_size / local_size of 0 means unknown — treated conservatively.

    Opt-in guard (PROTECT_AV1_FROM_REPLACE=true): never replace a local AV1
    file with a non-AV1 remote, whatever the sizes. Why it exists: this
    rule is codec-blind and assumes "smaller = better-compressed". After a
    library-wide AV1 transcode that assumption breaks -- a source that was
    already heavily compressed can be *smaller* than its own transparent
    AV1 re-encode, so a re-download would trash the AV1 and put the
    original back. Off by default because it only matters for libraries
    that have been transcoded to AV1.
    """
    if (_protect_av1_enabled() and local_q.get('codec') == 'av1'
            and remote_q.get('codec') != 'av1'):
        return False
    r_w, r_h = remote_q.get('width', 0), remote_q.get('height', 0)
    l_w, l_h = local_q.get('width', 0), local_q.get('height', 0)

    # Both resolutions known: upgrade towards MAX_RESOLUTION, otherwise require a match within 2 %
    if r_w and r_h and l_w and l_h:
        max_res = _get_max_resolution()
        r_res, l_res = min(r_w, r_h), min(l_w, l_h)
        if l_res > max_res:
            return False  # already above what was asked for — never re-download
        if abs(r_w * r_h - l_w * l_h) > l_w * l_h * 0.02:
            return l_res < r_res <= max_res  # different resolution: only a real upgrade within the cap

    # Same (or unknown) resolution: replace only if remote is smaller
    if 0 < remote_size < local_size:
        return True

    return False


# Why the last _remote_range_bytes() returned nothing, for the pre-check's explanation.
_range_note: str = ''


def _remote_range_bytes(url: str, headers: dict[str, str], start: int, length: int,
                        timeout: float = 30) -> bytes | None:
    """Fetch a byte range from *url* using an HTTP Range request.

    Returns the raw bytes on success, or None if Range requests are not
    supported or the request fails; _range_note then says why.
    """
    global _range_note
    _range_note = ''
    try:
        req_headers = dict(headers)
        req_headers['Range'] = f'bytes={start}-{start + length - 1}'
        req = urllib.request.Request(url, headers=req_headers)
        with net_stats.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200 and start > 0:
                _range_note = 'the server ignored the Range header (answered 200 with the start of the file)'
                return None
            if resp.status not in (206, 200):
                _range_note = f'unexpected HTTP status {resp.status}'
                return None
            return resp.read(length)
    except urllib.error.HTTPError as e:
        _range_note = f'HTTP {e.code}'
    except (urllib.error.URLError, OSError) as e:
        _range_note = f'{type(e).__name__}: {e}'
    return None


def _remote_partial_match(url: str, headers: dict[str, str], content_length: int,
                           download_dir: str, ext: str) -> str | None:
    """Return an existing filename whose content matches the remote file via Range probing.

    Fetches the first 64 KB of the remote file and compares it against all
    non-temp files with the same extension in *download_dir*.  For candidates
    that pass the first-chunk check, also verifies the last 64 KB.  Returns
    the matching filename, or None if no match is found.

    Only meaningful when *content_length* > 0 so that we can check the tail.
    """
    chunk = 64 * 1024  # 64 KB
    print('  [pre-check] fetching remote start chunk...', end='\r', flush=True)
    remote_start = _remote_range_bytes(url, headers, 0, chunk)
    if not remote_start:
        return None

    for entry in os.listdir(download_dir):
        if _is_temp_file(entry):
            continue
        _, entry_ext = os.path.splitext(entry)
        if entry_ext.lower() != ext.lower():
            continue
        full = os.path.join(download_dir, entry)
        if not os.path.isfile(full):
            continue
        local_size = os.path.getsize(full)
        if local_size < len(remote_start):
            continue  # local file is smaller than the probe chunk — can't be the same

        with open(full, 'rb') as f:
            local_start = f.read(chunk)
        if local_start != remote_start[:len(local_start)]:
            continue

        # First chunk matches — verify the tail to reduce false positives
        if content_length > chunk:
            tail_offset = content_length - chunk
            print('  [pre-check] fetching remote end chunk...', end='\r', flush=True)
            remote_end = _remote_range_bytes(url, headers, tail_offset, chunk)
            if remote_end:
                with open(full, 'rb') as f:
                    f.seek(max(0, local_size - chunk))
                    local_end = f.read(chunk)
                if remote_end != local_end:
                    continue

        return entry
    return None


def _remote_full_hash(url: str, headers: dict[str, str]) -> str | None:
    """Download the full content of *url* and return its SHA-256 hex digest.

    Only intended for small files (≤ 50 MB).  Returns None on any error.
    """
    try:
        req = urllib.request.Request(url, headers=headers)
        with net_stats.urlopen(req, timeout=60) as resp:
            h = hashlib.sha256()
            while True:
                block = resp.read(1 << 20)  # 1 MB
                if not block:
                    break
                h.update(block)
            return h.hexdigest()
    except (urllib.error.URLError, OSError):
        return None


def _remote_audio_fingerprint(url: str, headers: dict[str, str], start: float = 0.0,
                              length: int = 120) -> list[int] | None:
    """Return a chromaprint fingerprint for *length* seconds of audio from *start* in a remote URL (or local path).

    Pipes audio from ffmpeg (with optional auth headers) into fpcalc reading
    raw PCM via stdin — avoids saving a temp file.  Returns None if either tool is
    unavailable or the probe fails.
    """
    ffmpeg = shutil.which('ffmpeg')
    fpcalc = shutil.which('fpcalc')
    if ffmpeg is None or fpcalc is None:
        return None
    try:
        ffmpeg_cmd = [ffmpeg, '-v', 'error']
        if headers:
            ffmpeg_cmd += ['-headers', ''.join(f'{k}: {v}\r\n' for k, v in headers.items())]
        if start > 0:
            ffmpeg_cmd += ['-ss', _format_ts(start)]
        ffmpeg_cmd += ['-i', url, '-t', str(length), '-vn', '-ac', '1', '-ar', '11025',
                       '-f', 's16le', 'pipe:1']
        fpcalc_cmd = [fpcalc, '-raw', '-json', '-rate', '11025', '-channels', '1',
                      '-length', str(length), '-']
        ffmpeg_proc = subprocess.Popen(ffmpeg_cmd, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL)
        fpcalc_proc = subprocess.Popen(fpcalc_cmd, stdin=ffmpeg_proc.stdout,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if ffmpeg_proc.stdout:
            ffmpeg_proc.stdout.close()
        fpcalc_out, _ = fpcalc_proc.communicate(timeout=_scaled_timeout(180))
        ffmpeg_proc.wait(timeout=30)
        data = json.loads(fpcalc_out.decode())
        fp = data.get('fingerprint')
        return fp if isinstance(fp, list) else None
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError):
        return None


# Size in bytes of the last remote MP4's index (moov box), 0 when unknown. Every ffmpeg/ffprobe run on a remote MP4 has to
# read the whole index before it can seek or probe, and the index grows with the video's length (~86 KB per minute in this
# library: about 5 MB for an hour, 15 MB for three hours), so the time those runs need grows with it too.
_remote_index_bytes: int = 0
_remote_index_span: tuple[int, int] | None = None   # (offset, size) of that index in the remote file
_SLOWEST_SEEN_BYTES_PER_SEC = 85 * 1024    # slowest throughput measured from the rule34video CDN (it rate limits)
_MAX_SCALED_TIMEOUT = 600


def _scaled_timeout(base_seconds: int) -> int:
    """*base_seconds*, extended to cover reading the remote index at the slowest speed seen, plus half the base again."""
    needed = int(_remote_index_bytes / _SLOWEST_SEEN_BYTES_PER_SEC) + base_seconds // 2
    return min(_MAX_SCALED_TIMEOUT, max(base_seconds, needed))


def _frame_samples_for_index() -> int:
    """How many frames the visual check takes. Each one re-reads the whole index, so a big index gets fewer."""
    if _remote_index_bytes > 10 * 1024 * 1024:
        return 5
    if _remote_index_bytes > 3 * 1024 * 1024:
        return 6
    return 12


# Why the last _remote_video_duration() came back empty, for the pre-check's "duration unavailable" line.
_duration_probe_note: str = ''
_DURATION_PROBE_TIMEOUT = 90   # a 1.9 GB file on a busy CDN took 35 s; the old 30 s gave up on it


def _mvhd_duration(body: bytes | None) -> float | None:
    """Duration in seconds from the start of a moov box's contents, whose first child is normally the mvhd header."""
    if not body or len(body) < 40 or body[4:8] != b'mvhd':
        return None
    if body[8] == 0:       # version 0: 32-bit creation/modification times, timescale, duration
        timescale = int.from_bytes(body[20:24], 'big')
        duration = int.from_bytes(body[24:28], 'big')
    elif body[8] == 1:     # version 1: 64-bit times and duration
        timescale = int.from_bytes(body[28:32], 'big')
        duration = int.from_bytes(body[32:40], 'big')
    else:
        return None
    # A fragmented MP4 (streaming style) records 0 here and keeps its real length in the fragments: not an answer.
    return duration / timescale if timescale and duration > 0 else None


def _remote_mp4_duration(url: str, headers: dict[str, str]) -> float | None:
    """Duration of a remote MP4/MOV read straight from its movie header, with a handful of tiny ranged reads.

    The file is a list of boxes, each starting with its size and type. Walk them from the start (ftyp, then possibly
    free/wide, mdat or moov) with 16-byte reads, jump over the big ones by their declared size, and read the first
    160 bytes inside moov, where the mvhd header holds the timescale and duration. A few hundred bytes in total,
    however large the file; ffprobe needed the whole 5 MB index of a 1 hour video and 30+ seconds. None when it is
    not an MP4 or the server cannot do ranged reads.
    """
    pos = 0
    for hop in range(12):
        head = _remote_range_bytes(url, headers, pos, 16, timeout=15)
        if not head or len(head) < 8:
            return None
        size, kind = int.from_bytes(head[:4], 'big'), head[4:8]
        header_len = 8
        if size == 1:
            if len(head) < 16:
                return None
            size, header_len = int.from_bytes(head[8:16], 'big'), 16
        if hop == 0 and kind != b'ftyp':
            return None                      # not an MP4/MOV container
        if kind == b'moov':
            global _remote_index_bytes, _remote_index_span
            _remote_index_bytes = size
            _remote_index_span = (pos, size)
            return _mvhd_duration(_remote_range_bytes(url, headers, pos + header_len, 160, timeout=15))
        if size < 8:                         # 0 = "to the end of the file", anything else is damage
            return None
        pos += size
    return None


def _remote_video_duration(url: str, headers: dict[str, str]) -> float | None:
    """Duration of a remote video without downloading it.

    MP4/MOV files (nearly everything here) are read directly from their movie header with a few tiny ranged reads,
    independent of file size. Anything else falls back to ffprobe, which reads only the first few MB it needs to
    identify the container (its default probe size). Returns None if neither works; _duration_probe_note then says why.
    """
    global _duration_probe_note, _remote_index_bytes, _remote_index_span
    _duration_probe_note = ''
    _remote_index_bytes = 0
    _remote_index_span = None
    seconds = _remote_mp4_duration(url, headers)
    if seconds is not None:
        return seconds
    ffprobe = shutil.which('ffprobe')
    if ffprobe is None:
        _duration_probe_note = 'ffprobe not installed'
        return None
    cmd = [ffprobe, '-v', 'error']
    if headers:
        # ffprobe -headers expects "Key: Value\r\n" pairs in one string.
        cmd += ['-headers', ''.join(f'{k}: {v}\r\n' for k, v in headers.items())]
    cmd += ['-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1', url]
    try:
        with net_stats.timed_process(url, 'ffprobe') as _run:
            result = external_log.run(cmd, capture_output=True, text=True, timeout=_DURATION_PROBE_TIMEOUT)
            _run.exit_code = result.returncode
    except subprocess.TimeoutExpired:
        _duration_probe_note = f'ffprobe timed out after {_DURATION_PROBE_TIMEOUT}s'
        return None
    except (subprocess.SubprocessError, OSError) as e:
        _duration_probe_note = f'ffprobe could not run: {e}'
        return None
    text = result.stdout.strip()
    try:
        return float(text)
    except ValueError:
        err = (result.stderr or '').strip().splitlines()
        _duration_probe_note = (f'ffprobe error: {err[-1][:120]}' if err else 'ffprobe returned no duration')
        return None


def _stream_frame(url: str, headers: dict[str, str], timestamp: str) -> bytes | None:
    """Seek to *timestamp* in a remote URL and extract one 32×32 grayscale frame.

    ffmpeg uses HTTP Range requests internally to seek efficiently — only the
    data around the requested keyframe is actually downloaded.
    Returns None if ffmpeg is unavailable or the seek fails.
    """
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg is None:
        return None
    cmd = [ffmpeg, '-v', 'error']
    if headers:
        cmd += ['-headers', ''.join(f'{k}: {v}\r\n' for k, v in headers.items())]
    # Input-side seek (-ss before -i) lets ffmpeg use Range requests rather
    # than reading from the start of the stream.
    cmd += ['-ss', timestamp, '-i', url,
            '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'gray',
            '-vf', 'scale=32:32', 'pipe:1']
    try:
        with net_stats.timed_process(url, 'ffmpeg') as _run:
            result = external_log.run(cmd, capture_output=True, timeout=_scaled_timeout(60))
            _run.exit_code = result.returncode
        if result.returncode == 0 and len(result.stdout) == 32 * 32:
            return result.stdout
    except (subprocess.SubprocessError, OSError):
        pass
    return None


_FRAME_EXTRACT_RETRIES = 3        # extra attempts per frame before it counts as a failed extraction
_FRAME_RETRY_PAUSE = 1.0          # seconds between attempts


def _extract_with_retries(extract, *args) -> bytes | None:
    """Call *extract* (a frame extractor returning bytes or None), retrying up to
    _FRAME_EXTRACT_RETRIES more times, with a short pause, while it returns None."""
    for attempt in range(_FRAME_EXTRACT_RETRIES + 1):
        frame = extract(*args)
        if frame:
            return frame
        if attempt < _FRAME_EXTRACT_RETRIES:
            time.sleep(_FRAME_RETRY_PAUSE)
    return None


def _visual_sample_positions(url_dur: float) -> list[float]:
    """Seconds into the video at which the visual check samples frames; [] when the video is too short to sample."""
    # Longer videos get more frames (6 for a short clip, +1 per 10 minutes, up to 12), never closer than 5 s apart.
    wanted = min(12, 6 + int(url_dur // 600))
    n = max(1, min(wanted, _frame_samples_for_index(), int(url_dur * 0.87 // 5) + 1))
    first, last = max(url_dur * 0.05, 2.0), url_dur * 0.92
    if last <= first:
        return []
    return [first + (last - first) * i / (n - 1) for i in range(n)] if n > 1 else [first]


def _remote_visually_similar(url: str, headers: dict[str, str],
                              url_dur: float, local_path: str,
                              remote_frames: dict[str, bytes | None] | None = None) -> bool:
    """Return True if the remote video at *url* is visually similar to *local_path*.

    Samples frames spread evenly from ~5 % to ~92 % of the video (6 to 12 samples by length, fewer when the remote index is large:
    every sample re-reads it), so opening titles are avoided and a shared intro cannot hide different later
    content.  Each
    sample downloads only the data around that seek point via HTTP Range
    requests.  *remote_frames* (timestamp -> frame) lets several candidates share one extraction of each remote frame.
    At least 85 % of compared frames must match (and at least half the planned ones must be readable), and every third of the video must agree at 75 %.
    """
    positions = _visual_sample_positions(url_dur)
    if not positions:
        return False
    n = len(positions)
    timestamps = [_format_ts(t) for t in positions]

    match_count = 0
    total_count = 0
    thirds: dict[int, list[int]] = {}      # which third of the video -> [matched, compared]
    for i, ts in enumerate(timestamps, start=1):
        print(f'  [pre-check] frame sample {i}/{n} at {ts}...', end='\r', flush=True)
        if remote_frames is not None and ts in remote_frames:
            remote_frame = remote_frames[ts]
        else:
            remote_frame = _extract_with_retries(_stream_frame, url, headers, ts)
            if remote_frames is not None:
                remote_frames[ts] = remote_frame
        local_frame  = _extract_with_retries(_video_frame_hash, local_path, ts) if remote_frame else None
        if remote_frame and local_frame:
            total_count += 1
            sim = _frame_similarity(remote_frame, local_frame)
            match = sim >= 0.85
            tally = thirds.setdefault(min(2, int(positions[i - 1] / url_dur * 3)), [0, 0])
            tally[1] += 1
            if match:
                match_count += 1
                tally[0] += 1
            print(f'  [pre-check] frame {i}/{n} at {ts}: {"match" if match else "no match"} ({sim:.0%})',
                  flush=True)
        else:
            print(f'  [pre-check] frame {i}/{n} at {ts}: could not extract', flush=True)

    # Too few readable frames is not evidence of a match: at least half of the planned ones must have been compared.
    if total_count < max(3, n // 2) or (match_count / total_count) < 0.85:
        return False
    # Same intro, different later content: every third of the video that was sampled has to agree too.
    return all(hit / seen >= 0.75 for hit, seen in thirds.values())


_VISUAL_PRECHECK_MIN_BYTES = 100 * 1024 * 1024  # 100 MB


def _decide_skip_or_replace(match_path: str, url: str, headers: dict[str, str],
                              content_length: int, skip_reason: str) -> str | None:
    """Given a confirmed content match, decide whether to skip the download or replace.

    Probes both the remote URL and the local matched file with ffprobe to
    compare resolution and size.  If the remote is the same resolution but
    strictly smaller, sets _precheck_replace_target and returns None so the
    download proceeds and the old file is replaced.  Otherwise returns
    *skip_reason* unchanged.

    For non-video files or when quality cannot be determined, falls back to a
    pure size comparison.
    """
    global _precheck_replace_target
    local_size = os.path.getsize(match_path)

    # Probe quality only when meaningful (video files or known different size)
    local_q = _video_quality(match_path) or {}
    remote_q: dict = {}
    if local_q or (content_length > 0 and content_length != local_size):
        print('  [pre-check] probing remote quality...', end='\r', flush=True)
        remote_q = _video_quality(url, headers) or {}

    if (_quality_is_replacement_candidate(remote_q, local_q, content_length, local_size)
            and not _protected_from_replace(match_path)):
        r_h, l_h = min(remote_q.get('width', 0), remote_q.get('height', 0)), min(local_q.get('width', 0), local_q.get('height', 0))
        if r_h > l_h > 0 and abs(remote_q['width'] * remote_q['height'] - local_q['width'] * local_q['height']) > local_q['width'] * local_q['height'] * 0.02:
            note = f'higher resolution {r_h}p vs {l_h}p'
        elif content_length > 0:
            note = (f'smaller file {content_length / 1024 / 1024:.1f} MB '
                    f'vs {local_size / 1024 / 1024:.1f} MB')
        else:
            note = 'smaller file'
        cname = _safe(os.path.basename(match_path))
        print(f'  [pre-check] same content, {note} — will replace {cname}', flush=True)
        _precheck_replace_target = match_path
        return None  # proceed with download; _direct_fetch will delete match_path
    return skip_reason


_VIDEO_SAMPLE_CHUNKS = 12   # small ranged reads for a same-size video: few requests, still spread over the whole file
_VIDEO_MIN_BLOCKS = 4       # of those, how many must have been read (and all must match) for a verdict
_SAMPLE_READ_TIMEOUT = 10   # seconds for one block; a read deep inside a big file can sit cold on a CDN for a long time
_SAMPLE_TOTAL_SECONDS = 45  # stop sampling after this long and judge by the blocks read so far


def _sampled_identical(url: str, headers: dict[str, str], content_length: int,
                       candidates: list[tuple[str, str]], n_chunks: int,
                       min_blocks: int | None = None) -> tuple[str, str] | None:
    """The first of *candidates* ((name, path) pairs, all exactly *content_length* bytes) whose bytes equal the remote
    file's at up to *n_chunks* evenly spaced 64 KB samples from the first block to the last, or None when none match,
    the server cannot do ranged reads, or too few blocks could be read. Costs at most *n_chunks* small requests, however
    many candidates there are.

    With *min_blocks* None every sample must be readable. Otherwise the first and last blocks are required and a slow
    or failing one in between is skipped, as long as at least *min_blocks* were read in total and none of them differs:
    the exact size plus matching start and end blocks already settles it, the rest is extra assurance."""
    chunk = 64 * 1024
    n_chunks = max(2, n_chunks)
    offsets = [round(i * (content_length - chunk) / (n_chunks - 1)) for i in range(n_chunks)]
    strict = min_blocks is None
    need = n_chunks if strict else max(2, min(min_blocks, n_chunks))
    order = [0, n_chunks - 1] + list(range(1, n_chunks - 1))      # the fast, decisive ends first
    started = time.time()
    read: dict[int, bytes] = {}
    skipped = 0
    for step, i in enumerate(order):
        if not strict and step >= 2 and time.time() - started > _SAMPLE_TOTAL_SECONDS:
            skipped += len(order) - step
            break
        print(f'  [pre-check] fetching block {len(read) + 1}/{n_chunks}...', end='\r', flush=True)
        data = _remote_range_bytes(url, headers, offsets[i], chunk,
                                   timeout=30 if strict else _SAMPLE_READ_TIMEOUT)
        if data is None:
            if strict or i in (0, n_chunks - 1):
                print(f'  [pre-check] sampled reads not possible ({_range_note or "no answer"}) -- cannot compare bytes',
                      flush=True)
                return None
            skipped += 1
            continue
        read[i] = data
    if len(read) < need:
        print(f'  [pre-check] only {len(read)} of {n_chunks} blocks could be read (need {need}) -- cannot compare bytes',
              flush=True)
        return None
    if skipped:
        print(f'  [pre-check] {skipped} slow block(s) skipped; comparing the {len(read)} read', flush=True)
    for entry, full in candidates:
        try:
            with open(full, 'rb') as f:
                differs = next((i + 1 for i in sorted(read) if f.seek(offsets[i]) is None or f.read(len(read[i])) != read[i]),
                               None)
        except OSError:
            continue
        if differs is None:
            return entry, full
        print(f'  [pre-check] {_safe(entry)}: sampled block {differs}/{n_chunks} differs -- not the same bytes', flush=True)
    return None


def _precheck_url(url: str, headers: dict[str, str], download_dir: str) -> str | None:
    """Check whether *url* appears to point to content already in *download_dir*.

    Returns a human-readable reason string if the download should be skipped,
    or None if it should proceed.

    Checks in order of increasing cost:
      1. HEAD request → filename match, exact byte-size match (free).
         For size-matched files: MIME/extension check selects the path —
         non-video files use multi-chunk sampling (1×64 KB per 5 MB for
         50–500 MB, 1×64 KB per 10 MB for 500 MB–1 GB, max 100 chunks);
         video files fall through to the AV pipeline.
      1b. Partial content probe via HTTP Range requests for large (> 50 MB)
          non-video files — fetches first + last 64 KB only.
      2. ffprobe on the remote URL → duration gate for video files.
      3. Audio fingerprint — pipes 120 s of remote audio through fpcalc
         (~2.6 MB downloaded); eliminates or confirms candidates.
      4. Visual frame sampling (only for files ≥ 100 MB) → ffmpeg seeks to
         one frame every 15 s; each seek downloads only the data around that
         keyframe.
    """
    # --- 1. HEAD request: filename and size ---
    print('  [pre-check] HEAD request...', end='\r', flush=True)
    content_length = 0
    head_name: str | None = None
    head_headers = None
    _close_held_relay()      # a relay kept for a download that never happened
    try:
        req = urllib.request.Request(url, headers=headers, method='HEAD')
        with net_stats.urlopen(req, timeout=15) as resp:
            content_length = int(resp.headers.get('Content-Length', 0))
            head_name = _name_from_response(resp, url)
            head_headers = resp.headers
    except urllib.error.HTTPError as e:
        fetch_diagnostics.log_fetch_failure(url, headers, e, 'HEAD')
    except (urllib.error.URLError, OSError, ValueError):
        pass  # HEAD not supported by all servers — continue to other checks

    size_str = f'{content_length / 1024 / 1024:.1f} MB' if content_length else 'unknown size'
    print(f'  [pre-check] HEAD: {size_str}{f", name: {_safe(head_name)}" if head_name else ""}', flush=True)

    if not content_length:
        print('  [pre-check] the server gave no size, so the same-size shortcut is skipped', flush=True)

    if head_name:
        name_path = os.path.join(download_dir, head_name)
        if os.path.isfile(name_path) and not _is_temp_file(head_name):
            reason = f'already exists: {_safe(head_name)}'
            return _decide_skip_or_replace(name_path, url, headers, content_length, reason)

    _HASH_MAX_BYTES = 50 * 1024 * 1024  # full hash for files ≤ 50 MB; chunks for larger

    if content_length > 0:
        # Collect every existing file whose size matches the remote size.
        size_matched: list[tuple[str, str]] = []
        for entry in os.listdir(download_dir):
            if _is_temp_file(entry):
                continue
            full = os.path.join(download_dir, entry)
            if os.path.isfile(full) and os.path.getsize(full) == content_length:
                size_matched.append((entry, full))

        if size_matched:
            print(f'  [pre-check] same size to the byte as: {", ".join(_safe(e) for e, _ in size_matched)}', flush=True)
            if content_length <= _HASH_MAX_BYTES:
                # Small file: download the full remote content and compare SHA-256.
                print('  [pre-check] downloading for hash comparison...', end='\r', flush=True)
                remote_hash = _remote_full_hash(url, headers)
                if remote_hash:
                    for entry, full in size_matched:
                        if _file_hash(full) == remote_hash:
                            reason = f'hash match: {_safe(entry)}'
                            return _decide_skip_or_replace(full, url, headers, content_length, reason)
                    print('  [pre-check] same size but different content — proceeding with download', flush=True)
                # If remote_hash is None (network error) fall through and proceed.
            else:
                # Large file: use MIME/extension to pick the verification path.
                # Video files skip straight to the AV pipeline below; non-video
                # files are sampled with evenly-spaced 64 KB chunks.
                is_video = _is_video_filename(head_name or url)
                if not is_video:
                    _MB = 1024 * 1024
                    # Target chunk count from file size: ~1 per 5 MB up to 500 MB, ~1 per 10 MB above.
                    if content_length <= 500 * _MB:
                        target = content_length // (5 * _MB)
                    else:
                        target = content_length // (10 * _MB)
                    n_chunks = min(100, max(2, target))
                    matched = _sampled_identical(url, headers, content_length, size_matched, n_chunks)
                    if matched:
                        reason = f'chunk match ({n_chunks} samples): {_safe(matched[0])}'
                        return _decide_skip_or_replace(matched[1], url, headers, content_length, reason)
                    # No chunk match found — fall through to duration pipeline.
                else:
                    # A video the same size to the byte as an existing file. The audio/visual pipeline below needs
                    # the remote duration, which some CDNs will not let ffprobe read; a handful of small ranged
                    # reads decides it without that. Identical size and identical samples across the whole file
                    # means the same file, so there is nothing to compare for quality and no need to download.
                    matched = _sampled_identical(url, headers, content_length, size_matched, _VIDEO_SAMPLE_CHUNKS,
                                                 min_blocks=_VIDEO_MIN_BLOCKS)
                    if matched:
                        return (f'identical to existing {_safe(matched[0])} '
                                f'(same size, start, end and sampled blocks match)')

    # --- 1b. Partial content probe for large non-video files (no size match) ---
    # For files > 50 MB where we couldn't match by name or size, sample the
    # first and last 64 KB via Range requests — cheap and definitive for
    # identical files regardless of what they're named.
    if content_length > _HASH_MAX_BYTES and head_name:
        _, head_ext = os.path.splitext(head_name)
        if not _is_video_filename(head_name):
            match = _remote_partial_match(url, headers, content_length, download_dir, head_ext)
            if match:
                match_path = os.path.join(download_dir, match)
                reason = f'partial content match with existing: {_safe(match)}'
                return _decide_skip_or_replace(match_path, url, headers, content_length, reason)

    # --- 2. ffprobe remote duration (video files only) ---
    _set_status('  [pre-check] probing remote duration...')
    url_dur = _remote_video_duration(url, headers)
    if url_dur is None:
        print(f'  [pre-check] duration unavailable ({_duration_probe_note or "unknown reason"}) — proceeding with download')
        return None  # can't probe — proceed with download
    print(f'  [pre-check] remote duration: {url_dur:.1f}s')

    return _precheck_av(url, headers, download_dir, url_dur, content_length, head_headers)


def _relay_memory_blocks() -> int | None:
    """How many 128 KB blocks the relay may remember: RELAY_MEMORY_MB (default 64), 0 = no limit (None)."""
    try:
        mb = int(os.getenv('RELAY_MEMORY_MB', '64'))
    except ValueError:
        mb = 64
    if mb < 0:
        mb = 64
    return None if mb == 0 else max(1, mb * 1024 // (remote_cache_relay.BLOCK // 1024))


def _env_number(name: str, default: float, minimum: float = 0) -> float:
    try:
        value = float(os.getenv(name, ''))
    except ValueError:
        return default
    return value if value >= minimum else default


# Hosts whose background fill failed earlier in this run (refused or cut the long ranged stream): their later
# files are not filled again, so a server that cannot do it is asked once, not once per file.
_fill_refused_hosts: set[str] = set()


def _note_fill_outcome(url: str, headers: dict[str, str], relay) -> None:
    """If *relay*'s background fill ended in an error, log it (fetch_failures.log) and stop filling from that host."""
    error = getattr(relay, 'fill_error', '')
    if not error:
        return
    host = urllib.parse.urlparse(url).netloc
    fetch_diagnostics.log_fetch_failure(url, headers, remote_cache_relay.RemoteError(error), 'FILL')
    if host not in _fill_refused_hosts:
        _fill_refused_hosts.add(host)
        print(f'  [relay] background fill failed on {host} ({error}) -- not filling from it again this run', flush=True)


def _relay_prefetch_wanted(content_length: int, url: str = '') -> bool:
    """RELAY_PREFETCH on, the host not one whose fill already failed this run, and the file no bigger than
    RELAY_PREFETCH_MAX_MB (0 = no limit; default 2048)."""
    if os.getenv('RELAY_PREFETCH', '').strip().lower() not in ('true', '1', 'yes'):
        return False
    if url and urllib.parse.urlparse(url).netloc in _fill_refused_hosts:
        return False
    cap_mb = _env_number('RELAY_PREFETCH_MAX_MB', 2048)
    return cap_mb == 0 or content_length <= cap_mb * 1024 * 1024


_RELAY_PRIORITY_WINDOW = 2 * 1024 * 1024    # bytes read either side of each expected sample position


def _relay_priority_ranges(content_length: int, url_dur: float) -> list[tuple[int, int]]:
    """Byte ranges the pre-check's stages are expected to read, in the order they will want them: the start of the file,
    the audio-fingerprint stretches, then the sampled frames. A position in the video is mapped to the same fraction
    of the file, which is an estimate (bitrates vary), so a miss only costs an ordinary request later."""
    fractions = [0.0]
    for start, length in _audio_segments(url_dur):
        fractions += [start / url_dur, (start + length) / url_dur]
    fractions += [t / url_dur for t in _visual_sample_positions(url_dur)]
    ranges = []
    for f in fractions:
        centre = int(min(max(f, 0.0), 1.0) * content_length)
        ranges.append((max(0, centre - _RELAY_PRIORITY_WINDOW), min(content_length - 1, centre + _RELAY_PRIORITY_WINDOW)))
    return ranges


# A relay whose background fill is still running (or finished) when the pre-check decided to download: the download is
# served from its memory instead of asking the server for the file again.
_held_relay: dict | None = None


def _close_held_relay() -> None:
    global _held_relay
    held, _held_relay = _held_relay, None
    if held is not None:
        held['relay'].close()


def _open_relay(url: str, headers: dict[str, str], content_length: int, url_dur: float, prefetch: bool):
    """Start a local relay for *url*; returns (relay, local_url), or (None, None) when it cannot be used (the checks then
    read the remote directly). With *prefetch* the whole file starts filling in the background, the ranges the
    checks will read first."""
    if content_length <= 0:
        return None, None
    if _remote_index_span:
        print(f'  [pre-check] reading the index once ({_remote_index_span[1] / 1048576:.1f} MB)...', flush=True)
    ext = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower()
    ext = ext if re.fullmatch(r'\.[a-z0-9]{1,5}', ext) else '.mp4'
    relay = remote_cache_relay.CacheRelay(
        url, headers, content_length, _remote_index_span,
        content_type=mimetypes.guess_type('x' + ext)[0] or 'video/mp4', filename='relay' + ext,
        max_blocks=_relay_memory_blocks(), wait_ahead_mb=_env_number('RELAY_WAIT_AHEAD_MB', 2),
        stall_seconds=_env_number('RELAY_STALL_SECONDS', 15, minimum=1))
    local_url = relay.start()
    if not local_url:
        print('  [pre-check] could not set up the local cache -- reading directly', flush=True)
        return None, None
    if prefetch:
        print(f'  [pre-check] filling the file into memory in the background ({content_length / 1048576:.0f} MB)...',
              flush=True)
        relay.start_fill(_relay_priority_ranges(content_length, url_dur))
    return relay, local_url


def _precheck_av(url: str, headers: dict[str, str], download_dir: str, url_dur: float, content_length: int,
                 head_headers=None) -> str | None:
    """Steps 3-4 of the pre-check (audio fingerprint, visual sampling) for a remote video whose duration is known.

    For an MP4 these run ffmpeg/ffprobe several times, and every run would read the whole index again from a CDN that
    throttles. So the remote file is read through a local relay (remote_cache_relay): the index is fetched ONCE and every
    block read is remembered. With RELAY_PREFETCH on, the relay also fills the whole file in the background and, when the
    verdict is "download", is kept (`_held_relay`) so the download is served from its memory."""
    global _held_relay, _remote_index_bytes
    duration_candidates: list[str] = []
    for entry in os.listdir(download_dir):
        if _is_temp_file(entry):
            continue
        full = os.path.join(download_dir, entry)
        if not os.path.isfile(full):
            continue
        if not _is_video_filename(entry):
            continue
        existing_dur = _video_duration(full)
        if existing_dur is not None and abs(url_dur - existing_dur) <= 1.0:
            duration_candidates.append(full)

    prefetch = _relay_prefetch_wanted(content_length, url)
    if not duration_candidates:
        print('  [pre-check] no duration match — proceeding with download', flush=True)
        if prefetch:         # nothing to compare, so the download is certain: start it in memory now
            relay, _ = _open_relay(url, headers, content_length, url_dur, True)
            if relay is not None:
                _held_relay = {'url': url, 'relay': relay, 'head_headers': head_headers, 'size': content_length, 'headers': headers}
        return None  # no duration match — proceed with download

    relay, local_url = _open_relay(url, headers, content_length, url_dur, prefetch)
    check_url, check_headers = (local_url, {}) if relay is not None else (url, headers)
    held_index_bytes = _remote_index_bytes
    if relay is not None:
        _remote_index_bytes = 0     # the index is local now: normal frame count and limits, not the big-index ones
    verdict = None
    finished = False
    try:
        verdict = _precheck_av_stages(check_url, check_headers, url_dur, content_length, duration_candidates)
        finished = True
        return verdict
    finally:
        _remote_index_bytes = held_index_bytes
        if relay is not None:
            print(f'  [pre-check] remote reads for these checks: {relay.summary()}', flush=True)
            _note_fill_outcome(url, headers, relay)
            if finished and verdict is None and prefetch:
                _held_relay = {'url': url, 'relay': relay, 'head_headers': head_headers, 'size': content_length, 'headers': headers}
            else:
                relay.close()


def _audio_segments(duration: float) -> list[tuple[float, int]]:
    """(start, seconds) stretches to fingerprint: the opening, plus the middle and the end of a longer video."""
    if duration < 300:
        return [(0.0, 120)]
    return [(0.0, 40), (duration * 0.4, 40), (duration * 0.75, 40)]


def _precheck_av_stages(url: str, headers: dict[str, str], url_dur: float, content_length: int,
                        duration_candidates: list[str]) -> str | None:
    # --- 3. Audio fingerprint ---
    # Stream 120 s of audio from the remote URL through fpcalc (~2.6 MB).
    # Confirms or eliminates duration candidates before the more expensive
    # visual check.  Inconclusive results (0.5 ≤ sim < 0.85) fall through.
    print('  [pre-check] audio fingerprint...', end='\r', flush=True)
    segments = _audio_segments(url_dur)
    url_fps = [_remote_audio_fingerprint(url, headers, start, length) for start, length in segments]
    if any(fp is not None for fp in url_fps):
        surviving: list[str] = []
        for candidate in duration_candidates:
            sims = []
            for (start, length), url_fp in zip(segments, url_fps):
                local_fp = _remote_audio_fingerprint(candidate, {}, start, length) if url_fp is not None else None
                if url_fp is not None and local_fp is not None:
                    sims.append(_fingerprint_similarity(url_fp, local_fp))
            if not sims:
                surviving.append(candidate)
                continue
            sim = min(sims)          # every sampled stretch has to agree, not just the opening
            cname = _safe(os.path.basename(candidate))
            print(f'  [pre-check] audio vs {cname}: {sim:.0%} (worst of {len(sims)} stretches)', flush=True)
            if sim >= 0.85:
                reason = (f'audio fingerprint match: {cname} '
                          f'({url_dur:.1f}s, {sim:.0%})')
                return _decide_skip_or_replace(candidate, url, headers, content_length, reason)
            if sim >= 0.5:
                surviving.append(candidate)  # inconclusive — keep for visual check
            # sim < 0.5: clearly different audio — drop candidate
        duration_candidates = surviving

    if not duration_candidates:
        print('  [pre-check] audio ruled out all candidates — proceeding with download', flush=True)
        return None

    # --- 4. Visual frame sampling (large files only) ---
    # For files under 100 MB, the full download is cheap enough that we skip
    # the per-frame probing and let the post-download hash/AV check handle it.
    if content_length >= _VISUAL_PRECHECK_MIN_BYTES:
        remote_frames: dict[str, bytes | None] = {}     # the remote frames are the same for every candidate
        for candidate in duration_candidates:
            cname = _safe(os.path.basename(candidate))
            print(f'  [pre-check] visually sampling against {cname} ({url_dur:.1f}s)...', flush=True)
            if _remote_visually_similar(url, headers, url_dur, candidate, remote_frames):
                reason = (f'visually similar to existing: {_safe(os.path.basename(candidate))} '
                          f'({url_dur:.1f}s)')
                return _decide_skip_or_replace(candidate, url, headers, content_length, reason)

    print('  [pre-check] no AV match — proceeding with download', flush=True)
    return None


# Real content name for the next _direct_fetch that has no better name of its own; set (and cleared)
# by handlers that learn the name from somewhere other than the file host, e.g. an eroscripts thread title.
_pending_name_hint: str | None = None


_PRECHECK_CATEGORIES = (('already exists', 'name match'), ('hash match', 'hash match'), ('chunk match', 'chunk match'),
                        ('partial content', 'partial match'), ('identical to existing', 'size shortcut'),
                        ('audio fingerprint', 'audio match'), ('visually similar', 'visual match'))


def _precheck_category(reason: str | None) -> str:
    """What settled the pre-check, as a short label for the statistics."""
    if reason is None:
        return 'no match'
    text = reason.lower()
    return next((label for prefix, label in _PRECHECK_CATEGORIES if text.startswith(prefix)), 'other')


def _direct_fetch(*args, **kwargs) -> bool:
    """_direct_fetch_inner, with the time it spent downloading (pre-check excluded) noted against the current link."""
    started = time.perf_counter()
    pre_before = net_stats.collector.current_precheck_seconds()
    try:
        return _direct_fetch_inner(*args, **kwargs)
    finally:
        pre = net_stats.collector.current_precheck_seconds() - pre_before
        net_stats.collector.note(download_seconds=max(0.0, time.perf_counter() - started - pre))


# (final URL, download folder) -> why it was settled, for links fetched or skipped earlier in this run. A link reached
# again from another source path is not probed a second time.
_links_handled: dict[tuple[str, str], str] = {}


def _write_from_held_relay(video_url: str, writing_path: str, override_name: str | None) -> str | None:
    """Write *writing_path* from the relay the pre-check kept for *video_url*, whose background fill has been loading the
    file into memory: no new request for the data the fill already has. Returns the file extension, or None when there
    is no such relay or it could not deliver the whole file (the caller then downloads normally)."""
    global _held_relay, _last_fetch_original_name
    held, _held_relay = _held_relay, None
    if held is None:
        return None
    relay = held['relay']
    if held['url'] != video_url:
        relay.close()
        return None
    try:
        head = types.SimpleNamespace(headers=held['head_headers']) if held['head_headers'] is not None else None
        size = held['size']
        print(f'  file size: {size / 1048576:.1f} MB (from the background fill)')
        written = 0
        try:
            with open(writing_path, 'wb') as f:
                for block in relay.iter_blocks():
                    f.write(block)
                    written += len(block)
                    _set_status(f'  downloading... {written / (1 << 20):.1f} / {size / (1 << 20):.1f} MB (memory)')
        except (remote_cache_relay.RemoteError, OSError) as e:
            print(f'  the background fill did not finish ({e}) -- downloading normally', flush=True)
            written = -1
        print(f'  [relay] {relay.summary()}', flush=True)
        _note_fill_outcome(video_url, held.get('headers') or {}, relay)
        if written != size:
            if os.path.exists(writing_path):
                os.remove(writing_path)
            return None
        if head is None:
            return None
        _last_fetch_original_name = override_name or _name_from_response(head, video_url)
        return _ext_from_response(head, video_url)
    finally:
        relay.close()


def _direct_fetch_inner(video_url: str, download_dir: str, temp_prefix: str, headers: dict[str, str],
                        override_name: str | None = None) -> bool:
    """Download *video_url* straight to *download_dir* using urllib, no browser needed.

    Writes to a .part file while in progress so that wait_for_download ignores
    it until the download is complete, then renames to the final temp name.
    This ensures an interrupted download is never mistaken for a finished one.
    The file extension is taken from the Content-Disposition header when present
    so that non-video files (e.g. .funscript, .zip) keep their original extension.

    override_name, when given, is used as the saved filename's stem instead of
    whatever Content-Disposition/the URL provides. Needed for CDNs that serve
    the video from an opaque token/hash URL with no real title in the response
    — without an override the file would be saved under that hash forever,
    which check_funscripts/fix_garbled_names can never fuzzy-match to anything.
    """
    global _last_fetch_original_name, _last_download_skipped, _precheck_replace_target
    _last_download_skipped = False
    _precheck_replace_target = None
    override_name = override_name or _pending_name_hint

    # Pre-download duplicate check: HEAD + ffprobe remote duration.
    # Zero bandwidth cost — we only proceed with the full download if nothing
    # similar already exists in download_dir.
    _pre_started = time.perf_counter()
    _handled_key = (video_url.split('#', 1)[0], os.path.normcase(os.path.abspath(download_dir)))
    skip_reason = _links_handled.get(_handled_key)
    if skip_reason:
        # The same final link, reached again through another source path: already settled this run, so no
        # HEAD / ffprobe / frame requests again.
        skip_reason = f'same link already handled this run ({skip_reason})'
        net_stats.collector.note(precheck_seconds=0.0, precheck_result='repeat link')
    else:
        skip_reason = _precheck_url(video_url, headers, download_dir)
        net_stats.collector.note(precheck_seconds=time.perf_counter() - _pre_started,
                                 precheck_result=_precheck_category(skip_reason))
        if skip_reason:
            _links_handled[_handled_key] = skip_reason
    if skip_reason:
        print(f'  [pre-check] skipping — {skip_reason}')
        _last_download_skipped = True
        return False

    writing_path = os.path.join(download_dir, f'{temp_prefix}.part')
    ext = _write_from_held_relay(video_url, writing_path, override_name)
    if ext is None:
        req = urllib.request.Request(video_url, headers=headers)
        try:
            response_cm = net_stats.urlopen(req)
        except urllib.error.HTTPError as e:
            fetch_diagnostics.log_fetch_failure(video_url, headers, e)
            raise
        with response_cm as response:
            ext = _ext_from_response(response, video_url)
            _last_fetch_original_name = override_name or _name_from_response(response, video_url)
            size_mb = int(response.headers.get('Content-Length', 0)) / 1024 / 1024
            if size_mb:
                print(f'  file size: {size_mb:.1f} MB')
            done_bytes = 0
            with open(writing_path, 'wb') as f:
                while chunk := response.read(65536):
                    f.write(chunk)
                    done_bytes += len(chunk)
                    done_mb = done_bytes / (1 << 20)
                    if size_mb:
                        _set_status(f'  downloading... {done_mb:.1f} / {size_mb:.1f} MB')
                    else:
                        _set_status(f'  downloading... {done_mb:.1f} MB')
    final_temp = os.path.join(download_dir, f'{temp_prefix}{ext}')
    os.rename(writing_path, final_temp)
    _links_handled[_handled_key] = 'downloaded earlier'
    final_temp = _fix_av_extension(final_temp)

    # Content-based duplicate check: compare the downloaded bytes against every
    # existing file with the same extension.  Catches cases where the remote
    # filename differs from the local copy (e.g. "_maxinterval" suffix) and
    # where Content-Length was absent so the pre-check couldn't compare sizes.
    existing_match = _file_matches_any_existing(final_temp, download_dir)
    if existing_match:
        existing_path = os.path.join(download_dir, existing_match)
        new_size = os.path.getsize(final_temp)
        old_size = os.path.getsize(existing_path)
        if new_size < old_size and not _protected_from_replace(existing_path):
            # New file is smaller (better compressed) — replace the old one
            os.remove(existing_path)
            print(f'  [post-check] replacing {_safe(existing_match)} with smaller identical-content file '
                  f'({old_size // 1024} KB → {new_size // 1024} KB)')
        else:
            os.remove(final_temp)
            print(f'  [post-check] duplicate of existing file: {_safe(existing_match)} — removed')
            _last_download_skipped = True
            return False

    # If the pre-check flagged a file for replacement (same content, better quality
    # or smaller size), delete it now that the new download has succeeded.
    replace_target: str = _precheck_replace_target or ''
    if replace_target and os.path.isfile(replace_target):
        rname = _safe(os.path.basename(replace_target))
        os.remove(replace_target)
        print(f'  [pre-check] replaced {rname} with new download')
        _precheck_replace_target = None

    return True


def _get_max_resolution() -> int:
    """Read MAX_RESOLUTION from the environment (default 1080)."""
    try:
        return int(os.getenv('MAX_RESOLUTION', '1080'))
    except ValueError:
        return 1080


def _get_skip_title_keywords() -> list[str]:
    """SKIP_TITLE_KEYWORDS from the environment: semicolon-separated,
    case-insensitive words/phrases (e.g. a creator's periodic vote/poll
    posts, which never have a funscript and just clutter the library) --
    [] (the default) disables this entirely."""
    raw = os.getenv('SKIP_TITLE_KEYWORDS', '').strip()
    return [kw.strip().lower() for kw in raw.split(';') if kw.strip()]


def _matches_skip_keyword(folder_name: str, keywords: list[str]) -> str | None:
    """The first keyword (if any) that appears in *folder_name*, case-insensitive."""
    lowered = folder_name.lower()
    for kw in keywords:
        if kw in lowered:
            return kw
    return None


def _parse_resolution(text: str) -> int:
    """Return the first resolution value (e.g., 1080) found in *text*, or 0."""
    for res in [2160, 1080, 720, 480, 360, 240]:
        if str(res) in text:
            return res
    return 0


def _pick_best(candidates: list, resolution_fn) -> tuple:
    """
    Return (best_candidate, resolution) honoring MAX_RESOLUTION.
    Picks the highest resolution <= MAX_RESOLUTION.
    Falls back to the lowest available if every option exceeds the cap.
    """
    max_res = _get_max_resolution()
    scored = [(c, resolution_fn(c)) for c in candidates]
    eligible = [(c, r) for c, r in scored if 0 < r <= max_res]
    if eligible:
        return max(eligible, key=lambda x: x[1])
    # Nothing at or below the cap — take the lowest available to avoid an oversized download.
    return min(scored, key=lambda x: x[1])


def _closer_to_target_resolution(new_height: int, old_height: int, max_res: int) -> bool:
    """Return True if *new_height* fits MAX_RESOLUTION better than *old_height*.

    Same policy as _pick_best: a height at or under the cap wins, and the
    highest such height wins; if both exceed the cap, the smaller excess wins.
    An unknown height (0) never beats a known one.
    """
    if new_height <= 0:
        return False
    if old_height <= 0:
        return True
    new_ok = new_height <= max_res
    old_ok = old_height <= max_res
    if new_ok != old_ok:
        return new_ok
    if new_ok:  # both within the cap — higher is better
        return new_height > old_height
    return new_height < old_height  # both exceed the cap — smaller excess is better


# ---------------------------------------------------------------------------
# Per-domain download handlers
# Each handler receives (driver, url, download_dir) and is responsible for
# placing a completed file in download_dir.  Returns True on success.
# ---------------------------------------------------------------------------

def _gofile_website_token(driver) -> str:
    """Extract the website token gofile embeds in its global JS bundle."""
    try:
        req = urllib.request.Request(
            'https://gofile.io/dist/js/global.js',
            headers={'User-Agent': 'Mozilla/5.0'},
        )
        with net_stats.urlopen(req, timeout=10) as resp:
            js = resp.read().decode('utf-8', errors='replace')
        m = re.search(r'websiteToken\s*[=:]\s*["\']([^"\']{4,})', js)
        if m:
            return m.group(1)
    except Exception:
        pass
    # Try reading it from the live page JS context
    try:
        token = driver.execute_script(
            'return (window.appdata && window.appdata.websiteToken) || null'
        )
        if token:
            return str(token)
    except Exception:
        pass
    return 'websiteToken'


def download_gofile(driver, url: str, download_dir: str) -> bool:
    """Download files from a gofile.io share via the public API + direct fetch.

    gofile requires a guest-account token and a website token to authenticate
    CDN download links; clicking the page button is unreliable because their
    UI changes frequently and zip-creation jobs leave no .part file to detect.
    """
    m = re.search(r'gofile\.io/d/([A-Za-z0-9]+)', url)
    if not m:
        print('  [gofile.io] could not parse content ID from URL')
        return False
    content_id = m.group(1)

    # Create a guest account to get a token
    try:
        req = urllib.request.Request(
            'https://api.gofile.io/accounts',
            data=b'',
            headers={'User-Agent': 'Mozilla/5.0', 'Content-Type': 'application/json'},
        )
        with net_stats.urlopen(req, timeout=10) as resp:
            acct = json.loads(resp.read())
        guest_token = acct['data']['token']
    except Exception as e:
        print(f'  [gofile.io] could not get guest token: {e}')
        return False

    # Navigate so the page JS initialises (needed to read the website token)
    driver.get(url)
    time.sleep(2)
    wt = _gofile_website_token(driver)

    # Fetch the content metadata
    api_url = (
        f'https://api.gofile.io/contents/{content_id}'
        f'?token={guest_token}&wt={wt}'
    )
    try:
        req = urllib.request.Request(
            api_url,
            headers={
                'User-Agent': 'Mozilla/5.0',
                'Authorization': f'Bearer {guest_token}',
            },
        )
        with net_stats.urlopen(req, timeout=15) as resp:
            meta = json.loads(resp.read())
    except Exception as e:
        print(f'  [gofile.io] API error fetching metadata: {e}')
        return False

    if meta.get('status') != 'ok':
        print(f'  [gofile.io] API status: {meta.get("status")} — link may be invalid or password-protected')
        return False

    children = meta['data'].get('children', {})
    files = [c for c in children.values() if c.get('type') == 'file']
    if not files:
        print('  [gofile.io] no downloadable files found in share')
        return False

    # CDN download links require the guest token as a cookie
    dl_headers = {
        'User-Agent': 'Mozilla/5.0',
        'Cookie': f'accountToken={guest_token}',
    }
    triggered = False
    for file_meta in files:
        link = file_meta.get('link') or file_meta.get('directLink')
        name = file_meta.get('name', 'gofile_download')
        if not link:
            continue
        print(f'  [gofile.io] fetching: {name}')
        ok = _direct_fetch(link, download_dir, '_gofile_temp', dl_headers)
        if ok:
            triggered = True
        elif not _last_download_skipped:
            print(f'  [gofile.io] fetch failed: {name}')

    return triggered


_HANIME_TITLE_SUFFIX_RE = re.compile(r'\s*[-|–]\s*hanime1\.me\s*$', re.IGNORECASE)


def download_hanime(driver, url: str, download_dir: str) -> bool:
    """Navigate to a hanime1.me watch page and download the highest available resolution."""
    driver.get(url)

    try:
        wait = WebDriverWait(driver, 5)

        # Capture the watch page's title before navigating away — the CDN
        # data-url below is an opaque token link with no real title in its
        # response, so this is the only point the actual video title is
        # available to name the saved file with. Without it, the file gets
        # saved under that token/hash and can never be fuzzy-matched to a
        # funscript by check_funscripts/fix_garbled_names.
        title_override = _page_title_override(driver.title, _HANIME_TITLE_SUFFIX_RE)

        # Wait for the download anchor to be present — headless mode renders
        # slower so a fixed sleep is not reliable here.
        try:
            download_btn = wait.until(EC.presence_of_element_located((By.ID, 'downloadBtn')))
        except TimeoutException:
            if _is_cloudflare_blocked(driver):
                raise CloudflareBlockedError('hanime1.me blocked by Cloudflare in headless mode')
            print('  [hanime1.me] timed out waiting for #downloadBtn')
            print(f'  [hanime1.me] current URL : {driver.current_url}')
            print(f'  [hanime1.me] page title  : {driver.title!r}')
            return False

        download_page_url = download_btn.get_attribute('href')
        if not download_page_url:
            print('  [hanime1.me] downloadBtn has no href')
            return False

        # Navigate directly to the download page in the same tab.
        driver.get(download_page_url)

        # Wait for at least one quality link to appear in the resolution table.
        try:
            wait.until(EC.presence_of_element_located((By.XPATH, '//a[@data-url]')))
        except TimeoutException:
            print('  [hanime1.me] timed out waiting for quality links on download page')
            print(f'  [hanime1.me] current URL : {driver.current_url}')
            print(f'  [hanime1.me] page title  : {driver.title!r}')
            return False
        links = driver.find_elements(By.XPATH, '//a[@data-url]')
        if not links:
            print('  [hanime1.me] no data-url links found on download page')
            return False

        best, resolution = _pick_best(
            links,
            lambda el: _parse_resolution(el.get_attribute('data-url') or ''),
        )
        video_url = best.get_attribute('data-url')
        if not video_url:
            print('  [hanime1.me] best link has no data-url value')
            return False

        # The data-url contains a self-contained token, so no browser session is needed.
        # Downloading via urllib avoids the browser opening the mp4 inline.
        print(f'  [hanime] fetching {resolution}p...')
        return _direct_fetch(video_url, download_dir, '_hanime_temp', {'Referer': 'https://hanime1.me/'},
                              override_name=title_override)

    except CloudflareBlockedError:
        raise  # let find_and_download handle the retry prompt
    except Exception as e:
        print(f'  [hanime1.me] handler error: {e}')

    return False


def download_eporner(driver, url: str, download_dir: str) -> bool:
    """Navigate to an eporner.com video page and download the best quality within MAX_RESOLUTION.

    eporner hides its download div (display:none) but Selenium can still read
    the href attributes.  AV1 links (.download-av1 a) are preferred over h264
    (.download-h264 a) when available.
    """
    driver.get(url)

    try:
        time.sleep(2)

        # Prefer AV1; fall back to h264 if none found.
        links = driver.find_elements(By.CSS_SELECTOR, '.download-av1 a')
        codec = 'av1'
        if not links:
            links = driver.find_elements(By.CSS_SELECTOR, '.download-h264 a')
            codec = 'h264'
        if not links:
            print('  [eporner.com] no download links found in #downloaddiv')
            return False

        best, resolution = _pick_best(
            links,
            lambda el: _parse_resolution((el.get_attribute('href') or '') + (el.text or '')),
        )
        rel_href = best.get_attribute('href') or ''
        if not rel_href:
            print('  [eporner.com] best link has no href')
            return False

        # hrefs are root-relative (/dload/...) — prepend the origin.
        video_url = rel_href if rel_href.startswith('http') else f'https://www.eporner.com{rel_href}'

        print(f'  [eporner.com] fetching {resolution}p ({codec})...')
        return _direct_fetch(video_url, download_dir, '_eporner_temp',
                             {'Referer': 'https://www.eporner.com/'})

    except Exception as e:
        print(f'  [eporner.com] handler error: {e}')

    return False


def download_fapnation(driver, url: str, download_dir: str) -> bool:
    """Navigate to a fap-nation.org post and download the best quality within MAX_RESOLUTION.

    Quality buttons are rendered as .wp-block-button__link anchors whose visible
    text contains the resolution label (e.g. "1080P", "720P").
    """
    driver.get(url)

    try:
        time.sleep(2)

        links = driver.find_elements(By.XPATH,
            '//a[contains(@class,"wp-block-button__link") and @href]'
        )
        if not links:
            print('  [fap-nation.org] no quality buttons found on page')
            return False

        best, resolution = _pick_best(
            links,
            lambda el: _parse_resolution(el.text or ''),
        )
        video_url = best.get_attribute('href') or ''
        if not video_url:
            print('  [fap-nation.org] best quality button has no href')
            return False

        print(f'  [fap-nation.org] fetching {resolution}p...')
        return _direct_fetch(video_url, download_dir, '_fapnation_temp',
                             {'Referer': 'https://fap-nation.org/'})

    except Exception as e:
        print(f'  [fap-nation.org] handler error: {e}')

    return False


def download_rule34xxx(driver, url: str, download_dir: str) -> bool:
    """Navigate to a rule34.xxx post page and download the original file."""
    driver.get(url)

    try:
        time.sleep(1)

        # The original file link is an <a> whose visible text is "Original image".
        link = driver.find_element(By.XPATH,
            '//a[contains(normalize-space(.),"Original image")]'
        )
        video_url = link.get_attribute('href') or ''
        if not video_url:
            print('  [rule34.xxx] "Original image" link has no href')
            return False

        # Strip query string for a clean extension, but keep full URL for the request.
        print('  [rule34.xxx] fetching original...')
        return _direct_fetch(video_url, download_dir, '_r34xxx_temp',
                             {'Referer': 'https://rule34.xxx/'})

    except Exception as e:
        print(f'  [rule34.xxx] handler error: {e}')

    return False


def download_rule34us(driver, url: str, download_dir: str) -> bool:
    """Navigate to a rule34.us post page and download its video: the page embeds the file directly as
    <video><source src="…/<hash>.mp4"> (a .webm source beside it), so the mp4 is fetched as it is."""
    driver.get(url)

    try:
        time.sleep(1)
        sources = driver.find_elements(By.CSS_SELECTOR, 'video source')
        urls = [(e.get_attribute('src') or '', (e.get_attribute('type') or '')) for e in sources]
        urls = [(u, t) for u, t in urls if u]
        if not urls:
            video = driver.find_elements(By.CSS_SELECTOR, 'video[src]')
            urls = [(v.get_attribute('src'), '') for v in video if v.get_attribute('src')]
        if not urls:
            print('  [rule34.us] no video element found -- the post may be an image')
            return False
        # The mp4 first; the webm is only a fallback when the page offers nothing else.
        urls.sort(key=lambda ut: not (ut[1] == 'video/mp4' or ut[0].lower().split('?')[0].endswith('.mp4')))
        print('  [rule34.us] fetching the embedded video...')
        return _direct_fetch(urls[0][0], download_dir, '_r34us_temp', {'Referer': 'https://rule34.us/'})

    except Exception as e:
        print(f'  [rule34.us] handler error: {e}')

    return False


def _browser_session_headers(driver, url: str, referer: str) -> dict[str, str]:
    """Headers that make a urllib request look like the logged-in browser that found *url*.

    Same User-Agent as the driver (minus the "Headless" tell) and the driver's cookies that a browser would send
    to this URL's host, so links gated by the browser's login session work in _direct_fetch too.
    """
    headers = {'Referer': referer}
    try:
        ua = driver.execute_script('return navigator.userAgent') or ''
        if ua:
            headers['User-Agent'] = ua.replace('HeadlessChrome', 'Chrome')
    except WebDriverException:
        pass
    try:
        host = (urlparse(url).hostname or '').lower()
        pairs = []
        for c in driver.get_cookies():
            dom = (c.get('domain') or '').lstrip('.').lower()
            if dom and (host == dom or host.endswith('.' + dom)):
                pairs.append(f"{c['name']}={c['value']}")
        if pairs:
            headers['Cookie'] = '; '.join(pairs)
    except WebDriverException:
        pass
    return headers


_rule34video_browser_logged_in: bool = False


def _rule34video_browser_login(driver) -> bool:
    """Log into rule34video.com via the header login popup. Returns True if successful.

    Best-effort: only some videos are gated behind a login, so a missing/failed
    login here doesn't block the download — download_rule34video still tries
    anonymously and surfaces a clearer error if that turns out to need an account.
    """
    global _rule34video_browser_logged_in
    if _rule34video_browser_logged_in:
        return True

    driver.get('https://rule34video.com/')
    time.sleep(2)

    # The saved browser profile (browser_session) keeps the session between runs; the header's #login link only
    # exists for anonymous visitors, so without it we're already signed in and there's nothing to type.
    if not driver.find_elements(By.ID, 'login'):
        _rule34video_browser_logged_in = True
        return True

    email = _get_secret('RULE34VIDEO_EMAIL').strip()
    password = _get_secret('RULE34VIDEO_PASSWORD').strip()
    if not email or not password:
        return False

    try:
        wait = WebDriverWait(driver, 10)

        # The "Log in" link lives in a hidden popup (#rd-hd-login) that the
        # header account icon opens; open it first so the link becomes clickable.
        # Older layouts had the link directly in the header, so this is optional.
        try:
            acct_btn = driver.find_element(By.CSS_SELECTOR, 'button[data-rd-account]')
            driver.execute_script('arguments[0].click()', acct_btn)
            time.sleep(0.5)
        except WebDriverException:
            pass

        login_btn = wait.until(EC.element_to_be_clickable((By.ID, 'login')))
        driver.execute_script('arguments[0].click()', login_btn)
        time.sleep(1)

        user_field = wait.until(EC.visibility_of_element_located((By.ID, 'login_username')))
        user_field.click()
        time.sleep(0.3)
        user_field.clear()
        for char in email:
            user_field.send_keys(char)
            time.sleep(0.05)

        pw_field = driver.find_element(By.ID, 'login_pass')
        pw_field.click()
        time.sleep(0.3)
        for char in password:
            pw_field.send_keys(char)
            time.sleep(0.05)

        time.sleep(0.3)
        login_form = pw_field.find_element(By.XPATH, './ancestor::form')
        # The site has used both <input type=submit> and <button type=submit>.
        submit = login_form.find_element(
            By.XPATH, './/button[@type="submit"] | .//input[@type="submit"]')
        driver.execute_script('arguments[0].click()', submit)

        # Form submits via AJAX and updates the header in place — wait for the
        # anonymous "Login" button to disappear rather than a page navigation.
        try:
            WebDriverWait(driver, 10).until(lambda d: not d.find_elements(By.ID, 'login'))
        except WebDriverException:
            pass

        if driver.find_elements(By.ID, 'login'):
            print('  [rule34video.com] login failed — check RULE34VIDEO_EMAIL/RULE34VIDEO_PASSWORD')
            return False

        print('  [rule34video.com] browser login successful')
        _rule34video_browser_logged_in = True
        return True
    except Exception as e:
        print(f'  [rule34video.com] browser login failed: {e}')
        return False


def _rule34video_link_resolution(link) -> int:
    """Height of a rule34video quality link, from its file name (…/123_720p.mp4, …/123_360.mp4).

    Not from the whole href: every link's download_filename query repeats the video title, which
    usually contains '1080p', and the access token is random text that can contain any digits."""
    path = urlparse(link.get_attribute('href') or '').path
    m = re.search(r'_(\d{3,4})p?\.mp4', path)
    if m:
        return int(m.group(1))
    return _parse_resolution(link.text or '')


def download_rule34video(driver, url: str, download_dir: str) -> bool:
    """Navigate to a rule34video.com video page and download the highest quality.

    Some videos are hidden behind a login. If RULE34VIDEO_EMAIL/RULE34VIDEO_PASSWORD
    are configured, log in first so those are reachable too; otherwise a video
    that turns out to be gated is reported as such instead of a bare failure.
    """
    _rule34video_browser_login(driver)
    driver.get(url)

    try:
        time.sleep(1)

        # rule34video.com hides quality links behind a download button.
        # Use JS to click it so the DOM reveals the links without the browser
        # treating it as a real click and starting its own download.
        # The quality links (a.tag_item_download) are already in the DOM inside a hidden
        # "Download" sheet, so only open it when they aren't there -- and never click one
        # of the links themselves, which would start a browser download.
        mp4_xpath = '//a[contains(@href,".mp4")]'
        mp4_links = driver.find_elements(By.XPATH, mp4_xpath)
        if not mp4_links:
            download_btns = driver.find_elements(By.XPATH, (
                '//button[@data-sheet="download"] | '
                '//button[contains(@class,"download") or '
                'contains(translate(normalize-space(.),"DOWNLOAD","download"),"download")]'
            ))
            if download_btns:
                driver.execute_script('arguments[0].click()', download_btns[0])
                time.sleep(1)
                mp4_links = driver.find_elements(By.XPATH, mp4_xpath)
        if not mp4_links:
            if driver.find_elements(By.ID, 'login'):
                print('  [rule34video.com] no mp4 links found — this video may be hidden behind a '
                      'login; set RULE34VIDEO_EMAIL and RULE34VIDEO_PASSWORD via '
                      '`scripts/setup_config.py --credentials`')
            else:
                print('  [rule34video.com] no mp4 links found')
            return False

        best, resolution = _pick_best(mp4_links, _rule34video_link_resolution)
        video_url = best.get_attribute('href')
        if not video_url:
            print('  [rule34video.com] best link has no href')
            return False

        print(f'  [rule34video.com] fetching {resolution}p...')
        return _direct_fetch(video_url, download_dir, '_r34v_temp',
                             _browser_session_headers(driver, video_url, 'https://rule34video.com/'))

    except Exception as e:
        print(f'  [rule34video.com] handler error: {e}')

    return False


# ---------------------------------------------------------------------------
# the-joi-database.com / joi.moe handlers
# ---------------------------------------------------------------------------

_joidb_browser_logged_in: bool = False


def _joidb_dismiss_age_gate(driver) -> None:
    """Dismiss the-joi-database.com's 18+ modal if it's showing (confirmed
    live 2026-09-26: a Bootstrap modal whose "Yes" button calls the page's
    own onclick="_yesModalAdult()" -- no button ID/class specific enough to
    target directly, but invoking that JS function itself sidesteps the
    modal's overlay intercepting a synthetic click on whatever's under it,
    which is what broke login before this existed). Safe to call
    unconditionally: a no-op if the modal isn't showing or the function
    isn't defined on this page.
    """
    try:
        driver.execute_script('if (typeof _yesModalAdult === "function") { _yesModalAdult(); }')
        time.sleep(0.5)
    except WebDriverException:
        pass


def _joidb_browser_login(driver) -> bool:
    """Log into the-joi-database.com via its /login form. Returns True if successful.

    Unlike rule34video.com's best-effort login, every video and funscript here
    is Patreon-gated (an account with a linked Patreon subscription is
    required for all of it, not just some) -- so download_the_joi_database
    treats a failed login as a hard failure rather than trying anonymously.
    """
    global _joidb_browser_logged_in
    if _joidb_browser_logged_in:
        return True

    username = _get_secret('JOIDB_USERNAME').strip()
    password = _get_secret('JOIDB_PASSWORD').strip()
    if not username or not password:
        print('  [the-joi-database.com] no credentials — set JOIDB_USERNAME and JOIDB_PASSWORD via '
              '`scripts/setup_config.py --credentials`')
        return False

    driver.get('https://www.the-joi-database.com/login')
    time.sleep(2)
    _joidb_dismiss_age_gate(driver)

    try:
        wait = WebDriverWait(driver, 10)

        pw_field = wait.until(EC.presence_of_element_located((By.XPATH, '//input[@type="password"]')))
        user_field = driver.find_element(By.XPATH,
            '//input[@type="text" or @type="email" or contains(@name,"user") or contains(@name,"email")]'
        )
        user_field.click()
        time.sleep(0.3)
        user_field.clear()
        for char in username:
            user_field.send_keys(char)
            time.sleep(0.05)

        pw_field.click()
        time.sleep(0.3)
        for char in password:
            pw_field.send_keys(char)
            time.sleep(0.05)

        time.sleep(0.3)
        try:
            login_form = pw_field.find_element(By.XPATH, './ancestor::form')
            submit = login_form.find_element(By.XPATH, './/button[@type="submit"] | .//input[@type="submit"]')
        except WebDriverException:
            submit = driver.find_element(By.XPATH,
                '//button[contains(translate(normalize-space(.),"LOGIN","login"),"login")]')
        driver.execute_script('arguments[0].click()', submit)

        try:
            WebDriverWait(driver, 10).until(lambda d: 'login' not in d.current_url)
        except WebDriverException:
            pass

        if 'login' in driver.current_url:
            print('  [the-joi-database.com] login failed — check JOIDB_USERNAME/JOIDB_PASSWORD')
            return False

        print('  [the-joi-database.com] browser login successful')
        _joidb_browser_logged_in = True
        return True
    except Exception as e:
        print(f'  [the-joi-database.com] browser login failed: {e}')
        return False


# the-joi-database.com's video "Download" button runs an in-page HLS-to-mp4
# transcode (fetches every .ts segment, then an in-browser ffmpeg.wasm build)
# before the browser download itself ever starts -- for a long video that's
# well over the default _wait_for_download_to_start timeout (60s), so the
# handler would give up and report failure while the page kept working in
# the background. There's no in-page progress indicator to poll here (unlike
# joi.moe's percentage button, see _wait_for_joimoe_download), so this is
# just a much longer flat ceiling rather than a stall-based wait.
_JOIDB_DOWNLOAD_START_TIMEOUT = 1200


def download_the_joi_database(driver, url: str, download_dir: str) -> bool:
    """Navigate to a the-joi-database.com page and trigger its download.

    /watch/<id> pages are the streaming player -- every post that links one
    also links a matching /file/<id> page that does the actual download, so a
    /watch/ link is a deliberate no-op here rather than a scrape attempt
    against the player itself. /file/<id> pages serve both videos and
    funscripts behind the same "click Download" shape, so both are handled by
    finding and clicking whatever download control the page has and letting
    the browser's own (already-authenticated) download land in download_dir --
    the caller's wait_for_download() picks it up from there, same as every
    other handler.
    """
    global _last_download_skipped
    if not _joidb_browser_login(driver):
        print('  [the-joi-database.com] cannot continue without a working login')
        return False

    if '/watch/' in urlparse(url).path:
        print('  [the-joi-database.com] stream-only page — skipping '
              '(the matching /file/ link in the same post does the actual download)')
        _last_download_skipped = True
        return False

    driver.get(url)
    try:
        time.sleep(1.5)
        _joidb_dismiss_age_gate(driver)

        candidates = driver.find_elements(By.XPATH,
            '//a[contains(@href,".funscript") or contains(@href,".mp4") or '
            'contains(@href,".zip") or contains(@href,".rar")]'
        )
        if not candidates:
            candidates = driver.find_elements(By.XPATH,
                '//button[contains(translate(normalize-space(.),"DOWNLOAD","download"),"download")]'
            )
        if not candidates:
            candidates = [
                el for el in driver.find_elements(By.XPATH,
                    '//a[contains(translate(normalize-space(.),"DOWNLOAD","download"),"download")]')
                if (el.get_attribute('href') or '').rstrip('/').rsplit('/', 1)[-1]
                not in ('downloads', 'videos', '')
            ]

        if not candidates:
            if 'patreon subscription' in driver.page_source.lower():
                print('  [the-joi-database.com] still shows the login wall — check JOIDB_USERNAME/'
                      'JOIDB_PASSWORD and that the account has a linked Patreon subscription')
            else:
                print('  [the-joi-database.com] no download link/button found on the page')
            return False

        print('  [the-joi-database.com] triggering download...')
        before_files = set(os.listdir(download_dir))
        driver.execute_script('arguments[0].click()', candidates[0])
        # For a video, the click kicks off an in-page HLS-to-mp4 transcode
        # (see _JOIDB_DOWNLOAD_START_TIMEOUT) -- the browser download itself
        # doesn't start until that finishes, so this wait needs real slack.
        # A funscript's small zip has no such step and lands almost
        # immediately, well inside the same ceiling.
        if not _wait_for_download_to_start(download_dir, before_files, timeout=_JOIDB_DOWNLOAD_START_TIMEOUT):
            print('  [the-joi-database.com] clicked but no download appears to have started')
            return False
        return True

    except Exception as e:
        print(f'  [the-joi-database.com] handler error: {e}')

    return False


_joimoe_browser_logged_in: bool = False


def _joimoe_browser_login(driver) -> bool:
    """Log into joi.moe via a header 'Login' button that opens a modal
    (unlike the-joi-database.com, joi.moe has no dedicated /login page).
    Returns True if successful.

    joi.moe mirrors the-joi-database.com's videos/funscripts and is preferred
    over it (see _prefer_joimoe_mirror) when both are linked in the same post,
    so -- like JDB -- login here is required, not best-effort.
    """
    global _joimoe_browser_logged_in
    if _joimoe_browser_logged_in:
        return True

    email = _get_secret('JOIMOE_EMAIL').strip()
    password = _get_secret('JOIMOE_PASSWORD').strip()
    if not email or not password:
        print('  [joi.moe] no credentials — set JOIMOE_EMAIL and JOIMOE_PASSWORD via '
              '`scripts/setup_config.py --credentials`')
        return False

    driver.get('https://joi.moe/')
    time.sleep(2)

    try:
        wait = WebDriverWait(driver, 10)

        # Open the login modal via the header login/sign-in button.
        login_btn = wait.until(EC.element_to_be_clickable((By.XPATH,
            '//a[contains(translate(normalize-space(.),"LOGIN","login"),"login") or '
            'contains(translate(normalize-space(.),"SIGN IN","sign in"),"sign in")] | '
            '//button[contains(translate(normalize-space(.),"LOGIN","login"),"login") or '
            'contains(translate(normalize-space(.),"SIGN IN","sign in"),"sign in")] | '
            '//*[@href="#login"]'
        )))
        driver.execute_script('arguments[0].click()', login_btn)
        time.sleep(1)

        # The modal is a Radix dialog (class "auth-modal") with plain
        # name="email"/name="password" fields -- scope to it so this can't
        # accidentally hit some other email/password input on the page.
        modal = wait.until(EC.visibility_of_element_located(
            (By.XPATH, '//div[@role="dialog" and contains(@class,"auth-modal")]')
        ))
        email_field = modal.find_element(By.XPATH, './/input[@name="email"]')
        pw_field = modal.find_element(By.XPATH, './/input[@name="password"]')

        email_field.click()
        time.sleep(0.3)
        email_field.clear()
        for char in email:
            email_field.send_keys(char)
            time.sleep(0.05)

        pw_field.click()
        time.sleep(0.3)
        for char in password:
            pw_field.send_keys(char)
            time.sleep(0.05)

        time.sleep(0.3)
        submit = modal.find_element(By.XPATH, './/button[@type="submit"]')
        driver.execute_script('arguments[0].click()', submit)

        # Success: the modal closes (Radix sets data-state="closed" then
        # removes it), or a profile/account/logout element shows up in the
        # header.
        def _logged_in(d):
            if not d.find_elements(By.XPATH,
                    '//div[@role="dialog" and contains(@class,"auth-modal")][@data-state="open"]'):
                return True
            return bool(d.find_elements(By.XPATH,
                '//*[contains(@class,"profile") or contains(@class,"account") or '
                'contains(@href,"/logout") or contains(@href,"/profile")]'
            ))

        try:
            WebDriverWait(driver, 10).until(_logged_in)
        except WebDriverException:
            pass

        if not _logged_in(driver):
            print('  [joi.moe] login failed — check JOIMOE_EMAIL/JOIMOE_PASSWORD')
            return False

        print('  [joi.moe] browser login successful')
        _joimoe_browser_logged_in = True
        return True
    except Exception as e:
        print(f'  [joi.moe] browser login failed: {e}')
        return False


def _joimoe_page_title(driver) -> str | None:
    """Best-effort real video title from a joi.moe page.

    Prefers a prominent <h1> heading -- an SPA's <title> tag is often just
    the generic site name ("joi.moe - The #1 Site for Hentai JOI") rather
    than anything page-specific -- falling back to driver.title if no
    suitable heading is found.
    """
    try:
        for h1 in driver.find_elements(By.TAG_NAME, 'h1'):
            text = (h1.get_attribute('textContent') or '').strip()
            if text and 'joi.moe' not in text.lower():
                return text
    except WebDriverException:
        pass
    return driver.title


def _finalize_joimoe_video_download(driver, download_dir: str, before_files: set[str]) -> bool:
    """Wait for a started joi.moe video download to finish, then rename it
    from joi.moe's URL-slug filename to the page's real title.

    The slug (e.g. "big-sis-ruins-your-no-cum-challenge-...-ally-kirser-...")
    does carry distinguishing detail (character name included), but the real
    title reads far better -- same reasoning as hanime1.me's title-based
    naming (_HANIME_TITLE_SUFFIX_RE). Renames to a temp-prefixed placeholder
    and sets _last_fetch_original_name so the caller's own save step (which
    only trusts that override for a *_temp-named file, not one that already
    looks like a real name) picks up the title instead of the slug.
    """
    global _last_fetch_original_name
    completed = wait_for_download(download_dir, before_files, timeout=300)
    if not completed:
        return False

    title = _joimoe_page_title(driver)
    if title:
        ext = os.path.splitext(completed)[1]
        temp_path = os.path.join(download_dir, f'_joimoe_temp{ext}')
        try:
            os.rename(completed, temp_path)
            _last_fetch_original_name = _page_title_override(title)
        except OSError as e:
            print(f'  [joi.moe] could not apply the real title, keeping the slug name: {e}')
    return True


def _joimoe_download_page(driver, url: str, download_dir: str) -> bool:
    """Navigate to a joi.moe page (already logged in) and trigger its download.

    Unlike the-joi-database.com, joi.moe has no separate stream-only page --
    /video/<slug> pages ("Stream and Download on JOI.moe") serve the video
    download directly, and /file/<slug> pages serve funscripts -- so both
    path shapes are handled the same way here: find and click whatever
    download control the page has and let the browser's own (already
    authenticated) download land in download_dir, same as
    download_the_joi_database. Only a /video/ download gets renamed to the
    page's real title afterward (see _finalize_joimoe_video_download) --
    funscript filenames from /file/ pages aren't a video title at all.
    """
    driver.get(url)
    try:
        time.sleep(1.5)

        candidates = driver.find_elements(By.XPATH,
            '//a[contains(@href,".funscript") or contains(@href,".mp4") or '
            'contains(@href,".zip") or contains(@href,".rar")]'
        )
        if not candidates:
            candidates = driver.find_elements(By.XPATH,
                '//button[contains(translate(normalize-space(.),"DOWNLOAD","download"),"download")]'
            )
        if not candidates:
            candidates = [
                el for el in driver.find_elements(By.XPATH,
                    '//a[contains(translate(normalize-space(.),"DOWNLOAD","download"),"download")]')
                if (el.get_attribute('href') or '').rstrip('/').rsplit('/', 1)[-1]
                not in ('videos', '')
            ]

        if not candidates:
            if 'patreon' in driver.page_source.lower() and 'login' in driver.current_url:
                print('  [joi.moe] still shows the login wall — check JOIMOE_EMAIL/JOIMOE_PASSWORD '
                      'and that the account has a linked Patreon subscription')
            else:
                print('  [joi.moe] no download link/button found on the page')
            return False

        print('  [joi.moe] triggering download...')
        before_files = set(os.listdir(download_dir))
        driver.execute_script('arguments[0].click()', candidates[0])
        if not _wait_for_joimoe_download(driver, download_dir, before_files):
            print('  [joi.moe] clicked but no download appears to have started')
            return False

        if '/video/' in urlparse(url).path:
            return _finalize_joimoe_video_download(driver, download_dir, before_files)
        return True

    except Exception as e:
        print(f'  [joi.moe] handler error: {e}')

    return False


def _joimoe_linked_video_urls(driver) -> list[str]:
    """Scrape the "Linked videos" section of the current (already-loaded)
    joi.moe page for /video/ links.

    A funscript archive has a script for each video listed there -- even one
    that technically belongs to a different post (confirmed live: a
    SpiritJOI funscript pack can cover an earlier post's video too, one its
    own post text never mentions) -- so every one of them needs to actually
    land in this same folder for check_funscripts.py's duration-based
    reverse-matching to have anything to pair those scripts against at all.
    """
    hrefs = []
    for a in driver.find_elements(By.XPATH, '//a[contains(@href,"/video/")]'):
        href = a.get_attribute('href')
        if href and href not in hrefs:
            hrefs.append(href)
    return hrefs


def _ensure_joimoe_linked_videos(driver, download_dir: str, linked_video_urls: list[str]) -> None:
    """After a funscript download, make sure at least as many videos are
    sitting in *download_dir* as the page's own "Linked videos" section
    listed -- fetch whichever still seem to be missing.

    Best-effort and non-fatal: a failure here never fails the funscript
    download itself. This can't tell which *specific* linked video is
    missing (downloaded video filenames use the real title now, not the
    URL slug -- see _finalize_joimoe_video_download -- so they can't be
    matched back to a /video/ URL by name), so it just tries every linked
    URL once the count looks short; _save_downloaded's own content-hash
    dedup discards any that turn out to already be present, so attempting
    one that's technically already there is wasted bandwidth, not a bug.
    """
    if not linked_video_urls:
        return
    existing = sum(1 for f in os.listdir(download_dir) if _is_video_filename(f))
    if existing >= len(linked_video_urls):
        return
    print(f'  [joi.moe] this funscript archive covers {len(linked_video_urls)} video(s), '
          f'only {existing} already in this folder — fetching the rest...')
    for video_url in linked_video_urls:
        try:
            _joimoe_download_page(driver, video_url, download_dir)
        except Exception as e:
            print(f'  [joi.moe] could not fetch linked video {video_url}: {e}')


def download_joi_moe(driver, url: str, download_dir: str) -> bool:
    """Log into joi.moe (if needed), download *url*, and -- for a funscript
    /file/ page specifically -- also make sure every video its archive
    covers ends up in this same folder (see _ensure_joimoe_linked_videos).
    """
    if not _joimoe_browser_login(driver):
        print('  [joi.moe] cannot continue without a working login')
        return False

    is_funscript_page = '/file/' in urlparse(url).path
    ok = _joimoe_download_page(driver, url, download_dir)
    if ok and is_funscript_page:
        linked_videos = _joimoe_linked_video_urls(driver)
        _ensure_joimoe_linked_videos(driver, download_dir, linked_videos)
    return ok


def _pixeldrain_allow_anonymous() -> bool:
    """Whether PIXELDRAIN_ALLOW_ANONYMOUS opts into pixeldrain's free/anonymous tier.

    Deliberately opt-in, not a silent fallback: anonymous pixeldrain access is
    capped at roughly 6GB/day — a real limit, not just a degraded-quality
    tier — so falling back to it automatically on every key failure could
    burn through that budget without the user ever deciding to use it.
    """
    return os.getenv('PIXELDRAIN_ALLOW_ANONYMOUS', 'false').strip().lower() in ('true', '1', 'yes')


# This run's resolution of a dead pixeldrain key, decided at most once (not
# once per link — a dead key affects every pixeldrain link in the run).
# None = not yet hit a 401 this run (or a key isn't configured at all).
# 'retry' = a replacement key was entered and saved; use it normally.
# 'anonymous' = no replacement given, but PIXELDRAIN_ALLOW_ANONYMOUS is set.
# 'skip' = no replacement given and anonymous isn't opted into.
_pixeldrain_401_resolution: str | None = None


def _resolve_pixeldrain_401() -> str:
    """First 401 in a run with a configured key: ask for a replacement key interactively
    rather than silently falling back to anonymous. Cached for the rest of the run —
    this project's pixeldrain code never logs the account out itself, so a 401 means the
    key was invalidated outside this tool (regenerated/revoked on the pixeldrain account,
    or hit whatever undocumented expiration policy pixeldrain applies), and re-asking per
    link would just repeat the same dead-end.
    """
    global _pixeldrain_401_resolution
    if _pixeldrain_401_resolution is not None:
        return _pixeldrain_401_resolution

    print('  [pixeldrain.com] your PIXELDRAIN_API_KEY appears to be invalid, revoked, or expired '
          '(pixeldrain rejected it with 401).')
    new_key = input('  [pixeldrain.com] enter a replacement API key now, or press Enter to skip: ').strip()
    if new_key:
        try:
            import keyring
            keyring.set_password(_KEYRING_SERVICE, 'PIXELDRAIN_API_KEY', new_key)
            print('  [pixeldrain.com] key saved — retrying with it.')
            _pixeldrain_401_resolution = 'retry'
        except Exception as e:
            print(f'  [pixeldrain.com] could not save the key ({e}) — skipping pixeldrain downloads for this run.')
            _pixeldrain_401_resolution = 'skip'
    elif _pixeldrain_allow_anonymous():
        print("  [pixeldrain.com] PIXELDRAIN_ALLOW_ANONYMOUS is set — falling back to anonymous access "
              "(pixeldrain's ~6GB/day anonymous limit applies) for the rest of this run.")
        _pixeldrain_401_resolution = 'anonymous'
    else:
        print('  [pixeldrain.com] skipping pixeldrain downloads for the rest of this run. Run '
              '`scripts/setup_config.py --credentials` to update the key, or set '
              'PIXELDRAIN_ALLOW_ANONYMOUS=true in .env to allow the free/anonymous fallback instead '
              "(subject to pixeldrain's ~6GB/day anonymous limit).")
        _pixeldrain_401_resolution = 'skip'
    return _pixeldrain_401_resolution


def _pixeldrain_headers(anonymous: bool = False) -> dict[str, str]:
    """Build request headers for the pixeldrain API, adding auth if a key is configured.

    *anonymous* forces no Authorization header even if a key is configured.
    """
    headers: dict[str, str] = {'Referer': 'https://pixeldrain.com/'}
    api_key = '' if anonymous else _get_secret('PIXELDRAIN_API_KEY').strip()
    if api_key:
        token = base64.b64encode(f':{api_key}'.encode()).decode()
        headers['Authorization'] = f'Basic {token}'
    return headers


def _pixeldrain_initial_headers(context: str) -> dict[str, str] | None:
    """Headers for the first attempt of a pixeldrain request, or None if the request
    should be skipped outright (no key configured and anonymous access isn't opted into).
    """
    if _get_secret('PIXELDRAIN_API_KEY').strip():
        return _pixeldrain_headers()
    if _pixeldrain_allow_anonymous():
        return _pixeldrain_headers(anonymous=True)
    print(f'  [pixeldrain.com] {context}: no API key configured and PIXELDRAIN_ALLOW_ANONYMOUS is not set '
          '— skipping. Run `scripts/setup_config.py --credentials` to configure one or the other.')
    return None


def _pixeldrain_retry_headers() -> dict[str, str] | None:
    """Headers to retry a 401 with, or None to give up — see _resolve_pixeldrain_401()."""
    resolution = _resolve_pixeldrain_401()
    if resolution == 'retry':
        return _pixeldrain_headers()
    if resolution == 'anonymous':
        return _pixeldrain_headers(anonymous=True)
    return None


def _expand_pixeldrain_list(url: str) -> list[str]:
    """
    If *url* is a pixeldrain list page (/l/<id>), fetch the list API and return
    individual single-file URLs (/u/<file_id>) for every item in the list.
    For single-file URLs (/u/<id>), return [url] unchanged.
    """
    path_parts = urlparse(url).path.strip('/').split('/')
    if not path_parts or path_parts[0] != 'l' or len(path_parts) < 2:
        return [url]

    list_id = path_parts[1]
    api_url = f'https://pixeldrain.com/api/list/{list_id}'

    def _fetch(headers: dict[str, str]) -> list[str]:
        req = urllib.request.Request(api_url, headers=headers)
        with net_stats.urlopen(req) as resp:
            data = json.loads(resp.read())
        files = data.get('files', [])
        if not files:
            print(f'  [pixeldrain.com] list {list_id} is empty')
            return [url]
        expanded = [f'https://pixeldrain.com/u/{f["id"]}' for f in files if f.get('id')]
        print(f'  [pixeldrain.com] list {list_id} expanded to {len(expanded)} file(s)')
        return expanded

    headers = _pixeldrain_initial_headers(f'list {list_id}')
    if headers is None:
        return [url]
    try:
        return _fetch(headers)
    except urllib.error.HTTPError as e:
        if e.code != 401 or 'Authorization' not in headers:
            print(f'  [pixeldrain.com] could not expand list {list_id}: {e}')
            return [url]
        retry_headers = _pixeldrain_retry_headers()
        if retry_headers is None:
            return [url]
        try:
            return _fetch(retry_headers)
        except Exception as e2:
            print(f'  [pixeldrain.com] could not expand list {list_id}: {e2}')
            return [url]
    except Exception as e:
        print(f'  [pixeldrain.com] could not expand list {list_id}: {e}')
        return [url]


def _pixeldrain_api_url(url: str) -> tuple[str, str]:
    """Map a pixeldrain page URL to its API URL, returning (api_url, label).

    Two URL shapes route here (same domain, different sharing feature):
      /u/<id>        single-file share -> /api/file/<id>
      /d/<id>/<path> filesystem share  -> /api/filesystem/<id>/<path>
                       (path can be nested, e.g. /d/xyz/subfolder/movie.mp4 —
                       confirmed live: pixeldrain resolves this API shape
                       directly to the raw file, byte-identical to the web
                       page, no separate metadata lookup needed)
    The path is kept exactly as given (still percent-encoded) rather than
    parsed/rejoined, since urlparse().path never decodes it in the first
    place and re-encoding risks mismatching what pixeldrain expects.
    """
    path = urlparse(url).path.strip('/')
    parts = path.split('/', 1)
    if parts[0] == 'd' and len(parts) > 1:
        api_url = f'https://pixeldrain.com/api/filesystem/{parts[1]}'
    else:
        file_id = path.rstrip('/').split('/')[-1]
        api_url = f'https://pixeldrain.com/api/file/{file_id}'
    label = api_url.rsplit('/', 1)[-1] or api_url
    return api_url, label


def _pixeldrain_filesystem_stat(fs_path: str) -> dict | None:
    """GET /api/filesystem/<path>?stat — directory/file metadata, or None on failure."""
    try:
        req = urllib.request.Request(
            f'https://pixeldrain.com/api/filesystem/{fs_path}?stat',
            headers={'Referer': 'https://pixeldrain.com/'},
        )
        with net_stats.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except Exception:
        return None


def _pixeldrain_filesystem_funscript_gate(api_url: str, download_dir: str) -> str | None:
    """For a pixeldrain filesystem-share video, decide whether it's worth downloading at
    all. Returns a human-readable skip reason if it should be skipped (no funscript
    found for it, locally or in its pixeldrain directory) — this project exists to match
    funscripts to video, and a filesystem share can hold many sibling files at once
    (unlike a plain /u/<id> link), so it's worth checking before spending bandwidth on
    what might be a large video with nothing to match it to. Returns None if the
    download should proceed. A matching remote funscript is downloaded here (small,
    cheap) rather than just noted, so the download that follows has something to pair
    with even when the post folder didn't already have one.
    """
    # Bare .funscript is the common case, but this creator (confirmed: Pize) often
    # ships the funscript bundled inside an archive instead (e.g. "(Soothing).rar",
    # "(Moderate) [alt2].rar" alongside the video) — treat those as "already have
    # one" too rather than false-negative into skipping a video that's actually fine.
    _funscript_exts = ('.funscript', '.rar', '.zip', '.7z')
    if any(f.lower().endswith(_funscript_exts) for f in os.listdir(download_dir)):
        return None  # already have a funscript (or an archive likely containing one) — proceed

    # 'https://pixeldrain.com/api/filesystem/<id>/<dir>/<file>' -> '<id>/<dir>/<file>'
    fs_path = api_url.removeprefix('https://pixeldrain.com/api/filesystem/')
    parent_path, sep, filename = fs_path.rpartition('/')
    if not sep:
        return None  # file sits at the share root, nothing to list against — don't block it

    target_stem = Path(unquote(filename)).stem
    data = _pixeldrain_filesystem_stat(parent_path)
    if data is None:
        return None  # couldn't check — don't block the download over an API hiccup

    for child in data.get('children', []):
        name = child.get('name', '')
        if child.get('type') != 'file' or not name.lower().endswith('.funscript'):
            continue
        if Path(name).stem != target_stem:
            continue
        child_url = "https://pixeldrain.com/api/filesystem/" + child.get('path', '').lstrip('/')
        print(f'  [pixeldrain.com] found a matching funscript in the share ({name}) — fetching it too...')
        try:
            req = urllib.request.Request(child_url, headers={'Referer': 'https://pixeldrain.com/'})
            with net_stats.urlopen(req, timeout=30) as resp:
                content = resp.read()
            dest = os.path.join(download_dir, name)
            if not os.path.exists(dest):
                with open(dest, 'wb') as f:
                    f.write(content)
        except Exception as e:
            print(f'  [pixeldrain.com] could not fetch the matching funscript: {e}')
        return None  # proceed with the video regardless of whether the funscript fetch worked

    display_name = Path(unquote(filename)).name
    return (f'no .funscript found for "{display_name}" — locally or in its pixeldrain directory — '
            'skipping to avoid downloading a video with nothing to match it to')


def download_pixeldrain(_driver, url: str, download_dir: str, funscript_gate: bool = True) -> bool:
    """Download a pixeldrain.com file directly via its public API (no browser needed).

    *funscript_gate*: for /d/ filesystem-share videos, skip ones with no matching funscript (see
    _pixeldrain_filesystem_funscript_gate). Callers that deliberately want everything in a share (the archive
    sync) pass False."""
    video_url, label = _pixeldrain_api_url(url)

    if funscript_gate and '/api/filesystem/' in video_url:
        skip_reason = _pixeldrain_filesystem_funscript_gate(video_url, download_dir)
        if skip_reason:
            print(f'  [pixeldrain.com] {skip_reason}')
            global _last_download_skipped
            _last_download_skipped = True
            return False

    headers = _pixeldrain_initial_headers(label)
    if headers is None:
        return False
    try:
        print(f'  [pixeldrain.com] fetching {label}...')
        return _direct_fetch(video_url, download_dir, '_pixeldrain_temp', headers)
    except urllib.error.HTTPError as e:
        if e.code != 401 or 'Authorization' not in headers:
            print(f'  [pixeldrain.com] handler error: {e}')
            _note_failure(link_probe.classify_api_error('pixeldrain', e.code, _http_error_value(e, 'value')))
            return False
        retry_headers = _pixeldrain_retry_headers()
        if retry_headers is None:
            return False
        try:
            print(f'  [pixeldrain.com] fetching {label} (retry)...')
            return _direct_fetch(video_url, download_dir, '_pixeldrain_temp', retry_headers)
        except Exception as e2:
            print(f'  [pixeldrain.com] handler error: {e2}')
            return False
    except Exception as e:
        print(f'  [pixeldrain.com] handler error: {e}')
        return False

    return False


_hanimetv_browser_logged_in: bool = False


def _hanimetv_browser_login(driver) -> bool:
    """Log into hanime.tv through its /login page. Returns True if signed in afterwards.

    The download links are only reachable while signed in. The saved browser profile (browser_session) keeps the
    session between runs: the header's SIGN IN link (a[href="/login"]) only exists for anonymous visitors, so
    without it there is nothing to type. The form guards its Sign In button with a Cloudflare Turnstile widget
    and keeps it disabled until that solves, so the click waits for the button to enable; in headless mode the
    widget may never solve -- the message then says to try windowed mode.
    """
    global _hanimetv_browser_logged_in
    if _hanimetv_browser_logged_in:
        return True

    driver.get('https://hanime.tv/')
    time.sleep(2)
    if not driver.find_elements(By.CSS_SELECTOR, 'a[href="/login"]'):
        _hanimetv_browser_logged_in = True
        return True

    email = _get_secret('HANIMETV_EMAIL').strip()
    password = _get_secret('HANIMETV_PASSWORD').strip()
    if not email or not password:
        return False

    try:
        driver.get('https://hanime.tv/login')
        wait = WebDriverWait(driver, 15)

        # Typed key by key: the form is a client-side island, so it only sees real input events.
        email_field = wait.until(EC.visibility_of_element_located((By.ID, 'Email')))
        email_field.click()
        time.sleep(0.3)
        email_field.clear()
        for char in email:
            email_field.send_keys(char)
            time.sleep(0.05)

        pw_field = driver.find_element(By.ID, 'Password')
        pw_field.click()
        time.sleep(0.3)
        for char in password:
            pw_field.send_keys(char)
            time.sleep(0.05)

        submit = driver.find_element(By.CSS_SELECTOR, 'form button[type="submit"]')
        try:
            WebDriverWait(driver, 60).until(lambda d: submit.is_enabled())
        except WebDriverException:
            print('  [hanime.tv] Sign In button never enabled -- the Cloudflare check did not solve '
                  '(try BROWSER_HEADLESS=false)')
            return False
        time.sleep(0.5)
        driver.execute_script('arguments[0].click()', submit)

        try:
            WebDriverWait(driver, 20).until(lambda d: '/login' not in urlparse(d.current_url).path)
        except WebDriverException:
            pass

        if '/login' in urlparse(driver.current_url).path:
            print('  [hanime.tv] login failed -- check HANIMETV_EMAIL/HANIMETV_PASSWORD')
            return False

        print('  [hanime.tv] browser login successful')
        _hanimetv_browser_logged_in = True
        return True
    except Exception as e:
        print(f'  [hanime.tv] browser login failed: {e}')
        return False


def download_hanimetv(driver, url: str, download_dir: str) -> bool:
    """Navigate to a hanime.tv watch page and download via its pixeldrain-backed quality links.

    The download links need a signed-in account: log in first (HANIMETV_EMAIL/HANIMETV_PASSWORD, see
    setup_config.py --credentials), and say so plainly when that is what is missing.
    """
    if not _hanimetv_browser_login(driver):
        print('  [hanime.tv] downloads need a login -- set HANIMETV_EMAIL/HANIMETV_PASSWORD with '
              'scripts/setup_config.py --credentials')
        return False
    driver.get(url)

    try:
        time.sleep(1)

        # Step 1: click the top-level DOWNLOAD button to open the quality selection page.
        download_btn = driver.find_element(
            By.XPATH,
            '//span[contains(@class,"hvpabb-text") and '
            'contains(normalize-space(.),"DOWNLOAD")]'
        )
        original_handles = set(driver.window_handles)
        download_btn.click()
        time.sleep(1)

        # Switch to the new tab if one was opened.
        _switch_to_new_tab(driver, original_handles)

        # Step 2: click "Get Download Links" to reveal the quality buttons.
        get_links_btn = driver.find_element(
            By.XPATH,
            '//div[contains(@class,"btn__content") and '
            'contains(normalize-space(.),"Get Download Links")]'
        )
        driver.execute_script('arguments[0].click()', get_links_btn)
        time.sleep(1)

        # Step 3: collect quality anchor elements inside content__dls__btn containers.
        # Each <a> wraps a button whose text is the resolution label (e.g. "720p").
        links = driver.find_elements(
            By.XPATH,
            '//div[contains(@class,"content__dls__btn")]//a[@href]'
        )
        if not links:
            print('  [hanime.tv] no quality download links found')
            return False

        best, resolution = _pick_best(
            links,
            lambda el: _parse_resolution(el.text or ''),
        )
        pixeldrain_url = best.get_attribute('href')
        if not pixeldrain_url:
            print('  [hanime.tv] best quality link has no href')
            return False

        # Close the quality-selection tab before the (potentially long) fetch.
        extra_handles = set(driver.window_handles) - original_handles
        if extra_handles:
            driver.close()
            driver.switch_to.window(driver.window_handles[0])

        print(f'  [hanime.tv] fetching {resolution}p via pixeldrain...')
        # The quality links point to pixeldrain, so reuse the pixeldrain handler.
        return download_pixeldrain(driver, pixeldrain_url, download_dir)

    except Exception as e:
        print(f'  [hanime.tv] handler error: {e}')

    return False


# ---------------------------------------------------------------------------
# iwara.tv handler
# ---------------------------------------------------------------------------

# Cached Bearer token — obtained once per session on first iwara.tv download.
# iwara.ai is the same web app and the same backend as iwara.tv (one account, one API at api.iwara.tv): the page's
# script tells the API which site it is on with an `X-Site: <hostname>` header. So a link on either host is handled by
# the same code, with the site taken from the link itself. yt-dlp's iwara extractor only knows iwara.tv.
def _iwara_site(url: str) -> str:
    """The site a link lives on, as the web app names it: 'www.iwara.tv' or 'www.iwara.ai'."""
    host = (urlparse(url).hostname or '').lower().removeprefix('www.')
    return 'www.iwara.ai' if host.endswith('iwara.ai') else 'www.iwara.tv'


def _iwara_site_headers(site: str) -> dict[str, str]:
    headers = {'Origin': f'https://{site}', 'Referer': f'https://{site}/'}
    if not site.endswith('iwara.tv'):
        headers['X-Site'] = site
    return headers


_iwara_tokens: dict[str, str] = {}      # site -> Bearer token (one login per site, the same credentials)

# Whether the browser session has already completed the iwara.tv login flow.
_iwara_browser_logged_in: set[str] = set()   # sites the browser profile is signed in to


# iwara.tv's "Warning: Content may contain nudity and/or other adult themes" overlay, shown over the page on a first
# visit (or after the saved profile is reset). Its two buttons are "I am over 18" and "Go back"; only the first is ever
# wanted, so it is matched by its own text inside the overlay, never by a loose guess.
_IWARA_ADULT_GATE_BUTTON = (
    '//div[contains(@class, "adultWarning")]//button[contains(translate(normalize-space(.), '
    '"ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"), "over 18")]')


def _iwara_dismiss_adult_gate(driver, timeout: float = 3.0) -> bool:
    """Click "I am over 18" if iwara's adult-content gate is showing. Returns True when it was there and is now gone.

    The gate is drawn by the page's script a moment after load, so it is waited for briefly; a page without one
    costs `timeout` seconds. Clicked through JavaScript so an overlay can never intercept the click."""
    deadline = time.time() + timeout
    buttons = []
    while time.time() < deadline:
        try:
            buttons = driver.find_elements(By.XPATH, _IWARA_ADULT_GATE_BUTTON)
        except WebDriverException:
            return False
        if buttons:
            break
        time.sleep(0.25)
    if not buttons:
        return False
    try:
        driver.execute_script('arguments[0].click()', buttons[0])
    except WebDriverException:
        return False
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            if not driver.find_elements(By.XPATH, _IWARA_ADULT_GATE_BUTTON):
                print('  [iwara] confirmed "I am over 18"')
                return True
        except WebDriverException:
            return False
        time.sleep(0.25)
    print('  [iwara] clicked "I am over 18" but the warning is still showing')
    return False


def _iwara_browser_login(driver, site: str = 'www.iwara.tv') -> bool:
    """Log into iwara.tv (or iwara.ai, same account) via the browser UI. Returns True if successful."""
    if site in _iwara_browser_logged_in:
        return True

    email    = _get_secret('IWARA_EMAIL').strip()
    password = _get_secret('IWARA_PASSWORD').strip()
    if not email or not password:
        print('  [iwara] no credentials — set IWARA_EMAIL and IWARA_PASSWORD via `scripts/setup_config.py --credentials` (menu sc)')
        return False

    for attempt in range(3):
        driver.get(f'https://{site}/login')
        time.sleep(2)

        page_src = driver.page_source.lower()
        if 'too many requests' in page_src or '429' in driver.title:
            wait = [1, 5, 10][attempt]
            print(f'  [iwara] rate-limited on login page — waiting {wait}s before retry {attempt + 1}/3...')
            time.sleep(wait)
            continue
        break
    else:
        print('  [iwara] login page rate-limited after 3 attempts')
        return False

    _iwara_dismiss_adult_gate(driver)

    try:
        wait = WebDriverWait(driver, 10)

        email_field = wait.until(EC.presence_of_element_located(
            (By.XPATH, '//input[@type="email" or @name="email" or @autocomplete="email"]')
        ))
        email_field.click()
        time.sleep(0.3)
        email_field.clear()
        for char in email:
            email_field.send_keys(char)
            time.sleep(0.05)

        pw_field = driver.find_element(By.XPATH, '//input[@type="password"]')
        pw_field.click()
        time.sleep(0.3)
        for char in password:
            pw_field.send_keys(char)
            time.sleep(0.05)

        time.sleep(0.5)
        # Find the submit button scoped to the login form so we don't
        # accidentally click a navbar/search form's submit button instead.
        try:
            login_form = pw_field.find_element(By.XPATH, './ancestor::form')
            submit = login_form.find_element(By.XPATH, './/button[@type="submit"]')
        except WebDriverException:
            # Fallback: pick the last submit button (search is usually first)
            submits = driver.find_elements(By.XPATH, '//button[@type="submit"]')
            submit = submits[-1] if submits else driver.find_element(By.XPATH, '//button[@type="submit"]')
        for submit_attempt in range(3):
            driver.execute_script('arguments[0].click()', submit)

            # Wait up to 10 s for the URL to change away from the login page.
            try:
                WebDriverWait(driver, 10).until(
                    lambda _: 'login' not in driver.current_url
                )
            except WebDriverException:
                pass

            # If still on the login page, check for a rate-limit response.
            if 'login' in driver.current_url:
                page_src = driver.page_source.lower()
                if 'too many requests' in page_src or '429' in page_src:
                    wait = [1, 5, 10][submit_attempt]
                    print(f'  [iwara] rate-limited after submit — waiting {wait}s before retry {submit_attempt + 1}/3...')
                    time.sleep(wait)
                    continue
                # Not a rate-limit — just failed.
                print(f'  [iwara] login did not redirect — still on: {driver.current_url}')
                print(f'  [iwara] page title: {driver.title!r}')
                return False
            break
        else:
            print('  [iwara] login submit rate-limited after 3 attempts')
            return False

        print('  [iwara] browser login successful')

        _iwara_browser_logged_in.add(site)
        return True
    except Exception as e:
        print(f'  [iwara] browser login failed: {e}')
        return False


def _download_iwara_browser(driver, url: str, download_dir: str) -> bool:
    """Use the browser to scrape download links when the API/yt-dlp paths fail."""
    site = _iwara_site(url)
    if not _iwara_browser_login(driver, site):
        return False

    time.sleep(2)  # Let session establish before navigating.
    driver.get(url)
    time.sleep(5)
    _iwara_dismiss_adult_gate(driver)
    print(f'  [iwara] navigated to video — current URL: {driver.current_url}')

    # If the SPA redirected us away from the video path (e.g. to home/search),
    # navigate again — the session cookie is usually fully set by now.
    video_path = urlparse(url).path
    if urlparse(driver.current_url).path != video_path:
        print('  [iwara] unexpected redirect, retrying navigation...')
        driver.get(url)
        time.sleep(5)
        _iwara_dismiss_adult_gate(driver)
        print(f'  [iwara] current URL after retry: {driver.current_url}')

    # If the React app shows an error page on first load, a refresh usually fixes it.
    if 'error' in driver.title.lower():
        print(f'  [iwara] got error page ({driver.title!r}), refreshing...')
        driver.refresh()
        time.sleep(5)
        _iwara_dismiss_adult_gate(driver)

    print(f'  [iwara] page title after load: {driver.title!r}')

    # Collect all CDN download/view links rendered by the React app.
    links = driver.find_elements(By.XPATH,
        '//a[contains(@href,".iwara.tv/download") or contains(@href,".iwara.tv/view") or '
        'contains(@href,".iwara.ai/download") or contains(@href,".iwara.ai/view")]'
    )

    if not links:
        # Print all hrefs to help diagnose the correct selector.
        all_hrefs = [el.get_attribute('href') for el in driver.find_elements(By.XPATH, '//a[@href]')]
        print('  [iwara] no CDN links found — all hrefs on page:')
        for _href in all_hrefs:
            print(f'    {_href}')
        return False

    max_res = _get_max_resolution()

    def _res_from_href(href: str) -> int:
        href_lower = href.lower()
        if 'preview' in href_lower:
            return 0
        for _kw in ('source',):
            if _kw in href_lower:
                return 9999
        # filename pattern: ..._1080.mp4, ..._540.mp4, ..._360.mp4
        m = re.search(r'_(\d+)\.mp4', href_lower)
        if m:
            return int(m.group(1))
        return 1

    scored = [(el, _res_from_href(el.get_attribute('href') or '')) for el in links]
    scored.sort(key=lambda x: x[1], reverse=True)

    # If source is available and every transcode is below max_res, prefer source —
    # a lower-resolution transcode is not better than the original.
    best_transcode = max((r for _, r in scored if r not in (0, 9999)), default=0)
    source_items = [(el, r) for el, r in scored if r == 9999]
    if source_items and best_transcode < max_res:
        chosen_el, chosen_res = source_items[0]
    else:
        chosen_el, chosen_res = scored[0]
        for el, res in scored:
            if res <= max_res:
                chosen_el, chosen_res = el, res
                break

    download_url = chosen_el.get_attribute('href') or ''
    if download_url.startswith('//'):
        download_url = 'https:' + download_url

    label = f'{chosen_res}p' if chosen_res not in (0, 9999) else ('source' if chosen_res == 9999 else 'preview')
    print(f'  [iwara] browser found {label}: {download_url}')

    cdn_headers: dict[str, str] = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Referer': f'https://{site}/',
    }
    return _direct_fetch(download_url, download_dir, '_iwara_temp', cdn_headers)


def _iwara_login(site: str = 'www.iwara.tv') -> str | None:
    """POST credentials to the iwara API (as *site*) and return a Bearer token, or None."""
    email = _get_secret('IWARA_EMAIL').strip()
    password = _get_secret('IWARA_PASSWORD').strip()
    if not email or not password:
        return None
    data = json.dumps({'email': email, 'password': password}).encode()
    req = urllib.request.Request(
        'https://api.iwara.tv/user/login',
        data=data,
        headers={
            'Content-Type': 'application/json',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
            **_iwara_site_headers(site),
        },
        method='POST',
    )
    for attempt in range(3):
        try:
            with net_stats.urlopen(req) as resp:
                result = json.loads(resp.read())
                return result.get('token')
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8', errors='replace')
            if e.code == 429:
                wait = [1, 5, 10][attempt]
                print(f'  [iwara] rate-limited (429) — waiting {wait}s before retry {attempt + 1}/3...')
                time.sleep(wait)
                continue
            print(f'  [iwara] login failed: HTTP {e.code} — {body}')
            return None
        except Exception as e:
            print(f'  [iwara] login failed: {e}')
            return None
    print('  [iwara] login failed after 3 attempts (rate limited)')
    return None


def _download_iwara_api(_driver, url: str, download_dir: str) -> bool:
    """Download from iwara.tv via the hand-rolled REST API client (fallback tier 2).

    Requires IWARA_EMAIL / IWARA_PASSWORD in .env. Relies on a reverse-engineered
    X-Version secret that iwara has changed before — see download_iwara for why
    yt-dlp's native extractor is tried first.
    """
    site = _iwara_site(url)

    try:
        # URL format: https://www.iwara.tv/video/{id}/{optional-slug}  (same on iwara.ai)
        path_parts = urlparse(url).path.strip('/').split('/')
        if len(path_parts) < 2 or path_parts[0] != 'video':
            print('  [iwara] unrecognised URL — expected /video/{id}/...')
            return False
        video_id = path_parts[1]

        # Authenticate once per session.
        if site not in _iwara_tokens:
            token = _iwara_login(site)
            if token is None:
                print('  [iwara] login failed — set IWARA_EMAIL and IWARA_PASSWORD in .env')
                return False
            _iwara_tokens[site] = token

        api_headers: dict[str, str] = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
            **_iwara_site_headers(site),
            'Authorization': f'Bearer {_iwara_tokens[site]}',
        }

        # Fetch video metadata.
        try:
            meta_req = urllib.request.Request(
                f'https://api.iwara.tv/video/{video_id}',
                headers=api_headers,
            )
            with net_stats.urlopen(meta_req) as resp:
                video_meta = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8', errors='replace')
            if e.code == 401:
                print('  [iwara] 401 Unauthorized — credentials may be wrong.')
                print('  Re-run `scripts/setup_config.py --credentials` (menu sc) to update them.')
            elif e.code == 403:
                print('  [iwara] 403 Forbidden — token rejected.')
                print('  Re-run `scripts/setup_config.py --credentials` (menu sc) to update your credentials.')
            elif e.code == 404:
                print('  [iwara] 404 — video not found or account lacks access.')
            else:
                print(f'  [iwara] HTTP {e.code} fetching video metadata: {body}')
            return False

        # fileUrl is an API endpoint that returns a JSON array of quality options.
        # file    is the raw upload metadata (height, size, etc.).
        file_list_url = video_meta.get('fileUrl') or ''
        if not file_list_url:
            print(f'  [iwara] no fileUrl in metadata — keys: {list(video_meta.keys())}')
            return False

        cdn_headers: dict[str, str] = {
            'User-Agent': api_headers['User-Agent'],
            'Referer': f'https://{site}/',
        }

        # The file-list endpoint validates requests via an X-Version header:
        # SHA-1 of "{last_path_segment}_{expires}_{secret}".
        # Secret changed with yt-dlp PR #16014 (June 2026).
        _IWARA_SECRET = 'mSvL05GfEmeEmsEYfGCnVpEjYgTJraJN'
        fl_parsed = urlparse(file_list_url)
        fl_qs = parse_qs(fl_parsed.query)
        fl_path_id = fl_parsed.path.rstrip('/').split('/')[-1]
        fl_expires = (fl_qs.get('expires') or [''])[0]
        x_version = hashlib.sha1(
            f'{fl_path_id}_{fl_expires}_{_IWARA_SECRET}'.encode()
        ).hexdigest()

        fl_headers = {**api_headers, 'X-Version': x_version}

        # Fetch the quality list — requires Authorization + X-Version.
        try:
            fl_req = urllib.request.Request(file_list_url, headers=fl_headers)
            with net_stats.urlopen(fl_req) as resp:
                content_type = resp.headers.get('Content-Type', '')
                raw = resp.read()
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8', errors='replace')
            print(f'  [iwara] HTTP {e.code} fetching quality list: {body}')
            return False

        try:
            files: list[dict] = json.loads(raw)
        except json.JSONDecodeError:
            print(f'  [iwara] quality list response is not JSON ({content_type}): {raw[:200]!r}')
            return False

        if not isinstance(files, list) or not files:
            print(f'  [iwara] unexpected quality list: {files!r}')
            return False

        available = [f.get('name') for f in files]
        print(f'  [iwara] available qualities: {available}')

        # Pick the best quality within MAX_RESOLUTION.
        # Names are e.g. "preview", "360", "540", "720", "1080", "Source".
        max_res = int(os.getenv('MAX_RESOLUTION', '1080'))

        def _iwara_res(entry: dict) -> int:
            name = (entry.get('name') or '').lower()
            if name == 'source':
                return 9999
            if name == 'preview':
                return 0
            digits = ''.join(c for c in name if c.isdigit())
            return int(digits) if digits else 0

        files_sorted = sorted(files, key=_iwara_res, reverse=True)

        # If source is available and every transcode is below max_res, prefer source —
        # a lower-resolution transcode is not better than the original.
        best_transcode = max((_iwara_res(f) for f in files_sorted if _iwara_res(f) not in (0, 9999)), default=0)
        source_entries = [f for f in files_sorted if _iwara_res(f) == 9999]
        if source_entries and best_transcode < max_res:
            chosen = source_entries[0]
        else:
            chosen = files_sorted[0]
            for candidate in files_sorted:
                if _iwara_res(candidate) <= max_res:
                    chosen = candidate
                    break

        src = chosen.get('src') or {}
        # Prefer view URL — some CDNs serve the file on view and metadata on download.
        download_url = src.get('view') or src.get('download') or ''
        if not download_url:
            print(f'  [iwara] no URL in chosen quality: {chosen}')
            return False

        # URLs are protocol-relative (//host/path) — prepend https:.
        if download_url.startswith('//'):
            download_url = 'https:' + download_url

        res_label = chosen.get('name', '?')
        print(f'  [iwara] downloading {res_label}...')

        return _direct_fetch(download_url, download_dir, '_iwara_temp', cdn_headers)

    except Exception as e:
        print(f'  [iwara] handler error: {e}')

    return False


def _iwara_ytdlp_auth_args() -> list[str]:
    """Return --username/--password args for yt-dlp if IWARA credentials are set."""
    email = _get_secret('IWARA_EMAIL').strip()
    password = _get_secret('IWARA_PASSWORD').strip()
    if email and password:
        return ['--username', email, '--password', password]
    return []


def _iwara_ytdlp_metadata(ytdlp_prefix: list[str], url: str, auth_args: list[str]) -> dict | None:
    """Return yt-dlp's full -j metadata dict for *url* (formats, title, ...), or None
    on failure. One call covers both the format list and the real video title --
    no separate request needed for either."""
    cmd = [*ytdlp_prefix, *auth_args, '--no-warnings', '--no-playlist', '-j', url]
    try:
        result = external_log.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return None
        return json.loads(result.stdout)
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError):
        return None


def _choose_iwara_format_id(formats: list[dict], max_res: int) -> str | None:
    """Pick the best yt-dlp format id for iwara, honoring MAX_RESOLUTION.

    yt-dlp reports the true original as format id 'Source' with height=None (no
    size metadata) alongside numbered transcodes (360, 540, 720, ...) that do
    report height. Mirrors _download_iwara_api's policy: prefer Source only when
    every known transcode is still below the cap, otherwise take the highest
    transcode within the cap. 'preview' is a thumbnail-quality teaser, never a
    real candidate.
    """
    candidates = [f for f in formats if f.get('format_id') and f.get('format_id') != 'preview']
    if not candidates:
        return None

    known = {f['format_id']: f['height'] for f in candidates if f.get('height')}
    source_ids = [f['format_id'] for f in candidates if not f.get('height')]
    best_known = max(known.values(), default=0)

    if source_ids and best_known < max_res:
        return source_ids[0]
    eligible = {fid: h for fid, h in known.items() if h <= max_res}
    if eligible:
        return max(eligible, key=eligible.get)
    if known:
        return min(known, key=known.get)
    return source_ids[0] if source_ids else candidates[0]['format_id']


def _ytdlp_name_from_metadata(metadata: dict | None) -> str | None:
    """A real title from yt-dlp's -j metadata, or -- when 'title' is missing
    or empty, which does happen -- a still-unique fallback built from the
    video's own id/display_id. Either beats the alternative: every one of
    these callers otherwise writes the exact same literal placeholder stem
    regardless of the video's real identity, so two different videos in the
    same folder silently collide and get disambiguated as '[alt2]'/'[alt3]'
    (see project memory project_ytdlp_alt_collision) even though a real name
    was findable, or at least a name that wouldn't collide with the next one.
    None only when yt-dlp's metadata gave us nothing at all to go on.
    """
    if not metadata:
        return None
    title = metadata.get('title')
    if title:
        return title
    vid = metadata.get('id') or metadata.get('display_id')
    return f'video_{vid}' if vid else None


def _download_iwara_ytdlp(url: str, download_dir: str) -> bool:
    """Download an iwara.tv video via yt-dlp's native extractor (fallback tier 1).

    yt-dlp added proper iwara support in the 2026.06.09 release; before that its
    iwara extractor was broken, which is why this project carries the hand-rolled
    API client in _download_iwara_api. yt-dlp has no format filter that
    understands iwara's unsized 'Source' format, so the format list is fetched
    separately and scored with the same policy as the API handler.

    yt-dlp always writes the fixed '_iwara_ytdlp_temp' stem regardless of the
    real title (-o's %(title)s isn't used, since the chosen format id has to be
    picked from the metadata first anyway) -- so on success this sets
    _last_fetch_original_name from that same metadata's 'title' field, the same
    way _direct_fetch does for the other iwara tiers. Without it, this being
    the primary tier now (yt-dlp fixed upstream, see project memory) meant
    every iwara download fell back to saving under the literal temp name.
    """
    global _last_fetch_original_name
    ytdlp_prefix = _ytdlp_cmd()
    if ytdlp_prefix is None:
        return False

    auth_args = _iwara_ytdlp_auth_args()
    metadata = _iwara_ytdlp_metadata(ytdlp_prefix, url, auth_args)
    formats = (metadata or {}).get('formats') or []
    if not formats:
        print('  [iwara/yt-dlp] could not list formats')
        return False

    max_res = _get_max_resolution()
    format_id = _choose_iwara_format_id(formats, max_res)
    if not format_id:
        print('  [iwara/yt-dlp] no usable format found')
        return False

    print(f'  [iwara/yt-dlp] downloading format {format_id}...')
    output_tmpl = os.path.join(download_dir, '_iwara_ytdlp_temp.%(ext)s')
    cmd = [
        *ytdlp_prefix, *auth_args,
        '--no-playlist', '--no-write-subs', '--no-write-auto-subs', '--no-keep-fragments',
        '-f', format_id, '-o', output_tmpl, url,
    ]
    try:
        result = _run_ytdlp_download(cmd, url)
        if result.returncode != 0:
            return False
        name = _ytdlp_name_from_metadata(metadata)
        if name:
            _last_fetch_original_name = _page_title_override(name)
        return True
    except subprocess.TimeoutExpired:
        print('  [iwara/yt-dlp] timed out after 1 hour')
    except Exception as e:
        print(f'  [iwara/yt-dlp] error: {e}')
    return False


def download_iwara(driver, url: str, download_dir: str) -> bool:
    """Download from iwara.tv or iwara.ai (same account and backend), trying progressively more fragile fallbacks.

    1. yt-dlp's native extractor — actively maintained upstream, fixed for iwara
       in yt-dlp 2026.06.09 (make sure yt-dlp is kept up to date).
    2. The hand-rolled REST API client — kept in case yt-dlp's extractor breaks
       again or trips on a specific video.
    3. Browser automation — last resort if iwara changes its API/auth flow in a
       way neither of the above can follow.
    """
    if _iwara_site(url).endswith('iwara.tv'):
        if _download_iwara_ytdlp(url, download_dir):
            return True
        print('  [iwara] yt-dlp path failed — falling back to API client...')
    else:
        # yt-dlp's iwara extractor only matches iwara.tv links (its API calls carry no X-Site), so it cannot do these.
        print('  [iwara] yt-dlp has no extractor for this site — using the API client...')
    if _download_iwara_api(driver, url, download_dir):
        return True
    print('  [iwara] API client failed — falling back to browser automation...')
    return _download_iwara_browser(driver, url, download_dir)


# ---------------------------------------------------------------------------
# spankbang.com handler
# ---------------------------------------------------------------------------

_spankbang_logged_in: bool = False


def _spankbang_normalize_url(url: str) -> str:
    """Replace any regional subdomain (ru., fr., de., …) with the main domain."""
    parsed = urlparse(url)
    netloc = parsed.netloc
    if netloc != 'spankbang.com' and netloc.endswith('.spankbang.com'):
        netloc = 'spankbang.com'
    return parsed._replace(netloc=netloc).geturl()


def _spankbang_dismiss_age_gate(driver) -> None:
    """Dismiss the SpankBang age-gate modal if it is visible.

    Calls the page's own accept_warning_modal() JS function, then waits for
    the modal to disappear before returning.
    """
    try:
        WebDriverWait(driver, 6).until(
            EC.visibility_of_element_located((By.ID, 'age-check'))
        )
    except TimeoutException:
        return  # modal did not appear
    try:
        driver.execute_script('accept_warning_modal()')
    except WebDriverException:
        try:
            btn = driver.find_element(By.ID, 'age-check-yes')
            driver.execute_script('arguments[0].click()', btn)
        except WebDriverException:
            return
    # Wait for the modal to actually disappear before continuing.
    try:
        WebDriverWait(driver, 5).until(
            EC.invisibility_of_element_located((By.ID, 'age-check'))
        )
    except TimeoutException:
        pass


def _spankbang_login(driver) -> bool:
    """Log into spankbang.com via the modal overlay. Returns True if successful."""
    global _spankbang_logged_in
    if _spankbang_logged_in:
        return True

    username = _get_secret('SPANKBANG_USERNAME').strip()
    password = _get_secret('SPANKBANG_PASSWORD').strip()
    if not username or not password:
        print('  [spankbang.com] no credentials — set SPANKBANG_USERNAME and SPANKBANG_PASSWORD via `scripts/setup_config.py --credentials` (menu sc)')
        return False

    driver.get('https://spankbang.com/')
    time.sleep(2)
    _spankbang_dismiss_age_gate(driver)

    try:
        wait = WebDriverWait(driver, 10)

        # Open the login modal via the header login button.
        # Real button has class "bt_signin auth …", not "login".
        login_btn = wait.until(EC.element_to_be_clickable(
            (By.XPATH, '//a[contains(@class,"bt_signin")] | '
                       '//*[@data-remodal-target="auth"] | '
                       '//*[@href="#auth"]')
        ))
        driver.execute_script('arguments[0].click()', login_btn)
        time.sleep(1)

        # The modal may open on the signup tab. If log_username isn't visible yet,
        # look for the "Already have an account? Login" link and click it.
        try:
            wait.until(EC.visibility_of_element_located((By.ID, 'log_username')))
        except TimeoutException:
            switch = driver.find_elements(By.XPATH, '//a[contains(@onclick,"show_auth") and contains(@onclick,"login")]')
            if switch:
                driver.execute_script('arguments[0].click()', switch[0])
            time.sleep(1)

        # Wait for the modal form fields to be visible
        user_field = wait.until(EC.visibility_of_element_located((By.ID, 'log_username')))
        user_field.click()
        time.sleep(0.2)
        user_field.clear()
        for char in username:
            user_field.send_keys(char)
            time.sleep(0.05)

        pw_field = driver.find_element(By.ID, 'log_password')
        pw_field.click()
        time.sleep(0.2)
        for char in password:
            pw_field.send_keys(char)
            time.sleep(0.05)

        time.sleep(0.3)
        login_form = driver.find_element(By.ID, 'auth_login_form')
        submit = login_form.find_element(By.XPATH, './/button[@type="submit"]')
        driver.execute_script('arguments[0].click()', submit)

        # Success: modal closes (auth-remodal loses visibility) or a profile element appears
        def _logged_in(_driver):
            _modal = _driver.find_elements(By.ID, 'auth-remodal')
            if _modal and _modal[0].value_of_css_property('visibility') == 'hidden':
                return True
            if _driver.find_elements(By.XPATH, '//*[contains(@class,"user-nav") or contains(@class,"profile-btn") or contains(@href,"/users/")]'):
                return True
            return False

        try:
            WebDriverWait(driver, 10).until(_logged_in)
        except WebDriverException:
            pass

        # Verify via profile/user elements — more reliable than modal CSS state.
        if not driver.find_elements(By.XPATH,
                '//*[contains(@class,"user-nav") or contains(@class,"profile-btn")'
                ' or contains(@href,"/users/")]'):
            print('  [spankbang.com] login failed — no user elements found')
            return False

        print('  [spankbang.com] login successful')
        _spankbang_logged_in = True
        return True

    except Exception as e:
        print(f'  [spankbang.com] login error: {e}')
        return False


# Maps player quality-menu button id → (resolution int, modal button class)
_SB_QUALITY_MAP = {
    '4k':    (2160, 'b_4k'),
    '2160p': (2160, 'b_4k'),
    '1080p': (1080, 'b_1080p'),
    '720p':  (720,  'b_720p'),
    '480p':  (480,  'b_480p'),
    '320p':  (320,  'b_320p'),
    '240p':  (240,  'b_240p'),
}


def _spankbang_pick_quality(driver) -> tuple[str, int]:
    """Read available resolutions from the player quality menu and return
    (modal_button_class, resolution) for the best quality within MAX_RESOLUTION.
    Returns ('', 0) if the quality menu is not found.
    """
    max_res = _get_max_resolution()
    items = driver.find_elements(By.CSS_SELECTOR, '#quality-menu button.quality-item[id]')
    available = []
    for el in items:
        qid = (el.get_attribute('id') or '').strip().lower()
        if qid in _SB_QUALITY_MAP:
            res, modal_cls = _SB_QUALITY_MAP[qid]
            available.append((res, modal_cls))

    if not available:
        return '', 0

    eligible = [(r, c) for r, c in available if r <= max_res]
    if eligible:
        res, cls = max(eligible, key=lambda x: x[0])
    else:
        res, cls = min(available, key=lambda x: x[0])
    return cls, res


def download_spankbang(driver, url: str, download_dir: str) -> bool:
    """Download a spankbang.com video.

    Reads the signed CDN URL directly from the player's video element and
    substitutes the target resolution — no login or download modal required.
    Regional subdomains are normalised to spankbang.com automatically.
    """
    url = _spankbang_normalize_url(url)

    driver.get(url)
    time.sleep(2)
    _spankbang_dismiss_age_gate(driver)

    try:
        # Wait for the video element to receive its signed CDN src.
        for _ in range(20):
            els = driver.find_elements(By.CSS_SELECTOR, 'video.vjs-tech[src*="sb-cd.com"]')
            if els and els[0].get_attribute('src'):
                break
            time.sleep(0.5)
        else:
            print('  [spankbang.com] video src not found')
            return False

        base_src = els[0].get_attribute('src')  # e.g. .../15513831-720p.mp4?secure=...

        # Wait for the player quality menu to populate (also async).
        for _ in range(20):
            items = driver.find_elements(By.CSS_SELECTOR, '#quality-menu button.quality-item[id]')
            if any((el.get_attribute('id') or '') not in ('', 'auto') for el in items):
                break
            time.sleep(0.5)

        target_cls, resolution = _spankbang_pick_quality(driver)
        if not target_cls:
            # Quality menu empty — fall back to whatever the player loaded.
            print('  [spankbang.com] quality menu not found, using player default')
            video_url = base_src
        else:
            # The resolution suffix in the CDN URL matches the quality-menu button id
            # (e.g. "1080p", "720p", "4k"). Strip the "b_" prefix to get it.
            res_suffix = target_cls[2:]  # b_1080p → 1080p, b_4k → 4k
            video_url = re.sub(r'-([\d]+p|4k)\.mp4', f'-{res_suffix}.mp4', base_src)

        print(f'  [spankbang.com] fetching {resolution}p...')
        return _direct_fetch(video_url, download_dir, '_spankbang_temp',
                             {'Referer': 'https://spankbang.com/'})

    except Exception as e:
        print(f'  [spankbang.com] handler error: {e}')

    return False


# ---------------------------------------------------------------------------
# Yandex Disk handler
# ---------------------------------------------------------------------------

def download_yandex_disk(_driver, url: str, download_dir: str) -> bool:
    """Download a public Yandex Disk file via the public resources API (no browser needed).

    Works for both disk.yandex.com and disk.yandex.ru share links.
    The API accepts the full share URL as the public_key parameter and returns
    a pre-signed direct download URL.
    """
    try:
        api_url = (
            'https://cloud-api.yandex.net/v1/disk/public/resources/download'
            f'?public_key={quote(url, safe="")}'
        )
        req = urllib.request.Request(api_url, headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        })
        with net_stats.urlopen(req) as resp:
            data = json.loads(resp.read())

        download_url = data.get('href')
        if not download_url:
            print(f'  [disk.yandex] API returned no href: {data}')
            return False

        print('  [disk.yandex] fetching...')
        return _direct_fetch(download_url, download_dir, '_yandex_temp',
                             {'Referer': 'https://disk.yandex.com/'})

    except urllib.error.HTTPError as e:
        fetch_diagnostics.log_fetch_failure(api_url, {'User-Agent': 'Mozilla/5.0 ...'}, e, 'API')
        hint = ' (Yandex-side server error -- likely an outage, retry later)' if e.code >= 500 else ''
        print(f'  [disk.yandex] HTTP {e.code}{hint}')
        if (e.geturl() or '').startswith('https://cloud-api.yandex.net'):   # the API's answer, not the file download's
            _note_failure(link_probe.classify_api_error('yandex', e.code, _http_error_value(e, 'error')))
        else:
            _note_failure(link_probe.Verdict(f'yandex_download_http_{e.code}', e.code, False))
    except Exception as e:
        print(f'  [disk.yandex] handler error: {type(e).__name__}: {e}')

    return False


# Password for a password-protected mega.nz link, keyed by the link URL itself.
# Populated in collect_tasks from the post text around each mega link (button
# label, or the description body as a fallback) and consumed by download_mega.
_mega_link_passwords: dict[str, str] = {}

# Matches a 'pw'/'pass'/'password' keyword (colon or equals optional) followed
# by a token with no embedded whitespace/comma/semicolon — e.g. matches
# 'PW:xxxx,click to download', 'Password: xxxx', 'pw=xxxx'. Keyword-anchored
# rather than tied to the exact 'PW:x,y' format so it survives the creator
# tweaking punctuation/wording later.
_MEGA_PASSWORD_RE = re.compile(r'(?:pw|pass(?:word)?)\s*[:=]\s*([^\s,;]+)', re.IGNORECASE)


def _extract_mega_password(text: str) -> str | None:
    """Best-effort extraction of a mega.nz link password from nearby post text."""
    if not text:
        return None
    m = _MEGA_PASSWORD_RE.search(text)
    return m.group(1).strip() if m else None


# Cache of Discord-fetched passwords, keyed by creator (the lowercased
# top-level scanned folder name — description.json carries no creator field
# of its own, and this codebase already treats "the folder you scan" as one
# creator, e.g. Pize/). Populated at most once per creator per run: the
# browser launch/login/scrape is comparatively expensive and the answer
# doesn't change between mega links from the same creator in a single run.
_discord_password_cache: dict[str, str | None] = {}

# Password-protected variant archives (see extract_variant_archives.py) --
# kept in sync with that script's own _ARCHIVE_EXTS.
_VARIANT_ARCHIVE_EXTS = ('.rar', '.zip', '.7z')


def _fetch_discord_password_cached(creator_key: str) -> str | None:
    """Look up *creator_key*'s latest Discord-posted password, once per run.

    Lazily imports discord_passwords — it imports this module in turn (to
    reuse _find_browser/_stripped_test_type_browser/_cached_chromedriver), so
    a top-level import here would be circular. Set
    DISCORD_PASSWORD_FALLBACK=false to skip this entirely, e.g. for an
    unattended batch run where popping a browser window for a first-time
    interactive Discord login isn't wanted.
    """
    if creator_key in _discord_password_cache:
        return _discord_password_cache[creator_key]

    if os.getenv('DISCORD_PASSWORD_FALLBACK', 'true').strip().lower() in ('false', '0', 'no'):
        _discord_password_cache[creator_key] = None
        return None

    try:
        import discord_history
        password = discord_history.latest_password(creator_key)
    except Exception as e:
        print(f'  [discord] password lookup failed for "{creator_key}": {e}')
        password = None
    _discord_password_cache[creator_key] = password
    return password


# Whether MEGAcmd is already logged in for this session.
_mega_logged_in: bool = False

# On Windows, suppress the MEGAcmd console popup unless MEGA_HIDE_WINDOW=false.
# CREATE_NO_WINDOW = 0x08000000; safe to pass on Windows, 0 = no effect elsewhere.
_MEGA_WIN_FLAGS: int = (
    0x08000000
    if sys.platform == 'win32' and os.getenv('MEGA_HIDE_WINDOW', 'true').strip().lower() not in ('false', '0', 'no')
    else 0
)

# Download timeout for mega-get in seconds. Default 30 minutes; override via MEGA_TIMEOUT_MINUTES.
_env_mega_timeout = os.getenv('MEGA_TIMEOUT_MINUTES', '').strip()
_MEGA_TIMEOUT: int = int(_env_mega_timeout) * 60 if _env_mega_timeout.isdigit() else 1800


def _mega_server_responding() -> bool:
    """Return True if the MEGAcmd server is responding to mega-whoami.

    Any exit code counts as responsive — the server runs but is not logged in
    returns non-zero, which is still proof the server is up.  Only a timeout
    or missing binary means the server is not ready.
    """
    mega_whoami = shutil.which('mega-whoami')
    if mega_whoami is None:
        return False
    try:
        subprocess.run([mega_whoami], capture_output=True, text=True, timeout=5, creationflags=_MEGA_WIN_FLAGS)
        return True   # completed = server is up, regardless of exit code
    except subprocess.TimeoutExpired:
        return False


def _mega_ensure_server() -> bool:
    """Start the MEGAcmd background server if needed and wait until it responds.

    Polls _mega_server_responding() every second for up to 30 seconds after
    launching the server so that mega-login always finds a ready server and
    its full timeout budget is spent on the actual login, not server startup.

    Returns True if the server is ready (or already was), False if it never
    became ready within the wait window.
    """
    if _mega_server_responding():
        return True  # already up

    mega_cmd_server = shutil.which('mega-cmd-server')
    if mega_cmd_server is None:
        # No server binary — individual commands will try to start it themselves.
        return True

    print('  [mega.nz] starting MEGAcmd server...')
    subprocess.Popen(
        [mega_cmd_server],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_MEGA_WIN_FLAGS,
    )

    deadline = time.time() + 30
    while time.time() < deadline:
        time.sleep(1)
        if _mega_server_responding():
            return True

    print('  [mega.nz] server did not become ready in time')
    return False


def _mega_is_logged_in() -> bool:
    """Return True if MEGAcmd already has an active session.

    Checks the combined stdout+stderr of mega-whoami for the word 'account'
    (present when logged in) and absence of 'not logged in'.  Exit code is
    not reliable across MEGAcmd versions so we read the output instead.
    """
    mega_whoami = shutil.which('mega-whoami')
    if mega_whoami is None:
        return False
    try:
        r = subprocess.run([mega_whoami], capture_output=True, text=True, timeout=10, creationflags=_MEGA_WIN_FLAGS)
        out = (r.stdout + r.stderr).lower()
        return 'not logged in' not in out and ('account' in out or '@' in out)
    except subprocess.TimeoutExpired:
        return False


def _mega_ensure_login() -> bool:
    """Log into MEGAcmd with keyring credentials if not already logged in.

    Ensures the MEGAcmd server is running first, then checks the current
    session by reading mega-whoami output (not just exit code).
    If no credentials are stored the function returns True so that
    public-link downloads can still proceed without an account.

    On any login failure the user is asked whether to retry with an MFA code.
    """
    global _mega_logged_in
    if _mega_logged_in:
        return True

    if not _mega_ensure_server():
        return False

    if _mega_is_logged_in():
        print('  [mega.nz] already logged in')
        _mega_logged_in = True
        return True

    email    = _get_secret('MEGA_EMAIL').strip()
    password = _get_secret('MEGA_PASSWORD').strip()

    if not email or not password:
        return True  # no credentials — proceed as anonymous (public links only)

    _mega_login_bin = shutil.which('mega-login')
    if _mega_login_bin is None:
        print('  [mega.nz] mega-login not found — cannot log in automatically')
        return True
    mega_login: str = _mega_login_bin  # definite str for closure capture

    def _run_login(extra_args: list[str]) -> 'subprocess.CompletedProcess[str] | None':
        try:
            return external_log.run(
                [mega_login, email, password] + extra_args, tool='mega-login',
                capture_output=True, text=True, timeout=15,
                creationflags=_MEGA_WIN_FLAGS,
            )
        except subprocess.TimeoutExpired:
            print('  [mega.nz] login timed out')
            return None

    print(f'  [mega.nz] logging in as {email}...')
    result = _run_login([])

    if result is None:
        return False

    # If the server reports a stuck/in-progress login state, wait and recheck.
    if result.returncode != 0:
        out = (result.stdout + result.stderr).lower()
        if 'not valid while login' in out or 'already' in out:
            print('  [mega.nz] server busy — waiting for previous login to settle...')
            time.sleep(5)
            if _mega_is_logged_in():
                print('  [mega.nz] already logged in')
                _mega_logged_in = True
                return True

        err = _safe((result.stderr or result.stdout).strip()) or '(no output)'
        print(f'  [mega.nz] login failed: {err}')
        code = input('  [mega.nz] Enter MFA code if required, or press Enter to abort: ').strip()
        if not code:
            return False
        result = _run_login([f'--auth-code={code}'])
        if result is None:
            return False
        if result.returncode != 0:
            err = _safe((result.stderr or result.stdout).strip()) or '(no output)'
            print(f'  [mega.nz] login failed: {err}')
            return False

    print('  [mega.nz] login successful')
    _mega_logged_in = True
    return True


def _mega_flatten_folders(download_dir: str, before: set[str]) -> None:
    """Move files from any new subdirectories created by mega-get into download_dir."""
    after = set(os.listdir(download_dir))
    new_dirs = [
        e for e in (after - before)
        if os.path.isdir(os.path.join(download_dir, e))
    ]
    for d in new_dirs:
        src_dir = os.path.join(download_dir, d)
        for root, _dirs, files in os.walk(src_dir):
            for fname in files:
                src = os.path.join(root, fname)
                dst = os.path.join(download_dir, fname)
                if not os.path.exists(dst):
                    shutil.move(src, dst)
                else:
                    print(f'  [mega.nz] skipping duplicate: {_safe(fname)}')
        shutil.rmtree(src_dir, ignore_errors=True)
        print(f'  [mega.nz] flattened folder: {_safe(d)}')


_MEGA_RATE_LIMIT_EXIT = 6
# A rate limit pauses every mega-get (foreground and worker) for a time that is searched for, not guessed: MEGA publishes
# no figure for how long exit 6 lasts (see mega_cooldown.py). MEGA_RETRY_MINUTES gives the climbing steps;
# MEGA_MAX_WAIT_MINUTES is how long the end of a run waits for retries before leaving the rest for a later run.
_mega_cooldown = mega_cooldown.Cooldown(mega_cooldown.levels_from_env(os.getenv('MEGA_RETRY_MINUTES')),
                                        store=mega_cooldown.AppDbStore(),
                                        say=lambda msg: print(f'  [mega.nz] {msg}', flush=True))
_MEGA_ATTEMPTS_PER_JOB = 8        # tries a deferred link gets in one run; every try is also a test of the pause
_MEGA_ANSWERED = (0, 8, 9, 16)    # exit codes where MEGA answered normally (a download, or a dead link): not limited
_env_mega_max_wait = os.getenv('MEGA_MAX_WAIT_MINUTES', '120').strip()
_MEGA_MAX_WAIT: int = int(float(_env_mega_max_wait) * 60) if _env_mega_max_wait.replace('.', '', 1).isdigit() else 7200


# Only one mega-get at a time, whoever starts it (the main loop or the retry worker): two sessions on the one MEGAcmd
# server at once is an easy way to provoke the very rate limit the cooldown is waiting out.
_mega_get_lock = threading.Lock()


def _iso_time(ts: float) -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(ts))

# The background worker (see _MegaWorker below) doesn't kill mega-get on a
# fixed overall duration - most of what used to eat the full _MEGA_TIMEOUT
# wait turned out to be a dead link (file removed for a ToS violation,
# account closed, ...) that mega-get just sits on producing nothing, not a
# genuinely large download that needed the extra time. Instead it polls
# whether the download directory is actually growing, and only gives up if
# there's been zero progress for _MEGA_STALL_POLLS consecutive checks - a
# real, still-progressing download (however large) is never cut off.
_MEGA_POLL_INTERVAL = 15    # seconds between progress checks
_MEGA_STALL_POLLS = 4       # consecutive no-progress polls (~60s) before giving up


def _mega_dir_size(download_dir: str) -> int:
    """Total size in bytes of every file currently in download_dir.

    Used only to detect *change* between polls, not as an absolute figure -
    pre-existing files (from other links already downloaded into the same
    post folder) just raise the baseline; what matters is whether the total
    is still climbing, which only happens while mega-get is actively
    writing to its own (partial or final) output file.
    """
    total = 0
    try:
        for entry in os.scandir(download_dir):
            if entry.is_file():
                try:
                    total += entry.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


_MEGA_TAKEDOWN_STREAK_LIMIT = 3     # taken-down answers in a row (nothing answered normally between) before they stop being believed
_mega_takedown_streak = 0


def _mega_exit6_status(url: str) -> str:
    """What exit 6 means for *url*: 'taken_down' / 'gone' (the link is dead for good: no pause, no retry) or anything
    else ('live', 'unknown', or a streak of takedown answers that looks like a real rate limit answering the question the
    same way) = a rate limit, as before. One metadata request to MEGA, only when mega-get just exited 6 (see
    mega_public.link_status for why exit 6 is ambiguous)."""
    global _mega_takedown_streak
    if _mega_takedown_streak >= _MEGA_TAKEDOWN_STREAK_LIMIT:
        return 'streak'
    status, code = mega_public.link_status(url)
    external_log.record('mega-api', 'verdict', code, target=url, note=f'link status after mega-get exit 6: {status}')
    if status in ('taken_down', 'gone'):
        _mega_takedown_streak += 1
    else:
        _mega_takedown_streak = 0
    return status


def _mega_answered_normally() -> None:
    global _mega_takedown_streak
    _mega_takedown_streak = 0


def _run_mega_get_polling(cmd: list[str], download_dir: str) -> subprocess.CompletedProcess:
    """Run mega-get with no fixed overall timeout, polling _mega_dir_size()
    every _MEGA_POLL_INTERVAL seconds instead. Only gives up — killing the
    process — after _MEGA_STALL_POLLS consecutive checks show no growth at
    all, which a dead link (removed file, closed account, ...) hits almost
    immediately since mega-get never writes a single byte for one; a
    genuinely large, still-downloading file just keeps resetting the count
    and is never cut off, however long it takes.

    Returns a CompletedProcess-alike. A stall is reported as returncode -1
    with an explanatory stderr message, distinguishable from any real
    mega-get exit code (including the rate-limit one).
    """
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        creationflags=_MEGA_WIN_FLAGS,
    )
    last_size = _mega_dir_size(download_dir)
    stalled = 0
    next_progress_check = time.time() + _MEGA_POLL_INTERVAL
    while True:
        # Waits for exit, but wakes up at least once a second so a real,
        # fast mega-get error/success is reported right away rather than
        # sitting unnoticed until the next progress check.
        try:
            proc.wait(timeout=max(0.0, min(1.0, next_progress_check - time.time())))
            stdout, stderr = proc.communicate()
            return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
        except subprocess.TimeoutExpired:
            pass
        if time.time() < next_progress_check:
            continue
        next_progress_check = time.time() + _MEGA_POLL_INTERVAL
        size = _mega_dir_size(download_dir)
        if size > last_size:
            last_size = size
            stalled = 0
            continue
        stalled += 1
        if stalled >= _MEGA_STALL_POLLS:
            proc.kill()
            stdout, stderr = proc.communicate()
            return subprocess.CompletedProcess(
                cmd, -1, stdout,
                f'no download progress for {_MEGA_STALL_POLLS * _MEGA_POLL_INTERVAL}s — '
                'likely a dead link (file removed, account closed, ...)',
            )


# ---------------------------------------------------------------------------
# Background worker for mega.nz rate-limited retries.
# Opens a separate terminal window so retries are visible without stalling
# the main download loop.
# ---------------------------------------------------------------------------

class _MegaWorker:
    """Runs mega-get retries on a daemon thread; results are read by the main thread."""

    _LOG_INTERVAL = 15  # seconds between countdown log lines

    def __init__(self):
        self._queue: queue.Queue = queue.Queue()
        self._results: queue.Queue = queue.Queue()
        self._log_path = os.path.join(tempfile.gettempdir(), 'patreon_dl_mega.log')
        self._thread = threading.Thread(target=self._run, daemon=True, name='mega-worker')
        self._term_proc: subprocess.Popen | None = None
        self._abort = threading.Event()
        self._current: dict | None = None     # the job being waited on or run right now

    def start(self) -> None:
        with open(self._log_path, 'w', encoding='utf-8') as f:
            f.write('=== mega.nz background worker ===\n')
        self._thread.start()
        self._open_window()

    def _open_window(self) -> None:
        tail_cmd = f'tail -f "{self._log_path}"'
        candidates = [
            ('gnome-terminal', ['gnome-terminal', '--', 'bash', '-c', tail_cmd]),
            ('konsole',        ['konsole', '-e', 'bash', '-c', tail_cmd]),
            ('xfce4-terminal', ['xfce4-terminal', '--geometry=80x15', '-e', f'bash -c "{tail_cmd}"']),
            ('lxterminal',     ['lxterminal', '-e', f'bash -c "{tail_cmd}"']),
            ('xterm',          ['xterm', '-geometry', '80x15', '-e', f'bash -c "{tail_cmd}"']),
        ]
        for name, cmd in candidates:
            if shutil.which(name):
                try:
                    self._term_proc = subprocess.Popen(cmd)
                except OSError:
                    pass
                return

    def _log(self, msg: str) -> None:
        ts = time.strftime('%H:%M:%S')
        with open(self._log_path, 'a', encoding='utf-8') as f:
            f.write(f'[{ts}] {msg}\n')

    def submit(self, link: str, download_dir: str, basename: str,
               remaining_delays: list[int]) -> None:
        retry_after = time.time()     # the real wait is the shared pause (mega_cooldown), not a per-job timer
        self._log(f'{basename}: rate limited -- queued, mega is paused for {int(_mega_cooldown.remaining())}s '
                  f'({len(remaining_delays)} attempt(s) remaining)')
        self._queue.put({
            'link': link, 'download_dir': download_dir, 'basename': basename,
            'delays': remaining_delays, 'total': len(remaining_delays), 'retry_after': retry_after,
        })

    def _run(self) -> None:
        while True:
            try:
                job = self._queue.get(timeout=2)
            except queue.Empty:
                continue
            if job is None:
                self._queue.task_done()
                break
            self._current = job
            try:
                self._process(job)
            finally:
                self._current = None
                self._queue.task_done()

    def _process(self, job: dict) -> None:
        # Wait with periodic log lines so the window shows progress. The wait ends only when both its own time
        # and the shared pause are over AND no other mega-get is running (lock held until the run below ends).
        while True:
            if self._abort.is_set():
                return
            # Its own time, and the shared pause every other mega-get is also waiting out.
            remaining = max(job['retry_after'], _mega_cooldown.until()) - time.time()
            if remaining > 0:
                self._log(f'{job["basename"]}: retrying in {int(remaining)}s...')
                self._abort.wait(min(self._LOG_INTERVAL, max(1, remaining)))
                continue
            if _mega_get_lock.acquire(timeout=1):
                if max(job['retry_after'], _mega_cooldown.until()) - time.time() <= 0:
                    break
                _mega_get_lock.release()    # someone was rate limited while we waited for the lock: wait again

        try:
            self._run_locked(job)
        finally:
            _mega_get_lock.release()

    def _run_locked(self, job: dict) -> None:
        if self._abort.is_set():
            return
        mega_get = shutil.which('mega-get')
        if not mega_get:
            self._results.put({'success': False, 'link': job['link'],
                               'download_dir': job['download_dir'], 'basename': job['basename'],
                               'before': set()})
            return

        attempt_num = job['total'] - len(job['delays']) + 1
        self._log(f'{job["basename"]}: running mega-get (attempt {attempt_num}/{job["total"]})...')
        before = set(os.listdir(job['download_dir']))

        cmd = [mega_get]
        password = _mega_link_passwords.get(job['link'])
        if password:
            cmd.append(f'--password={password}')
        cmd += [job['link'], job['download_dir']]

        try:
            _mega_cooldown.begin_attempt()
            with net_stats.timed_process(job['link'], 'mega-get', _MEGA_RATE_LIMIT_EXIT, attribute=False) as _run:
                result = _run_mega_get_polling(cmd, job['download_dir'])
                _run.exit_code = result.returncode
            external_log.record_result('mega-get', result, job['link'], note='background retry')
        except OSError as e:
            self._log(f'{job["basename"]}: OS error: {e}')
            self._results.put({'success': False, 'link': job['link'],
                               'download_dir': job['download_dir'], 'basename': job['basename'],
                               'filename': _mega_filename_hint(job['download_dir'], before),
                               'before': before})
            return

        if result.returncode in _MEGA_ANSWERED:
            _mega_cooldown.ok()
            _mega_answered_normally()
        if result.returncode == 0:
            self._log(f'{job["basename"]}: succeeded!')
            self._results.put({'success': True, 'link': job['link'],
                               'download_dir': job['download_dir'], 'basename': job['basename'],
                               'before': before})
            return

        err = _safe(result.stderr.strip()) if result.stderr else '(no output)'
        next_delays = job['delays'][1:]
        link_status = None
        if result.returncode == _MEGA_RATE_LIMIT_EXIT:
            link_status = _mega_exit6_status(job['link'])
            if link_status in ('taken_down', 'gone'):
                self._log(f'{job["basename"]}: taken down or its account suspended -- not a rate limit, giving up on it')
                self._results.put({'success': False, 'link': job['link'],
                                   'download_dir': job['download_dir'], 'basename': job['basename'],
                                   'filename': _mega_filename_hint(job['download_dir'], before, result.stdout),
                                   'before': before, 'exit_code': result.returncode, 'link_status': link_status})
                return
            wait = _mega_cooldown.hit()     # the whole app pauses, not just this job
            self._log(f'{job["basename"]}: still rate limited -- every mega-get now waits {wait // 60} min')
        if result.returncode == _MEGA_RATE_LIMIT_EXIT and next_delays:
            job['delays'] = next_delays
            job['retry_after'] = time.time() + wait
            self._queue.put(job)  # re-enqueue; task_done called by _run after _process returns
            return

        hint = _mega_filename_hint(job['download_dir'], before, result.stdout)
        self._log(f'{job["basename"]}: failed (exit {result.returncode}): {err}')
        self._results.put({'success': False, 'link': job['link'],
                           'download_dir': job['download_dir'], 'basename': job['basename'],
                           'filename': hint, 'before': before, 'exit_code': result.returncode})

    def drain_results(self) -> list[dict]:
        results = []
        while True:
            try:
                results.append(self._results.get_nowait())
            except queue.Empty:
                break
        return results

    def wait_all(self, timeout: float | None = None) -> bool:
        """Block until the queue is empty and all jobs are finished, or *timeout* seconds have passed.
        Returns True when everything finished."""
        deadline = None if timeout is None else time.time() + timeout
        while self._queue.unfinished_tasks:
            if deadline is not None and time.time() >= deadline:
                return False
            time.sleep(0.5)
        return True

    def abort(self) -> list[dict]:
        """Give up on every queued retry right now, stop the worker and close its log window. A mega-get already
        running isn't killed -- it belongs to the MEGAcmd server -- but nothing new starts. Returns the jobs that
        never got their answer (the one being waited on included) so the caller can note them for a later run."""
        in_flight = self._current          # read before the flag: the worker clears it once it notices the abort
        self._abort.set()
        dropped = [in_flight] if in_flight is not None else []
        while True:
            try:
                dropped.append(self._queue.get_nowait())
            except queue.Empty:
                break
            self._queue.task_done()
        self.stop(join_timeout=3)
        return [j for j in dropped if j]

    def stop(self, join_timeout: float = 30) -> None:
        self._queue.put(None)
        self._thread.join(timeout=join_timeout)
        self._log('Worker stopped.')
        if self._term_proc and self._term_proc.poll() is None:
            try:
                self._term_proc.terminate()
            except OSError:
                pass


def _mega_filename_hint(download_dir: str, before: set[str], stdout: str = '') -> str:
    """Return a best-effort filename hint for a failed mega download.

    Checks for partial files that appeared in download_dir since before,
    then falls back to parsing mega-get stdout for a filename.
    """
    try:
        after = set(os.listdir(download_dir))
    except OSError:
        after = set()
    new_files = [f for f in after - before]
    if new_files:
        return ', '.join(new_files)
    # mega-get stdout often contains lines like 'Downloading: filename.ext'
    for line in stdout.splitlines():
        line = line.strip()
        if line.lower().startswith('downloading'):
            parts = line.split(':', 1)
            if len(parts) == 2:
                return parts[1].strip()
    return 'unknown'


def download_mega(_driver, url: str, download_dir: str) -> bool:
    """Download a mega.nz file using the MEGAcmd mega-get CLI tool.

    On exit code 6 (rate limit) raises MegaRateLimitedError so the caller can
    defer the retry to _MegaWorker without stalling the main download loop.
    """
    mega_get = shutil.which('mega-get')
    if mega_get is None:
        print('  [mega.nz] mega-get not found — install MEGAcmd: https://mega.nz/cmd')
        return False

    if not _mega_ensure_login():
        return False

    global _last_mega_filename_hint
    _last_mega_filename_hint = 'unknown'
    before = set(os.listdir(download_dir))

    # -m: for a FOLDER link, merge into an existing destination folder instead
    # of re-downloading everything from scratch. Matters when a large folder
    # download (e.g. one of Pize's monthly mega FOLDER bundles, see
    # _mega_flatten_folders) times out partway through and gets retried —
    # without -m, mega-get would re-fetch the whole folder since
    # _mega_flatten_folders already renamed the partial one away.
    #
    # Deliberately NOT applied to file links — verified live that it breaks
    # file dedup: mega-get normally recognizes an already-downloaded file (by
    # content) and does nothing, but with -m against a directory that already
    # has content, it instead created a duplicate sibling FILE one level
    # above download_dir (literally "<download_dir> (1)"), invisible to the
    # before/after os.listdir(download_dir) diff this function relies on to
    # detect what was downloaded. Confirmed absent without -m.
    parsed = urlparse(url)
    # A whole folder is /folder/<id>#<key>; ONE file inside a folder is /folder/<id>#<key>/file/<handle> (the tail sits in
    # the fragment) and behaves like a file link.
    whole_folder = '/folder/' in parsed.path and '/file/' not in parsed.fragment
    cmd = [mega_get]
    if whole_folder:
        cmd.append('-m')
    password = _mega_link_passwords.get(url)
    if password:
        cmd.append(f'--password={password}')
    # A FILE link needs the trailing separator on the destination: verified live (MEGAcmd, 2026-12-15) that
    # `mega-get <file link> <empty existing dir>` saves the whole file as a sibling named "<dir> (1)" (no real name, no
    # extension, nothing inside the dir), while `<dir>/` saves it inside under its real name. Folder links are left as
    # they were (they are saved inside, as <dir>/<folder name>).
    cmd += [url, download_dir if whole_folder else os.path.join(download_dir, '')]

    with _mega_get_lock:
        # (checked inside the lock: the worker may have been rate limited while we waited for it)
        if _mega_cooldown.remaining() > 0:
            # MEGA pushed back a moment ago: do not ask again until the wait is over, hand the link to the worker.
            print(f'  [mega.nz] rate limited recently -- not asking again for {int(_mega_cooldown.remaining())}s, '
                  'deferring to background worker')
            raise MegaRateLimitedError([0] * _MEGA_ATTEMPTS_PER_JOB)

        print('  [mega.nz] running mega-get...' + (' (password-protected link)' if password else ''))
        _mega_cooldown.begin_attempt()
        _set_status(f'  [mega.nz] downloading — timeout {_MEGA_TIMEOUT // 60} min...')
        try:
            with net_stats.timed_process(url, 'mega-get', _MEGA_RATE_LIMIT_EXIT) as _run:
                result = external_log.run(
                    cmd, tool='mega-get', target=url,
                    capture_output=True, text=True, timeout=_MEGA_TIMEOUT,
                    creationflags=_MEGA_WIN_FLAGS,
                )
                _run.exit_code = result.returncode
        except subprocess.TimeoutExpired:
            _last_mega_filename_hint = _mega_filename_hint(download_dir, before)
            print(f'  [mega.nz] download timed out after {_MEGA_TIMEOUT // 60} min (file: {_last_mega_filename_hint})')
            _note_failure(link_probe.Verdict('mega_timeout', None, False))
            return False
        except OSError as e:
            print(f'  [mega.nz] handler error: {e}')
            return False

    if result.stdout:
        for line in result.stdout.strip().splitlines():
            print(f'  [mega.nz] {_safe(line)}')

    if result.returncode in _MEGA_ANSWERED:
        _mega_cooldown.ok()
        _mega_answered_normally()
    if result.returncode == 0:
        global _last_download_skipped
        _mega_flatten_folders(download_dir, before)
        after = set(os.listdir(download_dir))
        new_files = [f for f in (after - before) if os.path.isfile(os.path.join(download_dir, f))]
        if not new_files:
            _last_download_skipped = True
        return True

    err = _safe(result.stderr.strip()) if result.stderr else '(no output)'
    if result.returncode == _MEGA_RATE_LIMIT_EXIT:
        _last_mega_filename_hint = _mega_filename_hint(download_dir, before, result.stdout)
        _status = _mega_exit6_status(url)
        if _status in ('taken_down', 'gone'):
            # Exit 6 is also what a removed link answers: no pause, no retry, and the cooldown's test (the first attempt after
            # a pause) is left undecided instead of being counted as "still limited".
            print('  [mega.nz] this link was taken down or its account suspended (MEGA answers: removed for breaching '
                  'its Terms of Service) -- not a rate limit, skipping it')
            _note_failure(link_probe.mega_exit_verdict(result.returncode, _status))
            return False
        wait = _mega_cooldown.hit()
        print(f'  [mega.nz] rate limited -- pausing mega for {wait // 60} min, deferring to background worker')
        raise MegaRateLimitedError([0] * _MEGA_ATTEMPTS_PER_JOB)

    _last_mega_filename_hint = _mega_filename_hint(download_dir, before, result.stdout)
    print(f'  [mega.nz] mega-get failed (exit {result.returncode}): {err}')
    _note_failure(link_probe.mega_exit_verdict(result.returncode))
    return False


def _e621_dismiss_tos(driver) -> None:
    """Check both ToS checkboxes and submit if the first-visit modal is present.

    Checkbox IDs are fixed in the e621 markup:
      #tos-age-checkbox   — "I am 18 years of age or older."
      #tos-terms-checkbox — "I have read and accept the Terms of Use."
    The submit button is scoped to .tos-modal-content so we don't accidentally
    click something else on the page.
    This is a no-op on subsequent visits once the cookie is set.
    """
    try:
        WebDriverWait(driver, 4).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, '.tos-modal-checkboxes'))
        )
    except TimeoutException:
        return  # modal not present

    try:
        for cb_id in ('tos-age-checkbox', 'tos-terms-checkbox'):
            cb = driver.find_element(By.ID, cb_id)
            if not cb.is_selected():
                driver.execute_script('arguments[0].click()', cb)
                time.sleep(0.2)

        # Click Accept specifically — Decline has id="tos-warning-decline" and
        # comes first in the DOM, so a generic button selector would click it.
        confirm = driver.find_element(By.ID, 'tos-warning-accept')
        driver.execute_script('arguments[0].click()', confirm)
        time.sleep(1)
        print('  [e621.net] ToS modal accepted')
    except Exception as e:
        print(f'  [e621.net] could not dismiss ToS modal: {e}')


def download_e621(driver, url: str, download_dir: str) -> bool:
    """Download the original video from an e621.net post page.

    e621 embeds videos in a <video> element whose data-file-url attribute
    points directly to the original CDN file — no quality-selector interaction
    needed.  Falls back to the <source src> child if data-file-url is absent.
    On first visit the site shows a ToS + age-verification modal; it is
    dismissed automatically before attempting to read the video element.
    """
    driver.get(url)
    time.sleep(2)

    _e621_dismiss_tos(driver)

    try:
        try:
            video_el = driver.find_element(By.CSS_SELECTOR, '#webm-video, video')
        except WebDriverException:
            print('  [e621.net] no video element found — post may be an image, not a video')
            return False

        # data-file-url is the cleanest path to the original file.
        video_url = video_el.get_attribute('data-file-url') or ''

        if not video_url:
            # Fall back to the <source> child element.
            try:
                source_el = video_el.find_element(By.TAG_NAME, 'source')
                video_url = source_el.get_attribute('src') or ''
            except WebDriverException:
                pass

        if not video_url:
            video_url = video_el.get_attribute('src') or ''

        if not video_url:
            print('  [e621.net] could not find video URL in page')
            return False

        print('  [e621.net] fetching original...')
        return _direct_fetch(video_url, download_dir, '_e621_temp',
                             {'Referer': 'https://e621.net/'})

    except Exception as e:
        print(f'  [e621.net] handler error: {e}')

    return False


# ---------------------------------------------------------------------------
# discuss.eroscripts.com (Discourse) thread handler.
#
# Creators often keep the funscripts on Patreon and use an eroscripts thread to say where the video
# is and what the content is really called. Almost everything there (anything NSFW) needs a login, so
# this signs in through the automation browser, reads the thread through Discourse's own JSON view
# (/t/<id>.json -- loaded by the browser, so it carries the login and passes bot checks), picks the
# video links out of the first post, and hands one to the existing per-site handler. When the thread
# yields exactly one video link, its title becomes the saved name so the video matches the funscripts.
# ---------------------------------------------------------------------------

_EROSCRIPTS_HOST = 'discuss.eroscripts.com'
_EROSCRIPTS_BASE = f'https://{_EROSCRIPTS_HOST}'
_eroscripts_browser_logged_in: bool = False
_EROSCRIPTS_THREAD_RE = re.compile(r'/t/(?:[^/]+/)?(\d+)(?:/|$)')
_EROSCRIPTS_NOT_VIDEO_EXTS = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.funscript', '.zip', '.rar', '.7z')


def _eroscripts_thread_id(url: str) -> int | None:
    """Topic id of a discuss.eroscripts.com /t/... URL, or None for any other page (profile, category, ...)."""
    parsed = urlparse(url)
    if parsed.netloc.removeprefix('www.') != _EROSCRIPTS_HOST:
        return None
    m = _EROSCRIPTS_THREAD_RE.search(parsed.path)
    return int(m.group(1)) if m else None


# A creator who titles each Patreon post with a code ("FC-2026-114") and puts the same code in the title of
# the matching eroscripts thread. creator_config.json "eroscripts_title_search": true uses this pattern on the
# post folder's name; a string uses that regex instead (first match, or group 1 if it has one).
_EROSCRIPTS_DEFAULT_CODE_RE = r'(?<![\w-])[A-Za-z]{1,8}-\d{4}-\d+(?:,\d+)?(?![\w-])'


def _eroscripts_code_for_folder(folder_name: str, setting) -> str | None:
    """The post code found in *folder_name* under creator_config's eroscripts_title_search *setting*, or None."""
    if not setting:
        return None
    pattern = setting if isinstance(setting, str) else _EROSCRIPTS_DEFAULT_CODE_RE
    try:
        m = re.search(pattern, folder_name)
    except re.error:
        print(f'  [eroscripts] eroscripts_title_search is not a valid regex: {pattern!r}')
        return None
    if not m:
        return None
    return (m.group(1) if m.groups() else m.group(0)).strip() or None


def _eroscripts_search_url(code: str) -> str:
    """A pseudo-link meaning "find the eroscripts thread whose title has *code*"; download_eroscripts resolves it."""
    return f'{_EROSCRIPTS_BASE}/search?q={quote(code + " in:title", safe="")}'


def _eroscripts_search_code(url: str) -> str | None:
    """The code inside a link made by _eroscripts_search_url, or None for any other URL."""
    parsed = urlparse(url)
    if parsed.netloc.removeprefix('www.') != _EROSCRIPTS_HOST or parsed.path.rstrip('/') != '/search':
        return None
    q = (parse_qs(parsed.query).get('q') or [''])[0]
    code = re.sub(r'\s+in:title\s*$', '', q).strip()
    return code or None


def _eroscripts_title_has_code(title: str, code: str) -> bool:
    """True if *title* contains *code* as its own token: 'FC-2026-76' matches 'FC-2026-76 foo' but not
    'FC-2026-765' or 'FC-2026-76,5' (a different post)."""
    return re.search(rf'(?<![\w-]){re.escape(code)}(?![\w-]|[.,]\d)', title or '', re.IGNORECASE) is not None


# Common video sites without a dedicated handler that yt-dlp can usually fetch. Only used when a thread links no
# host we handle directly, so a stray social/store link never gets picked over a real file host.
_EROSCRIPTS_YTDLP_HOSTS = ('pornhub.com', 'xvideos.com', 'xhamster.com', 'xnxx.com', 'youtube.com', 'youtu.be',
                           'vimeo.com', 'streamable.com', 'redgifs.com', 'bilibili.com', 'nicovideo.jp')


def _eroscripts_external_domains(cooked_html: str) -> list[str]:
    """Distinct non-eroscripts link domains in a post, for the 'nothing usable' message."""
    from html import unescape
    seen: list[str] = []
    for href in re.findall(r'href="(https?://[^"]+)"', cooked_html or ''):
        d = get_domain(_unwrap_captcha_link(unescape(href)))
        if 'eroscripts.com' not in d and d not in seen:
            seen.append(d)
    return seen


def _unwrap_captcha_link(href: str) -> str:
    """The page a Yandex /showcaptcha redirect was meant for, or *href* unchanged for any other link.

    Discourse builds link previews server-side and stores the URL it ended up on. Yandex bounces that bot to
    /showcaptcha, so the post's cooked HTML carries the captcha URL; its retpath parameter is the original
    link, base64-encoded and followed by ',<signature>'."""
    import base64
    parsed = urlparse(href)
    host = parsed.netloc.removeprefix('www.')
    if parsed.path.rstrip('/') != '/showcaptcha' or not (host.startswith('disk.yandex.') or host.startswith('yandex.')):
        return href
    retpath = parse_qs(parsed.query).get('retpath', [''])[0].split(',')[0]
    try:
        original = base64.urlsafe_b64decode(retpath + '=' * (-len(retpath) % 4)).decode('utf-8').rstrip('?')
    except (ValueError, UnicodeDecodeError):
        return href
    return original if original.startswith(('http://', 'https://')) else href


def _eroscripts_video_links(cooked_html: str) -> list[str]:
    """Links in a post's HTML that one of our handlers can download: external hosts we know
    (priority hosts such as mega/pixeldrain first), no eroscripts-internal links or attachments, no images.
    With none of those, links to _EROSCRIPTS_YTDLP_HOSTS (generic yt-dlp extraction) instead."""
    from html.parser import HTMLParser

    class _Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.hrefs: list[str] = []

        def handle_starttag(self, tag, attrs):
            if tag == 'a':
                href = _unwrap_captcha_link(dict(attrs).get('href') or '')
                if href.startswith(('http://', 'https://')):
                    self.hrefs.append(href)

    parser = _Links()
    parser.feed(cooked_html or '')
    found: list[str] = []
    generic: list[str] = []
    for href in parser.hrefs:
        domain = get_domain(href)
        if 'eroscripts.com' in domain or href in found or href in generic:
            continue
        if urlparse(href).path.lower().endswith(_EROSCRIPTS_NOT_VIDEO_EXTS):
            continue
        try:
            check_domain(href)
        except UnknownDomainError:
            if (any(domain == h or domain.endswith('.' + h) for h in _EROSCRIPTS_YTDLP_HOSTS)
                    and not _is_youtube_channel_url(href)):
                generic.append(href)
            continue
        found.append(href)
    found.sort(key=lambda h: 0 if _is_priority_download_domain(h) else 1)
    return found or generic


def _totp_code(secret: str, at: float | None = None, digits: int = 6, period: int = 30) -> str:
    """RFC 6238 time-based one-time code (what authenticator apps show) for a base32 *secret*."""
    import base64
    import hmac
    key = base64.b32decode(re.sub(r'[\s-]', '', secret).upper() + '=' * (-len(re.sub(r'[\s-]', '', secret)) % 8))
    counter = int((time.time() if at is None else at) // period)
    digest = hmac.new(key, counter.to_bytes(8, 'big'), 'sha1').digest()
    offset = digest[-1] & 0x0F
    value = int.from_bytes(digest[offset:offset + 4], 'big') & 0x7FFFFFFF
    return str(value % 10 ** digits).zfill(digits)


def _eroscripts_second_factor(driver) -> bool:
    """Answer Discourse's two-factor prompt. Uses the authenticator secret EROSCRIPTS_2FA_SECRET when one is
    stored (a fresh code, waiting out the last seconds of the current one); otherwise asks for the code in the
    terminal. A backup code works in the same field. Returns True once the account menu is showing."""
    field = driver.find_element(By.ID, 'login-second-factor')
    secret = _get_secret('EROSCRIPTS_2FA_SECRET').strip()
    if secret:
        try:
            if 30 - (time.time() % 30) < 3:
                time.sleep(3.5)         # don't type a code that expires mid-submit
            code = _totp_code(secret)
        except (ValueError, TypeError):
            print('  [eroscripts] EROSCRIPTS_2FA_SECRET is not a valid base32 key — asking for the code instead')
            secret = ''
    if not secret:
        code = input('  [eroscripts] two-factor code (authenticator app or backup code): ').strip()
        if not code:
            return False
    field.click()
    time.sleep(0.3)
    field.clear()
    for char in code:
        field.send_keys(char)
        time.sleep(0.05)
    time.sleep(0.3)
    driver.execute_script('arguments[0].click()', driver.find_element(By.ID, 'login-button'))
    try:
        WebDriverWait(driver, 20).until(lambda d: d.find_elements(By.ID, 'current-user'))
    except TimeoutException:
        return False
    return True


def _eroscripts_browser_login(driver) -> bool:
    """Log into discuss.eroscripts.com through Discourse's login form. Returns True if signed in.

    Required, not best-effort: nearly all content there is hidden from anonymous visitors.
    """
    global _eroscripts_browser_logged_in
    if _eroscripts_browser_logged_in:
        return True

    driver.get(_EROSCRIPTS_BASE + '/')
    time.sleep(2)
    # The automation profile may already hold a session; Discourse puts #current-user in the header when signed in.
    if driver.find_elements(By.ID, 'current-user'):
        _eroscripts_browser_logged_in = True
        return True

    username = _get_secret('EROSCRIPTS_USERNAME').strip()
    password = _get_secret('EROSCRIPTS_PASSWORD').strip()
    if not username or not password:
        print('  [eroscripts] no credentials — set EROSCRIPTS_USERNAME and EROSCRIPTS_PASSWORD via '
              '`scripts/setup_config.py --credentials`')
        return False

    try:
        wait = WebDriverWait(driver, 15)
        driver.get(_EROSCRIPTS_BASE + '/login')
        user_field = wait.until(EC.visibility_of_element_located((By.ID, 'login-account-name')))
        user_field.click()
        time.sleep(0.3)
        user_field.clear()
        for char in username:
            user_field.send_keys(char)
            time.sleep(0.05)

        pw_field = driver.find_element(By.ID, 'login-account-password')
        pw_field.click()
        time.sleep(0.3)
        for char in password:
            pw_field.send_keys(char)
            time.sleep(0.05)

        time.sleep(0.3)
        driver.execute_script('arguments[0].click()', driver.find_element(By.ID, 'login-button'))

        # Next screen is either the signed-in header, or (2FA accounts) the second-factor prompt.
        try:
            WebDriverWait(driver, 20).until(lambda d: d.find_elements(By.ID, 'current-user') or any(
                e.is_displayed() for e in d.find_elements(By.ID, 'login-second-factor')))
        except TimeoutException:
            pass
        if not driver.find_elements(By.ID, 'current-user') and driver.find_elements(By.ID, 'login-second-factor'):
            if not _eroscripts_second_factor(driver):
                print('  [eroscripts] two-factor code was not accepted — check EROSCRIPTS_2FA_SECRET '
                      '(or the code you typed) and that your computer clock is correct')
                return False
        if not driver.find_elements(By.ID, 'current-user'):
            err = ''
            try:
                err = driver.find_element(By.ID, 'modal-alert').text.strip()
            except WebDriverException:
                pass
            print(f'  [eroscripts] login failed{f" ({err})" if err else ""} — check '
                  'EROSCRIPTS_USERNAME/EROSCRIPTS_PASSWORD (and complete any captcha/2FA in a windowed run)')
            return False

        print('  [eroscripts] browser login successful')
        _eroscripts_browser_logged_in = True
        return True
    except Exception as e:
        print(f'  [eroscripts] browser login failed: {e}')
        return False


def _eroscripts_get_json(driver, path: str):
    """Load a Discourse .json view in the logged-in browser and parse it; None if it isn't JSON."""
    driver.get(_EROSCRIPTS_BASE + path)
    time.sleep(1)
    try:
        return json.loads(driver.execute_script('return document.body.innerText'))
    except (ValueError, TypeError, WebDriverException):
        return None


def _eroscripts_find_thread_by_code(driver, code: str) -> int | None:
    """Topic id of the one thread whose title carries *code*; None (with the reason printed) otherwise."""
    data = _eroscripts_get_json(driver, '/search.json?q=' + quote(f'{code} in:title', safe=''))
    if data is None:
        print('  [eroscripts] search did not return JSON — login may have lapsed')
        return None
    hits = [t for t in data.get('topics') or [] if _eroscripts_title_has_code(t.get('title', ''), code)]
    if not hits:
        print(f'  [eroscripts] no thread with {code} in its title')
        return None
    if len(hits) > 1:
        print(f'  [eroscripts] {len(hits)} threads have {code} in their title — not guessing:')
        for t in hits[:8]:
            print(f'    {_EROSCRIPTS_BASE}/t/{t.get("slug")}/{t.get("id")}  {_safe(t.get("title", ""))}')
        return None
    print(f'  [eroscripts] {code} → "{_safe(hits[0].get("title", ""))}"')
    return hits[0]['id']


def _eroscripts_read_thread(driver, topic_id: int) -> tuple[str, str] | None:
    """(title, first post HTML) of a thread, read from its JSON view in the logged-in browser; None if unreadable."""
    data = _eroscripts_get_json(driver, f'/t/{topic_id}.json')
    try:
        title = data.get('fancy_title') or data.get('title') or ''
        cooked = data['post_stream']['posts'][0]['cooked']
        return title, cooked
    except (KeyError, IndexError, TypeError, AttributeError):
        return None


def _eroscripts_known_links(folder: str) -> set[str]:
    """Links *folder* already has covered: the Patreon post's own links plus whatever folder_log recorded.

    A thread that just repeats a link from the post (or one a previous run handled) must not be fetched again."""
    known: set[str] = set(_previously_seen_links(folder))
    desc = os.path.join(folder, 'description.json')
    if os.path.isfile(desc):
        try:
            known.update(extract_links_from_description(desc))
        except (OSError, ValueError):
            pass
    known.update(external_links.downloaded_urls(folder))
    return {k.rstrip('/') for k in known}


def download_eroscripts(driver, url: str, download_dir: str) -> bool:
    """Read an eroscripts thread and download the video its first post links to."""
    global _pending_name_hint, _last_download_skipped
    topic_id = _eroscripts_thread_id(url)
    code = _eroscripts_search_code(url)
    if topic_id is None and code is None:
        print('  [eroscripts] not a thread link — nothing to download')
        return False

    if topic_id is not None and external_links.source_settled(download_dir, url):
        # A previous run pulled everything this thread offered (none of its links failed), so opening it
        # again is wasted work; a resume used to re-walk every thread this way.
        print('  [eroscripts] thread already processed — skipping')
        _last_download_skipped = True
        return True

    if not _eroscripts_browser_login(driver):
        return False

    try:
        if topic_id is None:
            topic_id = _eroscripts_find_thread_by_code(driver, code)
            if topic_id is None:
                return False
        thread = _eroscripts_read_thread(driver, topic_id)
        if thread is None:
            # A restarted browser has none of our cookies although the cached flag still says logged in:
            # sign in again once and retry before giving up on the thread.
            global _eroscripts_browser_logged_in
            _eroscripts_browser_logged_in = False
            if _eroscripts_browser_login(driver):
                thread = _eroscripts_read_thread(driver, topic_id)
        if thread is None:
            print(f'  [eroscripts] could not read thread {topic_id} as JSON — '
                  'login may have lapsed, or the thread is hidden from this account')
            return False
        title, cooked = thread
        links = _eroscripts_video_links(cooked)
        known = _eroscripts_known_links(download_dir)
        fresh = [l for l in links if l.rstrip('/') not in known]
        if len(fresh) != len(links):
            print(f'  [eroscripts] skipping {len(links) - len(fresh)} link(s) already in the post or processed')
        if links and not fresh:
            # Everything the thread offers is already covered: that is done, not failed.
            print('  [eroscripts] nothing new in this thread')
            _last_download_skipped = True
            return True
        links = fresh
        print(f'  [eroscripts] "{_safe(title)}" — {len(links)} downloadable link(s)')
        if not links:
            seen = _eroscripts_external_domains(cooked)
            print('  [eroscripts] no links to a supported video host in the first post'
                  + (f' (external links seen: {", ".join(seen)})' if seen else ' (no external links at all)'))
            return False

        # A single link means the title unambiguously names that video; with several (parts, mirrors) a shared
        # title would make them collide, so leave each under whatever name its host gives it.
        hint = _page_title_override(title) if len(links) == 1 else None
        for link in links:
            try:
                handler = DOMAIN_HANDLERS[check_domain(link)]
            except UnknownDomainError:
                handler = download_ytdlp
            print(f'  [eroscripts] trying {link}')
            _pending_name_hint = hint
            try:
                ok = handler(driver, link, download_dir)
                external_links.record(download_dir, link, 'eroscripts', url, 'downloaded' if ok else 'failed')
                if ok:
                    return True
            finally:
                _pending_name_hint = None
        return False
    except CloudflareBlockedError:
        raise
    except Exception as e:
        print(f'  [eroscripts] handler error: {type(e).__name__}: {e}')
    return False


def download_faptap(driver, url: str, download_dir: str) -> bool:
    """Follow the original-source link on a faptap.net video page and dispatch
    to the handler for that source domain.

    faptap.net is a video aggregator; each video page links back to the host
    site (e.g. spankbang.com, rule34video.com).  This handler finds that link
    and re-uses the existing per-domain handler so all quality selection,
    login, and download logic is inherited automatically.
    """
    driver.get(url)
    time.sleep(2)

    try:
        # faptap renders the source link as:
        #   <a href="https://..." target="_blank"><span>Source</span></a>
        # Primary selector targets the <span>Source</span> pattern; the broader
        # fallback catches any external anchor whose visible text or attributes
        # suggest it is the original source.
        candidates = driver.find_elements(By.XPATH,
            '//a[@href and .//span['
            '  contains(translate(normalize-space(.),"SOURCE","source"),"source")'
            ']]'
            ' | '
            '//a[@href and ('
            '  contains(translate(normalize-space(.),"SOURCE ORIGINAL","source original"),"source") or '
            '  contains(translate(normalize-space(.),"SOURCE ORIGINAL","source original"),"original")'
            ')]'
        )

        source_url = None
        for el in candidates:
            href = el.get_attribute('href') or ''
            if href.startswith('http') and 'faptap.net' not in href:
                source_url = href
                break

        if not source_url:
            print('  [faptap.net] no external source link found on page')
            all_external = [
                el.get_attribute('href') for el in driver.find_elements(By.XPATH, '//a[@href]')
                if (el.get_attribute('href') or '').startswith('http')
                and 'faptap.net' not in (el.get_attribute('href') or '')
            ]
            print(f'  [faptap.net] external hrefs on page: {all_external[:10]}')
            return False

        print(f'  [faptap.net] source link → {source_url}')

        try:
            source_domain = check_domain(source_url)
            handler = DOMAIN_HANDLERS[source_domain]
        except UnknownDomainError:
            handler = download_ytdlp
        return handler(driver, source_url, download_dir)

    except Exception as e:
        print(f'  [faptap.net] handler error: {e}')

    return False


def _ytdlp_cmd() -> list[str] | None:
    """Return the command prefix to invoke yt-dlp, or None if not available.

    Prefers `sys.executable -m yt_dlp` so the venv installation is found
    even when yt-dlp is not on PATH (e.g. the venv is not activated).
    Falls back to the yt-dlp binary on PATH for system-wide installs.
    """
    import importlib.util
    if importlib.util.find_spec('yt_dlp') is not None:
        return [sys.executable, '-m', 'yt_dlp']
    ytdlp = shutil.which('yt-dlp')
    return [ytdlp] if ytdlp else None


def _run_ytdlp_download(cmd: list[str], url: str) -> subprocess.CompletedProcess:
    """Run a yt-dlp download with stderr captured (progress stays live on stdout), echo what it said, and on failure
    keep its own explanation of why for the report. This run is the only request made for the link."""
    with net_stats.timed_process(url, 'yt-dlp') as _run:
        result = external_log.run(cmd, timeout=3600, stderr=subprocess.PIPE, text=True)
        _run.exit_code = result.returncode
    if result.stderr:
        print(result.stderr, end='' if result.stderr.endswith('\n') else '\n', file=sys.stderr)
    if result.returncode != 0:
        _note_failure(link_probe.classify_ytdlp_error(result.stderr, url))
    return result


def _ytdlp_video_name(ytdlp_prefix: list[str], url: str) -> str | None:
    """Best-effort real name for *url* via yt-dlp's own -j metadata (same
    approach _iwara_ytdlp_metadata uses), so download_ytdlp's generic
    fallback can give _save_downloaded a real name instead of every such
    download sharing the literal '_ytdlp_temp' placeholder -- which silently
    collided as '[alt2]'/'[alt3]' the moment a 2nd video from a domain with
    no dedicated handler landed in the same folder (see project memory
    project_ytdlp_alt_collision). Cheap (~1-3 s, no download) and run before
    the real download starts. Returns None only when yt-dlp's metadata gave
    us nothing at all — the caller then falls back to the placeholder
    exactly as it always did.
    """
    cmd = [*ytdlp_prefix, '--no-warnings', '--no-playlist', '-j', url]
    try:
        result = external_log.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            return None
        return _ytdlp_name_from_metadata(json.loads(result.stdout))
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError):
        return None


_YOUTUBE_HOSTS = ('youtube.com', 'youtu.be', 'youtube-nocookie.com')


def _is_youtube_channel_url(url: str) -> bool:
    """True for a YouTube URL that names neither one video nor one playlist (a channel, @handle, /c/, /user/, the
    home page...). yt-dlp would happily walk a whole channel, which is never what a post link means."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or '').lower()
    if not any(host == h or host.endswith('.' + h) for h in _YOUTUBE_HOSTS):
        return False
    segs = [x for x in parsed.path.split('/') if x]
    query = parse_qs(parsed.query)
    if host == 'youtu.be' or host.endswith('.youtu.be'):
        return not segs
    if segs and segs[0] == 'watch':
        return not query.get('v')
    if segs and segs[0] == 'playlist':
        return not query.get('list')
    if segs and segs[0] in ('shorts', 'live', 'embed', 'v'):
        return len(segs) < 2
    return True


def download_ytdlp(_driver, url: str, download_dir: str) -> bool:
    """Generic video extractor using yt-dlp for sites without a dedicated handler.

    Selects the best available quality up to MAX_RESOLUTION and saves the
    result as _ytdlp_temp.<ext> so wait_for_download can find it and
    _save_downloaded can rename it to the correct basename -- unless
    _ytdlp_video_title() manages to resolve the real title first, in which
    case _last_fetch_original_name is set so _save_downloaded uses that
    instead (see its docstring for why this matters).

    Install yt-dlp with:  pip install yt-dlp  or  pipx install yt-dlp
    """
    global _last_fetch_original_name
    if _is_youtube_channel_url(url):
        print('  [yt-dlp] skipping YouTube channel/profile link (only watch and playlist URLs are downloaded)')
        return False
    ytdlp_prefix = _ytdlp_cmd()
    if ytdlp_prefix is None:
        print('  [yt-dlp] not found — install with: pip install yt-dlp')
        return False

    name = _ytdlp_video_name(ytdlp_prefix, url)
    if name:
        _last_fetch_original_name = _page_title_override(name)

    max_res = _get_max_resolution()
    output_tmpl = os.path.join(download_dir, '_ytdlp_temp.%(ext)s')

    cmd = [
        *ytdlp_prefix,
        '--no-playlist',
        '--no-write-subs',
        '--no-write-auto-subs',
        '--no-keep-fragments',
        '--merge-output-format', 'mp4',
        '-f', (
            f'bestvideo[height<={max_res}][ext=mp4]+bestaudio[ext=m4a]'
            f'/bestvideo[height<={max_res}]+bestaudio'
            f'/best[height<={max_res}]/best'
        ),
        '-o', output_tmpl,
        url,
    ]

    print('  [yt-dlp] extracting video...')
    try:
        result = _run_ytdlp_download(cmd, url)
        if result.returncode != 0:
            print(f'  [yt-dlp] failed (exit {result.returncode})')
            print('  [yt-dlp] try again after updating: \"pip install -U yt-dlp\". if this does not work then we are stuck, sorry...')
            return False
        return True
    except subprocess.TimeoutExpired:
        print('  [yt-dlp] timed out after 1 hour')
    except Exception as e:
        print(f'  [yt-dlp] error: {e}')

    return False


# Map each KNOWN_DOMAINS entry to its handler.
# When adding a new domain, add it to KNOWN_DOMAINS above AND here.
DOMAIN_HANDLERS = {
    'hanime1.me':      download_hanime,
    'hanime.tv':       download_hanimetv,
    'gofile.io':       download_gofile,
    'iwara.tv':        download_iwara,
    'iwara.ai':        download_iwara,
    'pixeldrain.com':  download_pixeldrain,
    'rule34video.com': download_rule34video,
    'rule34.xxx':      download_rule34xxx,
    'rule34.us':       download_rule34us,
    'fap-nation.org':  download_fapnation,
    'eporner.com':     download_eporner,
    'disk.yandex.com':   download_yandex_disk,
    'disk.yandex.ru':    download_yandex_disk,
    'mega.nz':           download_mega,
    'mega.co.nz':        download_mega,
    'rule34video.party': download_rule34video,
    'spankbang.com':     download_spankbang,
    'faptap.net':        download_faptap,
    'e621.net':          download_e621,
    'the-joi-database.com': download_the_joi_database,
    'joi.moe':           download_joi_moe,
    'discuss.eroscripts.com': download_eroscripts,
}


def _handler_name_for_url(url: str) -> str:
    """Return the handler name that would be used for *url*, e.g. 'yandex_disk', 'mega', 'ytdlp'."""
    try:
        matched_domain = check_domain(url)
        handler = DOMAIN_HANDLERS.get(matched_domain)
        if handler:
            return handler.__name__.removeprefix('download_')
    except UnknownDomainError:
        pass
    return 'ytdlp'


def _link_matches_handler_filter(url: str, patterns: list[str]) -> bool:
    handler_name = _handler_name_for_url(url)
    return any(p in handler_name for p in patterns)


# ---------------------------------------------------------------------------
# Main scanning + download logic
# ---------------------------------------------------------------------------

def _cleanup_temp_files(folder: str, base_path: str, protected: set[str] = frozenset()):
    """Remove any leftover temp files created by the download handlers.

    *protected*: absolute paths that must never be touched even though their
    name matches — specifically, whatever _save_downloaded just successfully
    saved *this run*. Naming alone can't tell a genuinely-abandoned partial
    download apart from a fully-saved, real video whose real title simply
    couldn't be resolved (its stem is then the literal '_ytdlp_temp'/
    '_iwara_ytdlp_temp' placeholder, which also "looks like" a temp file) --
    that used to mean this sweep deleted such a video outright, permanently
    and silently, moments after it was saved (root-caused 2026-09-12, see
    project memory project_ytdlp_alt_collision: the *only* reason any
    '[altN]' copy of one ever survived to be found is that its tag broke the
    name match here, protecting it by accident). The real fix is giving these
    files a real name in the first place (done, see download_ytdlp /
    _download_iwara_ytdlp), but this sweep must never repeat that mistake
    for whatever slips through anyway.

    Soft-deletes via action_log (recoverable from .trash / undoable), not a
    hard os.remove -- same safety net every other destructive operation in
    this project already gets; there was never a good reason for this one
    function to be the exception.
    """
    for f in os.listdir(folder):
        path = os.path.join(folder, f)
        if os.path.abspath(path) in protected:
            continue
        stem = Path(f).stem  # strips last extension, e.g. _iwara_temp.mp4.part → _iwara_temp.mp4
        outer_stem = Path(stem).stem  # strips one more, e.g. _iwara_temp.mp4 → _iwara_temp
        is_temp = outer_stem.endswith('_temp') or stem.endswith('_temp')
        is_part = f.endswith('.part')
        if is_temp or is_part:
            try:
                trash_dest = action_log.soft_delete(base_path, path)
                action_log.record('soft_delete', orig_path=path, trash_path=trash_dest)
                print(f'  [cleanup] removed temp file: {f}')
            except OSError as e:
                print(f'  [cleanup] could not remove {f}: {e}')


def _cleanup_temp_files_recursive(base_path: str):
    """Recursively remove leftover temp files under *base_path* (.trash excluded --
    a soft-deleted file's own cleanup is purge_old_trash's job, not this sweep's)."""
    _protected = creator_config.protected_paths(base_path)
    for dirpath, dirs, _ in os.walk(base_path):
        dirs[:] = [d for d in dirs if d not in action_log.SKIP_DIRNAMES]
        creator_config.prune(_protected, dirpath, dirs)
        _cleanup_temp_files(dirpath, base_path)


def _is_temp_file(filename: str) -> bool:
    """Return True if *filename* looks like an in-progress or leftover temp file."""
    if filename.endswith(('.part', '.crdownload', '.tmp')):
        return True
    stem = Path(filename).stem
    if stem.endswith('_temp'):
        return True
    # Double-extension temp: e.g. _iwara_temp.mp4 → stem still ends in _temp
    if Path(stem).stem.endswith('_temp'):
        return True
    return False


def _peek_is_video(path: str) -> bool:
    """Return True if the first bytes of *path* match a known video container.

    Checks magic bytes rather than file extension so misnamed files (e.g. a
    funscript served with a .mp4 Content-Disposition header) are not mistaken
    for videos.  Covers the containers we actually encounter: MP4/MOV, WebM,
    MKV, AVI, FLV, MPEG-TS, and raw MPEG.
    """
    try:
        with open(path, 'rb') as fh:
            h = fh.read(16)
        if len(h) < 8:
            return False
        if h[4:8] == b'ftyp':           # MP4 / MOV / M4V
            return True
        if h[:4] == b'\x1a\x45\xdf\xa3':  # WebM / MKV (EBML)
            return True
        if h[:4] == b'RIFF' and h[8:12] == b'AVI ':  # AVI
            return True
        if h[:3] == b'FLV':             # Flash Video
            return True
        if h[0] == 0x47:                # MPEG-TS sync byte
            return True
        if h[:3] == b'\x00\x00\x01' and h[3] in (0xb3, 0xba):  # MPEG PS/ES
            return True
        return False
    except OSError:
        return False


def _any_video_in_folder(folder: str) -> str | None:
    """Return the path of any complete video file in *folder*, or None.

    Temp/partial files (.part, .crdownload, .tmp, *_temp*) are excluded so a
    previously cancelled download does not falsely count as a finished video.
    Uses both MIME type (filename extension) and magic-byte inspection so
    files with a video extension that contain non-video data are not counted.
    """
    for f in os.listdir(folder):
        if _is_temp_file(f):
            continue
        full = os.path.join(folder, f)
        if not os.path.isfile(full):
            continue
        if _is_video_filename(f) and _peek_is_video(full):
            return full
    return None


def _video_duration(path: str) -> float | None:
    """Return the video duration in seconds using ffprobe, or None if unavailable."""
    ffprobe = shutil.which('ffprobe')
    if ffprobe is None:
        return None
    try:
        result = external_log.run(
            [ffprobe, '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=noprint_wrappers=1:nokey=1', path],
            capture_output=True, text=True, timeout=30,
        )
        text = result.stdout.strip()
        return float(text) if text else None
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def _file_matches_any_existing(new_path: str, download_dir: str) -> str | None:
    """Return the name of an existing file in *download_dir* whose content is
    identical to *new_path*, or None if no match is found.

    Only compares files with the same extension (case-insensitive) and ignores
    temp/partial files.  Reads both files in chunks to avoid loading large
    files fully into memory.
    """
    _, new_ext = os.path.splitext(new_path)
    new_size = os.path.getsize(new_path)
    for entry in os.listdir(download_dir):
        if _is_temp_file(entry):
            continue
        full = os.path.join(download_dir, entry)
        if full == new_path or not os.path.isfile(full):
            continue
        _, entry_ext = os.path.splitext(entry)
        if entry_ext.lower() != new_ext.lower():
            continue
        if os.path.getsize(full) != new_size:
            continue
        # Same size and extension — compare content
        matched = True
        with open(new_path, 'rb') as f_new, open(full, 'rb') as f_existing:
            while True:
                a = f_new.read(65536)
                b = f_existing.read(65536)
                if a != b:
                    matched = False
                    break
                if not a:
                    break
        if matched:
            return entry
    return None


def _audio_fingerprint(path: str) -> list[int] | None:
    """Return a chromaprint fingerprint array for *path* using fpcalc.

    Analyses up to the first 120 seconds of audio so the check stays fast
    even for long files.  Returns None if fpcalc is not installed.
    """
    fpcalc = shutil.which('fpcalc')
    if fpcalc is None:
        return None
    try:
        result = external_log.run(
            [fpcalc, '-raw', '-json', '-length', '120', path],
            capture_output=True, text=True, timeout=120,
        )
        data = json.loads(result.stdout)
        fp = data.get('fingerprint')
        return fp if isinstance(fp, list) else None
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError):
        return None


def _fingerprint_similarity(fp1: list[int], fp2: list[int]) -> float:
    """Return bit-match similarity [0, 1] between two chromaprint fingerprint arrays.

    Each element is a 32-bit integer; similarity is the fraction of bits that
    match across the shorter of the two arrays.  A score ≥ 0.85 indicates the
    same underlying audio track (possibly at different bitrates or sample rates).
    """
    n = min(len(fp1), len(fp2))
    if n == 0:
        return 0.0
    matching = sum(32 - bin(a ^ b).count('1') for a, b in zip(fp1[:n], fp2[:n]))
    return matching / (n * 32)


def _format_ts(seconds: float) -> str:
    """Format *seconds* as HH:MM:SS.mmm for use as an ffmpeg -ss argument."""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f'{h:02d}:{m:02d}:{s:06.3f}'


def _video_frame_hash(path: str, timestamp: str) -> bytes | None:
    """Extract a 32×32 grayscale frame at *timestamp* and return its raw pixels.

    Uses ffmpeg pipe output — no temp files needed.  Returns None if ffmpeg is
    unavailable or the timestamp is beyond the end of the video.
    """
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg is None:
        return None
    try:
        result = external_log.run(
            [ffmpeg, '-ss', timestamp, '-i', path,
             '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'gray',
             '-vf', 'scale=32:32', '-loglevel', 'error', 'pipe:1'],
            capture_output=True, timeout=30,
        )
        if result.returncode == 0 and len(result.stdout) == 32 * 32:
            return result.stdout
    except (subprocess.SubprocessError, OSError):
        pass
    return None


def _frame_similarity(h1: bytes, h2: bytes) -> float:
    """Return pixel-wise similarity [0, 1] between two raw 32×32 grayscale frames."""
    if not h1 or not h2 or len(h1) != len(h2):
        return 0.0
    total_diff = sum(abs(a - b) for a, b in zip(h1, h2))
    return 1.0 - total_diff / (255 * len(h1))


def _videos_are_similar(path_a: str, path_b: str) -> bool:
    """Return True if *path_a* and *path_b* appear to contain the same AV content.

    Three-level comparison, from cheapest to most thorough:
      1. Duration gate  — if durations differ by > 3 s the files cannot be the
                          same content.
      2. Audio fingerprint (fpcalc/chromaprint) — compares up to 120 s of audio.
                          Score ≥ 0.85 → same; score < 0.5 → different.
      3. Video frame hash (ffmpeg) — compares 32×32 grayscale frames at 10 % and
                          50 % of the shorter clip's duration.
    Falls back gracefully when tools are missing.
    """
    dur_a = _video_duration(path_a)
    dur_b = _video_duration(path_b)

    # 1. Duration gate
    if dur_a is not None and dur_b is not None:
        if abs(dur_a - dur_b) > 1.0:
            return False

    # 2. Audio fingerprint
    fp_a = _audio_fingerprint(path_a)
    fp_b = _audio_fingerprint(path_b)
    if fp_a is not None and fp_b is not None:
        sim = _fingerprint_similarity(fp_a, fp_b)
        if sim >= 0.85:
            return True
        if sim < 0.5:
            return False
        # inconclusive — fall through to frame check

    # 3. Video frame comparison
    short_dur = min(d for d in (dur_a, dur_b) if d is not None) if (dur_a or dur_b) else 60.0
    timestamps = [_format_ts(short_dur * 0.10), _format_ts(short_dur * 0.50)]
    frame_sims = []
    for ts in timestamps:
        h_a = _video_frame_hash(path_a, ts)
        h_b = _video_frame_hash(path_b, ts)
        if h_a and h_b:
            frame_sims.append(_frame_similarity(h_a, h_b))

    if frame_sims:
        return all(s >= 0.85 for s in frame_sims)

    # Fallback: trust duration alone when no AV tools are available
    return False


def _is_av_similar(new_path: str, folder: str) -> str | None:
    """Return the path of an existing video in *folder* that is AV-similar to *new_path*.

    Uses duration, audio fingerprinting (fpcalc), and video frame hashing (ffmpeg)
    in order from cheapest to most thorough.  Returns None if no similar video is
    found or the folder contains no other video files.
    """
    for f in os.listdir(folder):
        if _is_temp_file(f):
            continue
        full = os.path.join(folder, f)
        if full == new_path or not os.path.isfile(full):
            continue
        if not _is_video_filename(f):
            continue
        if _videos_are_similar(new_path, full):
            return full
    return None


# This project's own per-folder bookkeeping files -- never real downloaded
# content, so never eligible for cross-folder duplicate removal. '.manual'
# and '.consolidated' are the sharpest case: every one is an empty 0-byte
# file by convention, so ANY two of them anywhere in base_path hash
# identically and exact-match dedup would keep only the single oldest,
# silently stripping the marker (and the "don't touch this folder
# automatically" protection, or the "already consolidated" skip, it exists
# for) from every other folder that had one. '.folder_log.json' and
# '.last_action.json' are far less likely to collide (both carry
# timestamps) but belong in the same "never dedup this" category on
# principle -- it's project bookkeeping, not content.
_DEDUP_EXCLUDED_FILES = {'.manual', '.consolidated', '.links', folder_log.FILENAME, action_log.JOURNAL_FILENAME}


def _dedup_existing(base_path: str) -> int:
    """Remove exact duplicates under *base_path*.

    Every file is fingerprinted first: a '.funscript' by its actual point
    data (actions/inverted/range — see funscript_utils.funscript_data), not
    its bytes, so two copies with identical points but different JSON
    formatting or a different 'metadata' block still count as the same
    file; everything else (and a funscript that fails to parse) by a plain
    byte hash, as before.

    A multi-axis funscript is never compared file-by-file, though. A
    variant (a main script plus whichever of its own .roll/.pitch/.twist/
    .surge/.sway siblings exist, identified by folder + stem-without-axis)
    is deduped as one atomic *set*: it only counts as a duplicate of
    another variant's set when every axis it has matches that other
    variant's corresponding axis, main included. No funscript player
    associates one variant's axis file with a different variant's selected
    main script, so removing even a single axis file because it happens to
    content-match some other variant's same axis breaks the variant that
    loses it — confirmed live (Pize's "PAC BABY" (soothing)/(medium)/
    (exciting) set shares identical secondary axes across different main
    scripts; per-file matching kept only one variant's axis files and
    trashed the other variants' matching siblings, leaving them unplayable
    as multi-axis). A partial match (main matches but an axis differs, or
    vice versa, or the two sets don't carry the same axes at all) removes
    nothing from either side.

    For each set of identical files, which one is kept differs by type: a
    funscript variant keeps whichever whole set carries the richest total
    'metadata' (most non-empty fields — video_url, title, tags, ... —
    summed across its files), since the point data is identical either way
    and a richer copy is strictly more useful; everything else keeps the
    oldest (earliest mtime), same as always. Either way, all the other
    copies are moved into a '.trash' folder rather than deleted outright —
    recoverable via the undo-last-action menu option while it's still the
    most recent run, and by hand from '.trash' itself for up to
    TRASH_RETENTION_DAYS (default 14) afterward. Returns the number of
    files removed.

    This project's own per-folder bookkeeping files (_DEDUP_EXCLUDED_FILES)
    are never candidates, regardless of content — see that constant's
    comment for why '.manual' specifically would otherwise be a real bug.

    Finishes by running consolidate_packs.consolidate() over the same
    base_path, no confirmation prompt (same reasoning as the rest of this
    function) — a video whose only local funscript lives in a repost/
    collection folder elsewhere is exactly the kind of cross-folder
    redundancy plain exact-hash dedup above can't catch (different
    encodes never hash the same), so it belongs in the same "clean up
    this library" pass. Only called explicitly (the "Dedupe only" menu
    option) — nothing in this project calls _dedup_existing automatically
    anymore.
    """
    action_log.start('dedupe_only', base_path)

    purged = action_log.purge_old_trash(base_path)
    if purged:
        print(f'[dedup] purged {purged} file(s) from .trash older than TRASH_RETENTION_DAYS')

    print('\n[dedup] Cleaning temp files...')
    _cleanup_temp_files_recursive(base_path)

    print('[dedup] Scanning for duplicates...')

    # Collect all candidate files first so we can show a total count.
    candidates: list[str] = []
    _protected = creator_config.protected_paths(base_path)
    for root, dirs, files in os.walk(base_path):
        dirs.sort()
        dirs[:] = [d for d in dirs if d not in action_log.SKIP_DIRNAMES]
        creator_config.prune(_protected, root, dirs)
        for f in sorted(files):
            if _is_temp_file(f) or f in _DEDUP_EXCLUDED_FILES:
                continue
            full = os.path.join(root, f)
            if os.path.isfile(full):
                candidates.append(full)

    total = len(candidates)
    bytes_groups: dict[tuple, list[str]] = {}
    # variant_key = (folder, stem-without-axis) -- every file belonging to
    # one multi-axis variant (its main script plus whichever of its own
    # .roll/.pitch/.twist/.surge/.sway siblings exist) shares one entry
    # here: {axis_or_None: (funscript_data, path)}.
    variant_sets: dict[tuple, dict] = {}

    completed = 0
    def _hash_one(fpath: str) -> tuple[str, str, object]:
        # A .funscript is fingerprinted by its actual point data (see
        # funscript_utils.funscript_data), not its bytes, so a copy that
        # got re-touched/re-saved with reformatted JSON -- or just a
        # richer/thinner 'metadata' block -- still groups with its
        # content-identical siblings instead of surviving as a false
        # "distinct" file. Falls back to the plain byte hash for anything
        # else, and for a funscript that fails to parse -- those go through
        # 'bytes' below exactly like any other file, one at a time.
        if fpath.lower().endswith(funscript_utils.FUNSCRIPT_EXT):
            data = funscript_utils.funscript_data(fpath)
            if data is not None:
                axis = funscript_utils.axis_suffix(fpath)
                stem = Path(fpath).stem
                base_stem = stem[:-len(axis)] if axis else stem
                variant_key = (os.path.dirname(fpath), base_stem)
                return fpath, 'funscript', (variant_key, axis, data)
        return fpath, 'bytes', _file_hash(fpath, show_progress=False)

    _env_threads = os.getenv('DEDUP_THREADS', '').strip()
    verbose = os.getenv('DEDUP_VERBOSE', 'false').strip().lower() not in ('false', '0', 'no')
    max_workers = int(_env_threads) if _env_threads.isdigit() else max(1, (os.cpu_count() or 4) - 2)
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(_hash_one, f): f for f in candidates}
            try:
                for future in concurrent.futures.as_completed(futures):
                    path, kind, payload = future.result()
                    if kind == 'bytes':
                        bytes_groups.setdefault(payload, []).append(path)
                    else:
                        variant_key, axis, data = payload
                        variant_sets.setdefault(variant_key, {})[axis] = (data, path)
                    completed += 1
                    size_mb = os.path.getsize(path) / (1 << 20)
                    if verbose:
                        _clear_status()
                        print(f'  [dedup] ({completed}/{total}) {_safe(os.path.basename(path))} — {size_mb:.1f} MB', flush=True)
                    else:
                        _set_status(f'  [dedup] hashing {completed}/{total}...')
                    if completed == total:
                        _clear_status()
                        print(f'  [dedup] hashed {total} file(s)', flush=True)
            except KeyboardInterrupt:
                done      = sum(1 for f in futures if f.done())
                running   = sum(1 for f in futures if f.running())
                pending   = sum(1 for f in futures if not f.done() and not f.running())
                print(f'\n[dedup] interrupted — '
                      f'{done} done, {running} running, {pending} pending '
                      f'({completed}/{total} hashed)')
                print('[dedup] cancelling remaining tasks...')
                for f in futures:
                    f.cancel()
                raise
    except KeyboardInterrupt:
        print('[dedup] hash scan aborted.')
        return 0

    removed = 0
    try:
        # Plain byte-identical files (everything non-funscript, plus any
        # funscript that failed to parse) -- unchanged: oldest kept.
        for paths in bytes_groups.values():
            if len(paths) < 2:
                continue
            paths.sort(key=os.path.getmtime)
            keeper = paths[0]
            for dup in paths[1:]:
                print(f'  [dedup] keeping  {_safe(os.path.basename(keeper))}')
                print(f'  [dedup] removing {_safe(os.path.basename(dup))}  ({_safe(os.path.dirname(dup))})')
                try:
                    trash_dest = action_log.soft_delete(base_path, dup)
                    action_log.record('soft_delete', orig_path=dup, trash_path=trash_dest)
                    removed += 1
                except OSError as e:
                    print(f'  [dedup] could not remove: {e}')

        # Funscript variants, grouped by whole-set content fingerprint: a
        # frozenset of (axis, data) covering every axis the variant has.
        # Two variants only land in the same group when they carry the
        # exact same axes and every one of those axes matches, main
        # included -- a partial match (an axis differs, or the two variants
        # don't have the same axes at all) never merges. No funscript
        # player associates one variant's axis file with a different
        # variant's selected main script, so a per-file match here would
        # remove an axis file one surviving variant still needs -- see the
        # function docstring for the live case this replaced.
        fp_to_variants: dict[frozenset, list[tuple]] = {}
        for variant_key, axis_map in variant_sets.items():
            fingerprint = frozenset((axis, data) for axis, (data, _path) in axis_map.items())
            fp_to_variants.setdefault(fingerprint, []).append((variant_key, axis_map))

        import check_funscripts  # lazy: avoids a circular import at module load time

        def _axis_sort_key(axis):
            return (axis is not None, axis or '')

        def _variant_sort_key(entry):
            _variant_key, axis_map = entry
            richness = sum(funscript_utils.metadata_richness(p) for _d, p in axis_map.values())
            earliest = min(os.path.getmtime(p) for _d, p in axis_map.values())
            return (-richness, earliest)

        for entries in fp_to_variants.values():
            if len(entries) < 2:
                continue
            # Prefer whichever whole variant carries the most descriptive
            # metadata in total (summed across its files) -- the point data
            # is identical either way -- oldest (earliest file mtime in the
            # set) only breaks a tie.
            entries.sort(key=_variant_sort_key)
            (keeper_key, keeper_map), *losers = entries
            for loser_key, loser_map in losers:
                for axis in sorted(loser_map, key=_axis_sort_key):
                    _ldata, dup = loser_map[axis]
                    _kdata, keep = keeper_map[axis]
                    print(f'  [dedup] keeping  {_safe(os.path.basename(keep))}')
                    print(f'  [dedup] removing {_safe(os.path.basename(dup))}  ({_safe(os.path.dirname(dup))})')
                    try:
                        trash_dest = action_log.soft_delete(base_path, dup)
                        action_log.record('soft_delete', orig_path=dup, trash_path=trash_dest)
                        removed += 1
                    except OSError as e:
                        print(f'  [dedup] could not remove: {e}')

            # Every axis this variant has matched some other variant's,
            # main included -- the two are provably the same script despite
            # different variant labels (e.g. "(smooth)" and "(moderate)"),
            # so the label the keeper happens to carry no longer means
            # anything. Strip it, unless the label-free name is already
            # taken by something else (a genuinely distinct file) --
            # then leave the label in place rather than risk a collision.
            folder, base_stem = keeper_key
            clean_stem = check_funscripts._strip_variants(base_stem)
            if clean_stem != base_stem:
                for axis, (_data, path) in keeper_map.items():
                    new_name = clean_stem + (axis or '') + funscript_utils.FUNSCRIPT_EXT
                    new_path = os.path.join(folder, new_name)
                    if new_path == path:
                        continue
                    if os.path.exists(new_path):
                        print(f'  [dedup] leaving variant label on {_safe(os.path.basename(path))} '
                              f'-- {_safe(new_name)} already exists')
                        continue
                    try:
                        os.rename(path, new_path)
                        action_log.record('rename', old_path=path, new_path=new_path)
                        print(f'  [dedup] renamed {_safe(os.path.basename(path))} -> {_safe(new_name)} '
                              f'(variant label no longer meaningful)')
                    except OSError as e:
                        print(f'  [dedup] could not rename {_safe(os.path.basename(path))}: {e}')
    finally:
        action_log.finish()

    if removed:
        print(f'[dedup] done — removed {removed} duplicate(s) from {total} files scanned')
    else:
        print(f'[dedup] done — no duplicates found ({total} files scanned)')

    try:
        import consolidate_packs  # lazy: avoids a circular import at module load time
        consolidate_packs.consolidate(base_path)
    except Exception as e:
        print(f'[dedup] consolidate-packs step failed: {e}')

    try:
        import check_funscripts  # lazy, same reason as consolidate_packs above
        check_funscripts.resolve_alt_tagged_videos(base_path)
    except Exception as e:
        print(f'[dedup] alt-tagged-video cleanup step failed: {e}')

    return removed


def _update_env_file(key: str, value: str):
    """Update a key=value pair in the .env file, preserving all other lines."""
    env_path = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.env'))
    if not os.path.exists(env_path):
        return
    lines = []
    found = False
    with open(env_path, 'r', encoding='utf-8') as f:
        for line in f:
            if line.startswith(f'{key}='):
                lines.append(f'{key}={value}\n')
                found = True
            else:
                lines.append(line)
    if not found:
        lines.append(f'{key}={value}\n')
    with open(env_path, 'w', encoding='utf-8') as f:
        f.writelines(lines)


def _match_links_to_funscripts(links: list[str], funscript_paths: list[str]) -> dict[str, tuple[str, bool]]:
    """
    Fuzzy-match each link URL to the best-fitting funscript stem using token
    overlap.  Returns {link: (funscript_stem, is_real_match)}.

    Scoring: tokenise both the funscript name and the URL path (split on
    non-alphanumeric chars, ignore tokens ≤ 2 chars), then compute
    (matching tokens) / (total funscript tokens).  The funscript with the
    highest score wins; ties go to the first funscript.  If the best score
    is below 0.25 the link is left unmatched (falls back to first funscript)
    and is_real_match is False — callers can then keep the download's original
    filename instead of renaming to the funscript basename.
    """
    def tokenize(s: str) -> list[str]:
        return [t for t in re.split(r'[^a-z0-9]+', s.lower()) if len(t) > 2]

    stems = [Path(p).stem for p in funscript_paths]
    stem_tokens = {stem: set(tokenize(stem)) for stem in stems}
    fallback = stems[0]

    result: dict[str, tuple[str, bool]] = {}
    for link in links:
        url_tokens = set(tokenize(link))
        best_stem, best_score = fallback, 0.0
        for stem, fs_tokens in stem_tokens.items():
            if not fs_tokens:
                continue
            score = len(fs_tokens & url_tokens) / len(fs_tokens)
            if score > best_score:
                best_score, best_stem = score, stem
        is_real_match = best_score >= 0.25
        result[link] = (best_stem if is_real_match else fallback, is_real_match)
    return result


# Link outcomes a later run should attempt again, so they never count as "already seen".
_RETRY_STATUSES = {'failed', 'deferred_mega', 'previously_failed'}


def _previously_seen_links(folder: str) -> set[str]:
    """Return every link URL recorded by the most recent 'downloadContent'
    folder_log entry for *folder*, or an empty set if there isn't one.

    Some creators edit an existing post to append new content later instead
    of publishing a new one — e.g. Pize's monthly "collection" posts, which
    add a new mega.nz folder link each month rather than making a new post.
    A plain has_run() skip would leave those new links undiscovered forever
    once the folder's first run completes, so collect_tasks doesn't rely on
    detecting "this is an archival post" at all — it just diffs the links
    currently in description.json against what folder_log actually recorded
    last time, and only re-skips if nothing's new. Generalizes past monthly
    cadence to any creator who edits a post to add a link later, yearly or
    otherwise.
    """
    records = [r for r in folder_log.read(folder) if r.get('script') == 'downloadContent']
    if not records:
        return set()
    seen = {
        entry['url'] for entry in records[-1].get('links', [])
        if isinstance(entry, dict) and entry.get('url') and entry.get('status') not in _RETRY_STATUSES
    }
    # Every link failed last time: still a "seen" run (so the post isn't skipped outright), just one with nothing
    # settled -- a placeholder no real link can equal keeps the set non-empty.
    if not seen and records[-1].get('links'):
        seen.add('')
    return seen


def _claimed_links(folder: str) -> set[str]:
    """Every link a creator script has taken ownership of for *folder* --
    any folder_log record carrying a 'claimed_links' list (e.g. Pize's
    pixeldrain archive script claims both the post's pixeldrain links and
    its original video links once the archive content is in place). The
    normal download never fetches these again, even when forced to run for
    a creator that has a download_script (see creator_config.py) -- the
    creator script's copy is the one that's been resolution-checked.

    Only honored while the folder still carries its '.consolidated' marker
    (the creator script always sets it when claiming, and its undo removes
    it) -- folder_log itself isn't undone, so an undone claim must not keep
    blocking downloads."""
    if not os.path.exists(os.path.join(folder, '.consolidated')):
        return set()
    claimed: set[str] = set()
    for record in folder_log.read(folder):
        for url in record.get('claimed_links') or []:
            if isinstance(url, str):
                claimed.add(url)
    return claimed


def collect_tasks(base_path: str, require_funscript: bool = True,
                   ignore_consolidated: bool = False) -> tuple[list, list, list, list, list]:
    """
    Walk *base_path* looking for folders that contain a description.json and,
    when *require_funscript* is True, at least one .funscript.

    When *require_funscript* is False, folders without a funscript are still
    processed; the folder name is used as the download basename.

    Pixeldrain list URLs (/l/<id>) are automatically expanded into individual
    file URLs (/u/<file_id>) before tasks are created.

    *ignore_consolidated*: process a folder marked '.consolidated' (see
    consolidate_packs.py) anyway, instead of skipping it like every other
    '.manual' folder. Off by default — these folders were deliberately
    emptied of their own video by consolidate_packs (its script/funscripts
    now live in the pack folder instead), so re-scanning them for downloads
    is wasted work unless something upstream changed. A one-off override for
    a specific run, not a persisted setting — same convention as
    extract_variant_archives.py's ignore_manual.

    SKIP_TITLE_KEYWORDS (semicolon-separated, case-insensitive, set via .env
    or the setup wizard) skips a folder entirely, before any of the above,
    when its name contains one of the configured words/phrases -- meant for
    a creator's periodic vote/poll posts that never have a funscript and
    just clutter the library with an irrelevant video. Empty (the default)
    disables this.

    Returns (tasks, failures, many_funscripts, manual_folders, consolidated_folders).
    Unsupported domains are added to failures instead of aborting the run.
    """
    tasks = []
    failures = []
    many_funscripts = []
    manual_folders = []
    consolidated_folders = []
    skip_keywords = _get_skip_title_keywords()
    keyword_skipped = 0

    axis_suffixes = ('.surge', '.pitch', '.roll', '.twist', '.sway')

    _protected = creator_config.protected_paths(base_path)
    for root, dirs, files in os.walk(base_path):
        dirs.sort()  # visit subdirectories in alphabetical order
        dirs[:] = [d for d in dirs if d not in action_log.SKIP_DIRNAMES]
        creator_config.prune(_protected, root, dirs)
        if skip_keywords:
            hit = _matches_skip_keyword(os.path.basename(root), skip_keywords)
            if hit:
                print(f'[skip-keyword] "{hit}" matched: {_safe(os.path.basename(root))}')
                keyword_skipped += 1
                continue
        if markers.skips(files):
            # '.consolidated' (always paired with '.manual' by consolidate_
            # packs.py) marks an automated decision, not an actual person
            # having looked at the folder the way a real '.manual' does --
            # report it separately and let ignore_consolidated re-process it
            # without having to touch real '.manual' protection to do so.
            if '.consolidated' in files:
                consolidated_folders.append(root)
                if not ignore_consolidated:
                    continue
            else:
                manual_folders.append(root)
                continue
        links_file = os.path.join(root, '.links')
        has_links_file = os.path.isfile(links_file)
        # previously_seen non-empty means: this folder already completed a
        # downloadContent run, but don't skip it outright yet — the current
        # links get diffed against it further down, and only an unchanged
        # set actually skips. See _previously_seen_links().
        previously_seen: set[str] = set()
        if not has_links_file and folder_log.has_run(root, 'downloadContent'):
            previously_seen = _previously_seen_links(root)
            if not previously_seen:
                print(f'[skip] already downloaded: {_safe(os.path.basename(root))}')
                continue
        if 'description.json' not in files:
            continue

        all_funscripts = glob.glob(os.path.join(glob.escape(root), '*.funscript'))
        if all_funscripts:
            main_scripts = [fs for fs in all_funscripts
                            if not any(Path(fs).stem.endswith(s) for s in axis_suffixes)]
            if not main_scripts:
                main_scripts = all_funscripts
            if len(main_scripts) >= 3:
                many_funscripts.append({
                    'folder': root,
                    'count': len(main_scripts),
                    'funscripts': ', '.join(Path(fs).name for fs in sorted(main_scripts)),
                })
            funscript_basename = Path(main_scripts[0]).stem
        elif require_funscript:
            print(f"[SKIP] No .funscript in: {_safe(root)}")
            continue
        else:
            funscript_basename = os.path.basename(root)

        desc_path = os.path.join(root, 'description.json')
        entries = extract_link_entries_from_description(desc_path)
        links = [e['href'] for e in entries]

        if has_links_file:
            handler_filter = read_links_filter(links_file)
            before = len(links)
            links = [l for l in links if _link_matches_handler_filter(l, handler_filter)]
            print(f'  [.links] handler filter {handler_filter} — {len(links)}/{before} link(s) matched in: {_safe(os.path.basename(root))}')

        if not links:
            print(f"[SKIP] No links in: {desc_path}")
            continue

        validated_links = []
        for link in links:
            domain = get_domain(link)
            if any(domain == s or domain.endswith('.' + s) for s in SKIP_DOMAINS):
                continue  # reference/social link — nothing to download
            if domain == _EROSCRIPTS_HOST and _eroscripts_thread_id(link) is None:
                continue  # profile / category / home link -- only /t/ threads carry content
            try:
                check_domain(link)
            except UnknownDomainError:
                if _ytdlp_cmd() is not None:
                    print(f"  [yt-dlp] no dedicated handler for '{domain}' — will attempt generic extraction")
                else:
                    print(f"[ERROR] unsupported domain '{domain}': {link}")
                    print("        Install yt-dlp (pip install yt-dlp) to attempt generic extraction.")
                    failures.append({
                        'link': link,
                        'funscript_name': funscript_basename,
                        'save_directory': root,
                        'domain': domain,
                    })
                    continue

            # Expand pixeldrain list URLs into individual file URLs.
            if domain == 'pixeldrain.com' and '/l/' in urlparse(link).path:
                validated_links.extend(_expand_pixeldrain_list(link))
            else:
                validated_links.append(link)

        if not validated_links:
            continue

        claimed = _claimed_links(root)
        if claimed:
            before = len(validated_links)
            validated_links = [l for l in validated_links if l not in claimed]
            if len(validated_links) != before:
                print(f'  [claimed] {before - len(validated_links)} link(s) owned by a creator script — '
                      f'skipping in: {_safe(os.path.basename(root))}')
            if not validated_links:
                continue

        # Prefer joi.moe over its slower the-joi-database.com mirror when a
        # post links both (video and funscript links alike), then dedupe any
        # remaining same-post funscript links that are just alternate
        # versions of each other (e.g. plain vs device-specific).
        validated_links = _prefer_joimoe_mirror(validated_links)
        # Creators who title posts with a code and reuse it in the matching eroscripts thread's title: add a
        # search link for it, unless the post already links an eroscripts thread itself.
        if not any(_eroscripts_thread_id(l) for l in validated_links):
            ero_code = _eroscripts_code_for_folder(
                os.path.basename(root), creator_config.get(root, 'eroscripts_title_search', False))
            if ero_code:
                print(f'  [eroscripts] post code {ero_code} — will look up its eroscripts thread')
                validated_links.append(_eroscripts_search_url(ero_code))
        link_paragraph_text = _extract_link_paragraph_text(desc_path)
        validated_links = _prefer_marked_funscript_links(validated_links, link_paragraph_text)
        if not validated_links:
            continue

        # This folder already completed a downloadContent run, but the post
        # has since gained links that weren't there before (e.g. Pize's
        # monthly collection posts get a new month's mega folder link
        # appended in place) — only the genuinely new ones need downloading.
        if previously_seen:
            new_links = [l for l in validated_links if l not in previously_seen]
            if not new_links:
                print(f'[skip] already downloaded: {_safe(os.path.basename(root))}')
                continue
            print(f'  [recheck] {len(new_links)} new link(s) since last run in: {_safe(os.path.basename(root))}')
            validated_links = new_links

        # mega.nz links may be password-protected. The password is usually in the
        # link's own text (button label), but not every creator puts it there —
        # fall back to searching the whole post body, and if it's genuinely not
        # in the post at all, fall back further to the creator's configured
        # Discord channel (see discord_passwords.py / creator_profiles.py).
        mega_links = [l for l in validated_links if _is_mega_domain(l)]
        if mega_links:
            entry_text_by_href = {e['href']: e['text'] for e in entries}
            full_text: str | None = None
            creator_key = os.path.basename(os.path.normpath(base_path)).strip().lower()
            for link in mega_links:
                pw = _extract_mega_password(entry_text_by_href.get(link, ''))
                if not pw:
                    if full_text is None:
                        full_text = extract_description_text(desc_path)
                    pw = _extract_mega_password(full_text)
                if not pw:
                    pw = _fetch_discord_password_cached(creator_key)
                if pw:
                    _mega_link_passwords[link] = pw

        # Download mega/pixeldrain/yandex-disk links first -- see
        # _PRIORITY_DOWNLOAD_DOMAINS for why.
        validated_links.sort(key=lambda l: 0 if _is_priority_download_domain(l) else 1)

        # Always download every link using its original filename.
        # Funscript-to-video matching is handled separately by check_funscripts.py.
        tasks.append({
            'folder': root,
            'basename': funscript_basename,
            'links': validated_links,
        })

    if keyword_skipped:
        print(f'[skip-keyword] {keyword_skipped} folder(s) skipped (SKIP_TITLE_KEYWORDS match)')

    return tasks, failures, many_funscripts, manual_folders, consolidated_folders


def _write_playlist(base_path: str, newly_downloaded: list[str] | None = None):
    """
    Scan *base_path* recursively for video files and write full_folder_playlist.m3u8.
    Files are sorted newest-first by modification time so the most recently
    downloaded videos appear at the top when opened in a media player.
    Temp files and the playlist itself are excluded.

    If *newly_downloaded* is provided, also write new_media_playlist.m3u8 containing
    only those files (in the same newest-first order).
    """
    def _write_m3u8(path: str, video_paths: list[str]):
        with open(path, 'w', encoding='utf-8') as fp:
            fp.write('#EXTM3U\n')
            for video_path in video_paths:
                title = Path(video_path).stem
                rel_path = os.path.relpath(video_path, base_path).replace('\\', '/')
                fp.write(f'#EXTINF:-1,{title}\n')
                fp.write(f'{rel_path}\n')

    video_files = []
    for root, dirs, files in os.walk(base_path):
        dirs[:] = [d for d in dirs if d not in action_log.SKIP_DIRNAMES]
        for f in files:
            # Skip temp files left by handlers
            if Path(f).stem.endswith('_temp'):
                continue
            full_path = os.path.join(root, f)
            if _is_video_filename(f):
                video_files.append(full_path)

    if not video_files:
        return

    # Newest downloads first
    video_files.sort(key=lambda p: os.path.getmtime(p), reverse=True)

    playlist_path = os.path.join(base_path, 'full_folder_playlist.m3u8')
    _write_m3u8(playlist_path, video_files)
    print(f'\nPlaylist updated ({len(video_files)} videos): {playlist_path}')

    if newly_downloaded:
        new_sorted = sorted(
            (p for p in newly_downloaded if os.path.exists(p)),
            key=lambda p: os.path.getmtime(p),
            reverse=True,
        )
        if new_sorted:
            new_path = os.path.join(base_path, 'new_media_playlist.m3u8')
            _write_m3u8(new_path, new_sorted)
            print(f'New-downloads playlist ({len(new_sorted)} videos): {new_path}')


def _reports_dir(base_path: str) -> str:
    """Return (and create) the _reports subfolder inside base_path."""
    d = os.path.join(base_path, '_reports')
    os.makedirs(d, exist_ok=True)
    return d


class _RecordingList(list):
    """A failure/uncertain list that records each row in the library database the moment it is added, so a run
    that is killed loses nothing and no end-of-run write has to remember to happen."""

    def __init__(self, base_path: str, kind: str, rows=()):
        super().__init__()
        self._base, self._kind = base_path, kind
        self.extend(rows)

    def append(self, row):
        row.setdefault('filename', 'unknown')
        super().append(row)
        report_store.record_rows(self._base, [row], self._kind)

    def extend(self, rows):
        for row in rows:
            self.append(row)


def _record_failures(base_path: str, failures: list):
    """Record failed download entries in the library database (report_store)."""
    if not failures:
        return
    for row in failures:
        row.setdefault('filename', 'unknown')
    n = report_store.record_rows(base_path, failures, 'failed')
    print(f"\nFailed downloads ({len(failures)}) recorded in the library database ({n} stored).")


def _write_mega_error6_csv(base_path: str, mega_error6: list, report: str = 'mega_error6'):
    """Store mega.nz links that failed with exit 6 as the *report* report. Replaced every run, so a run without any
    leaves the report empty instead of showing an old run's links."""
    for row in mega_error6:
        row.setdefault('filename', 'unknown')
    report_store.replace_report(base_path, report, mega_error6)
    if mega_error6:
        print(f"\nMEGA error-6 links ({len(mega_error6)}) recorded in the library database (report '{report}').")


def _write_scan_reports(base_path: str, many_funscripts: list, manual_folders: list, consolidated_folders: list,
                        ignored: bool, prebuilt: bool) -> None:
    """Store what a full scan found (folders with many funscripts, skipped .manual / .consolidated folders), replacing
    the last scan's lists even when they are now empty. A run handed prebuilt tasks (funscript metadata, flagged
    collections) did no such scan and passes empty lists, so it must leave the real ones alone."""
    if prebuilt:
        return
    _write_many_funscripts_csv(base_path, many_funscripts)
    _write_manual_folders(base_path, manual_folders)
    _write_consolidated_folders(base_path, consolidated_folders, ignored)


def _write_manual_folders(base_path: str, manual_folders: list):
    """Print the .manual folders the scan skipped and keep the list as the 'manual_folders' report."""
    report_store.replace_report(base_path, 'manual_folders', [{'folder': p} for p in manual_folders])
    if not manual_folders:
        return
    print(f"\nSkipped {len(manual_folders)} manual folder(s):")
    for path in manual_folders:
        print(f"  {path}")


def _write_consolidated_folders(base_path: str, consolidated_folders: list, ignored: bool):
    """Keep the '.consolidated' folders (see consolidate_packs.py) as the 'consolidated_folders' report -- separate
    from manual_folders since these were skipped because an automated decision emptied them, not because a person
    handled them the way a real '.manual' folder implies."""
    report_store.replace_report(base_path, 'consolidated_folders', [{'folder': p} for p in consolidated_folders])
    if not consolidated_folders:
        return
    verb = 're-checked anyway' if ignored else 'skipped'
    print(f"\n{verb.capitalize()} {len(consolidated_folders)} previously-consolidated folder(s)")


def _write_many_funscripts_csv(base_path: str, many_funscripts: list):
    """Store folders with 3+ main funscripts as the 'many_funscripts' report (replaced every full scan)."""
    report_store.replace_report(base_path, 'many_funscripts', many_funscripts)
    if many_funscripts:
        print(f"\nFolders with 3+ funscripts ({len(many_funscripts)}) recorded in the library database.")


_FOLDER_TITLE_RE = re.compile(r'^\[\d+]\s+\d{4}-\d{2}-\d{2}\s+(.+)$')

# Thresholds for routing failed links when a matching video is already present.
_MATCH_CONFIDENT  = 0.50   # skip failure entirely — content is clearly there
_MATCH_UNCERTAIN  = 0.25   # route to uncertain CSV — possible match but unsure


def _folder_title_tokens(folder: str) -> set[str]:
    """Return the tokenised title words from a Patreon folder name.

    Folder names are expected in the form '[id] YYYY-MM-DD Title text'.
    Returns an empty set when the format doesn't match or yields no tokens.
    """
    m = _FOLDER_TITLE_RE.match(os.path.basename(folder))
    if not m:
        return set()
    return {t for t in re.split(r'[^a-z0-9]+', m.group(1).lower()) if len(t) > 2}


def _best_video_match(folder: str) -> tuple[str, float]:
    """Find the existing video in *folder* whose stem best matches the folder title.

    Returns (filename, score).  Score is (overlapping tokens) / (title tokens).
    Requires at least 2 token matches to avoid false positives on short titles
    (e.g. collection posts whose title contains only a creator name).
    Returns ('', 0.0) when no usable match is found.
    """
    title_tokens = _folder_title_tokens(folder)
    if not title_tokens:
        return '', 0.0

    best_file, best_score = '', 0.0
    try:
        for fname in os.listdir(folder):
            if _is_temp_file(fname) or not _is_video_filename(fname):
                continue
            if not os.path.isfile(os.path.join(folder, fname)):
                continue
            stem_tokens = {t for t in re.split(r'[^a-z0-9]+',
                           Path(fname).stem.lower()) if len(t) > 2}
            overlap = len(title_tokens & stem_tokens)
            if overlap < 2:
                continue
            score = overlap / len(title_tokens)
            if score > best_score:
                best_score, best_file = score, fname
    except OSError:
        pass

    return best_file, best_score


# The settings recorded with every run's statistics (never a secret: only these named, behaviour-shaping ones).
_RUN_SETTINGS = ('MAX_RESOLUTION', 'SKIP_KNOWN_FAILURES', 'MEGA_RETRY_MINUTES', 'MEGA_MAX_WAIT_MINUTES', 'BROWSER_HEADLESS',
                 'BROWSER_PERSISTENT_PROFILE', 'PROTECT_AV1', 'FORCE_RERUN', 'SKIP_TITLE_KEYWORDS', 'RELAY_MEMORY_MB',
                 'RELAY_PREFETCH', 'RELAY_PREFETCH_MAX_MB', 'RELAY_WAIT_AHEAD_MB', 'RELAY_STALL_SECONDS')

# Set by find_and_download while its browser is up: reads what that (logged-in) browser is showing for a failed link
# on a gated site -- it never navigates, the handler already loaded the page.
_probe_browser = None

# What the failing attempt itself learned about the link (link_probe.Verdict), set by the handler that saw the
# server's answer and consumed by _triage_failure. Reset before every link, so there is never an extra request.
_last_failure: 'link_probe.Verdict | None' = None


def _note_failure(verdict) -> None:
    global _last_failure
    _last_failure = verdict


def _http_error_value(e: urllib.error.HTTPError, key: str) -> str | None:
    """The `key` string of a JSON error body (pixeldrain `value`, Yandex `error`). The body may already have been
    consumed by fetch_diagnostics, which keeps it as body_bytes."""
    raw = getattr(e, 'body_bytes', None)
    if raw is None:
        try:
            raw = e.read()
        except Exception:
            raw = b''
    try:
        value = json.loads(raw.decode('utf-8', 'replace')).get(key)
    except (ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None


def _apply_failure_verdict(entry: dict) -> None:
    """Put what the failed attempt learned (reason, HTTP status, permanently dead?) on the failure row. A gated
    site's answer comes from the logged-in browser's current page and outranks the attempt's own, which for those
    sites may have been made without the user's login. No request is made here."""
    verdict = _last_failure
    if _probe_browser is not None and link_probe.is_gated(entry.get('link', '')):
        verdict = _probe_browser(entry['link']) or verdict
        if verdict is not None and verdict is _last_failure and verdict.permanent:
            verdict = verdict._replace(permanent=False)    # an answer given without the login is never proof
    if verdict is not None:
        entry['reason'], entry['http_status'], entry['permanent'] = verdict.reason, verdict.http_status, verdict.permanent


def _triage_failure(entry: dict, folder: str,
                    failures: list, uncertain: list) -> None:
    """Route a failed-download entry to the appropriate list.

    Checks whether a video already present in *folder* plausibly matches the
    folder title:
      - score >= _MATCH_CONFIDENT : content is likely already downloaded — drop
      - score >= _MATCH_UNCERTAIN : possible match — add to *uncertain*
      - otherwise                 : genuine failure — add to *failures*
    """
    fetch_diagnostics.log_link_failure(entry)
    matched_file, score = _best_video_match(folder)
    if score >= _MATCH_CONFIDENT:
        print(f'  [skip-fail] existing video "{_safe(matched_file)}" '
              f'matches folder title ({int(score * 100)}%) — not logged as failure')
        return
    _apply_failure_verdict(entry)
    if entry.get('permanent'):
        print(f'  [dead-link] {entry.get("reason")} ({entry.get("http_status")}) -- will not be retried')
    if score >= _MATCH_UNCERTAIN:
        print(f'  [uncertain] existing video "{_safe(matched_file)}" '
              f'may match ({int(score * 100)}%) — logged for manual review')
        uncertain.append({**entry, 'matched_video': matched_file,
                          'match_score': round(score, 3)})
        return
    failures.append(entry)


def _find_existing_by_hash(folder: str, file_hash: str, exclude: str) -> str | None:
    """Return the path of any file in *folder* whose SHA-256 matches *file_hash*.

    *exclude* is the path of the newly-downloaded temp file so it is not
    compared against itself.
    """
    for f in os.listdir(folder):
        full = os.path.join(folder, f)
        if full == exclude or not os.path.isfile(full) or _is_temp_file(f):
            continue
        if _file_hash(full) == file_hash:
            return full
    return None


def _extract_archive_inline(saved_path: str, creator_key: str, base_path: str) -> None:
    """Extract *saved_path* (a just-downloaded password-protected variant
    archive, see _VARIANT_ARCHIVE_EXTS) right now, in place, instead of
    leaving it for a later, separate extract_variant_archives.py run.

    Why inline: a bundled video (see extract_variant_archives.py's own
    docstring for that shape) needs to actually be sitting in the folder,
    not still zipped up, before the existing AV-similarity check further up
    this loop can compare it against a *later* link's own video in the same
    task and keep whichever fits MAX_RESOLUTION better — deferring
    extraction to after every link in the task has already downloaded would
    let a redundant lower-quality copy sit around instead of ever being
    compared. Lazy-imports extract_variant_archives (avoids a circular
    import at module load time, same reason discord_passwords does it
    lazily). Any failure here is non-fatal — the archive stays on disk
    exactly as _save_downloaded left it, extractable normally by a later
    manual run (menu option 4) same as always.
    """
    try:
        import extract_variant_archives
        extract_variant_archives.extract_one(saved_path, creator_key, base_path)
    except Exception as e:
        print(f'  [extract] inline extraction failed for {_safe(os.path.basename(saved_path))}: {e}')


def _save_downloaded(downloaded: str, folder: str,
                     newly_downloaded: list[str],
                     original_name: str | None = None) -> str | None:
    """Hash *downloaded*, check for duplicates, then move into place.

    The file is kept under its own download name — no renaming to funscript
    basenames is performed.  Use original_name when the file on disk is still a
    temp/partial name and the real name is known from headers or a global.

    Checks (in order):
      1. Session hashes — same content already saved this run.
      2. Any file in *folder* with the same hash — catches duplicates.
      3. Name collision with different content — saved as [alt2], [alt3], etc.

    Returns the path the file was actually saved to (its own name, or an
    '[altN]'-tagged one on a name collision — see 3 above), or None if it was
    a duplicate and removed instead. Always removes *downloaded* if the
    content is a duplicate.
    """
    new_hash = _file_hash(downloaded)

    ext = os.path.splitext(downloaded)[1]
    if original_name:
        dest_stem = Path(original_name).stem
        dest_name = _truncate_filename(dest_stem + ext)
    else:
        dest_name = _truncate_filename(os.path.basename(downloaded))
    dest_path = os.path.join(folder, dest_name)

    # --- 1. session-level dedup ---
    if new_hash in _session_hashes:
        prior = _session_hashes[new_hash]
        print(f'  [SKIP] identical to already-downloaded file: {_safe(os.path.basename(prior))}')
        os.remove(downloaded)
        return None

    # --- 2. folder-level dedup ---
    existing_match = _find_existing_by_hash(folder, new_hash, exclude=downloaded)
    if existing_match:
        os.remove(downloaded)
        print(f'  [SKIP] identical file already on disk: {_safe(os.path.basename(existing_match))}')
        _session_hashes[new_hash] = existing_match
        return None

    # --- 3. name collision with different content — keep both ---
    if os.path.exists(dest_path):
        counter = 2
        stem_base, ext2 = os.path.splitext(dest_name)
        while True:
            alt_name = _truncate_filename(f'{stem_base} [alt{counter}]{ext2}')
            alt_path = os.path.join(folder, alt_name)
            if not os.path.exists(alt_path):
                break
            counter += 1
        os.rename(downloaded, alt_path)
        print(f'  Saved as: {_safe(alt_name)} (name collision with different content)')
        _session_hashes[new_hash] = alt_path
        newly_downloaded.append(alt_path)
        action_log.record('copy', dst=alt_path)
        return alt_path

    os.rename(downloaded, dest_path)
    print(f'  Saved as: {_safe(dest_name)}')
    _session_hashes[new_hash] = dest_path
    newly_downloaded.append(dest_path)
    action_log.record('copy', dst=dest_path)
    return dest_path


# ---------------------------------------------------------------------------
# Progress tracking — lets the user resume after a crash or interruption.
# ---------------------------------------------------------------------------

class ProgressTracker:
    """Persist per-link download progress (in the library database) so an interrupted run can resume.

    A link is written as soon as it is "completed": successfully downloaded, found to be a duplicate/AV-similar
    file, or pre-checked as already present -- i.e. it does not need to be attempted again.  Genuine failures are
    NOT marked done, so a post that is still being worked on retries them.

    A post (folder) is also recorded once every one of its links has been attempted.  A resume then skips that
    post outright, failed links and all, instead of re-fetching the failures: they are already in the link
    outcomes table (report_store), so the reports still list them.  Posts are retried by the next fresh run,
    which starts a new session.
    """

    def __init__(self, base_path: str):
        self._base = base_path
        self._done: dict[str, set[str]] = {}   # folder -> set of completed link URLs
        self._processed: set[str] = set()      # folders whose links were all attempted
        self._done, self._processed = report_store.progress_load(base_path)

    def has_progress(self) -> bool:
        return bool(self._done or self._processed)

    def is_done(self, folder: str, link: str) -> bool:
        return link in self._done.get(folder, set())

    def mark_done(self, folder: str, link: str):
        self._done.setdefault(folder, set()).add(link)
        report_store.progress_mark(self._base, folder, link)

    def is_folder_done(self, folder: str) -> bool:
        return folder in self._processed

    def mark_folder_done(self, folder: str):
        self._processed.add(folder)
        report_store.progress_mark(self._base, folder)

    def clear(self):
        self._done = {}
        self._processed = set()
        report_store.progress_clear(self._base)


def _load_known_failures(base_path: str) -> set[str]:
    """URLs listed as failed in the library database, for fast membership checks during download."""
    return report_store.failed_links(base_path)


def collect_tasks_from_funscript_metadata(base_path: str) -> tuple[list, list]:
    """Walk *base_path* for folders whose .funscript files carry a source video
    URL in their own metadata.video_url field (the "metadata" object every
    OpenFunscripter-style .funscript already has — creator/title/performers/
    tags/video_url/... — populated or not) but have no video on disk yet.

    Unlike collect_tasks() this never reads description.json — the funscript
    is the only source of truth here — so it works for scripts that showed up
    some other way (a bare .funscript a creator posted with no description
    link at all, one hand-placed, ...), which is the whole point: some
    creators are only just starting to fill this field in on request, and
    won't necessarily also post the same link elsewhere in the post body.

    A folder already holding a video is skipped outright — nothing to fetch,
    regardless of what any of its funscripts' metadata says. So is one
    folder_log already has a completed run of this same collector for
    (script name 'downloadFromFunscriptMetadata' — a distinct name from
    'downloadContent's own tracking, so the two don't shadow each other).

    Returns (tasks, failures) — same shape as collect_tasks()'s first two
    return values (folders with >1 funscript or a .manual marker aren't
    relevant here, so there's no many_funscripts/manual_folders equivalent).
    """
    axis_suffixes = ('.surge', '.pitch', '.roll', '.twist', '.sway')  # keep in sync with collect_tasks()
    tasks = []
    failures = []

    _protected = creator_config.protected_paths(base_path)
    for root, dirs, files in os.walk(base_path):
        dirs.sort()
        dirs[:] = [d for d in dirs if d not in action_log.SKIP_DIRNAMES]
        creator_config.prune(_protected, root, dirs)
        if markers.skips(files):
            continue
        if folder_log.has_run(root, 'downloadFromFunscriptMetadata'):
            continue
        if any(_is_video_filename(f) for f in files):
            continue  # already has a video -- nothing to do regardless of metadata

        funscripts = sorted(f for f in files if f.lower().endswith('.funscript'))
        if not funscripts:
            continue

        urls: set[str] = set()
        for fs in funscripts:
            try:
                with open(os.path.join(root, fs), 'r', encoding='utf-8') as fh:
                    data = json.load(fh)
            except (OSError, json.JSONDecodeError):
                continue
            video_url = (data.get('metadata') or {}).get('video_url', '')
            if isinstance(video_url, str) and video_url.strip():
                urls.add(video_url.strip())
        if not urls:
            continue

        main_scripts = [fs for fs in funscripts if not any(Path(fs).stem.endswith(s) for s in axis_suffixes)]
        basename = Path((main_scripts or funscripts)[0]).stem

        validated_links = []
        for link in sorted(urls):
            domain = get_domain(link)
            try:
                check_domain(link)
            except UnknownDomainError:
                if _ytdlp_cmd() is not None:
                    print(f"  [yt-dlp] no dedicated handler for '{domain}' — will attempt generic extraction")
                else:
                    print(f"[ERROR] unsupported domain '{domain}': {link}")
                    failures.append({'link': link, 'funscript_name': basename,
                                     'save_directory': root, 'domain': domain})
                    continue
            validated_links.append(link)

        if not validated_links:
            continue

        print(f'  [funscript-metadata] {_safe(basename)}: {len(validated_links)} video URL(s) found, no video on disk')
        tasks.append({'folder': root, 'basename': basename, 'links': validated_links})

    return tasks, failures


def find_and_download_from_funscript_metadata(
        base_path: str, *, resume: bool | None = None, auto_confirm: bool | None = None) -> None:
    """Entry point for the 'download from funscript URL metadata' menu option —
    builds tasks via collect_tasks_from_funscript_metadata() and runs them
    through the normal find_and_download() engine (same domain handlers, same
    retry/AV-similarity/quality-replace logic, same undo/progress-resume
    support), just tagged with its own script name and report filenames so it
    never overwrites — or gets confused with — the regular download run's.

    *resume*/*auto_confirm*: passed straight through to find_and_download()
    (there's no require_funscript prompt here — tasks are always prebuilt)."""
    folder_log.ensure_library(base_path)
    tasks, failures = collect_tasks_from_funscript_metadata(base_path)
    if not tasks:
        print("No funscripts with a usable video_url and no existing video found.")
        _record_failures(base_path, failures)
        return
    find_and_download(
        base_path, tasks=tasks, failures=failures,
        script_name='downloadFromFunscriptMetadata',
        report_suffix='_funscript_metadata',
        resume=resume, auto_confirm=auto_confirm,
    )


def _run_flagged_collection_redownloads(base_path: str, entries: list[dict],
                                         *, resume: bool | None, auto_confirm: bool | None) -> None:
    """Attempt every queued collection_redownload_queue entry as its own
    download task, through the same prebuilt-task find_and_download() path
    find_and_download_from_funscript_metadata() already uses (same domain
    handlers, same AV-similarity + quality-replace logic that naturally
    decides whether the freshly-fetched copy actually beats what's already
    sitting in that folder — no new download or replace logic needed here).

    Each entry becomes its own task (folder + single link, basename = the
    stem it was flagged under) rather than grouping by folder, since several
    stems from the same collection folder can be queued independently.

    Every attempted entry is removed from the queue once this returns,
    success or failure alike — a failure can still be re-flagged by a later
    extraction run finding the video still under target; this function only
    tracks "was it offered and attempted", not "did it succeed"."""
    tasks = [{'folder': e['folder'], 'basename': e['stem'], 'links': [e['video_url']]} for e in entries]
    print(f'\n[collection-queue] attempting {len(tasks)} flagged collection redownload(s)...')
    find_and_download(
        base_path, tasks=tasks, failures=[],
        script_name='downloadFlaggedCollection', report_suffix='_flagged_collection',
        resume=resume, auto_confirm=auto_confirm,
    )
    collection_redownload_queue.remove(base_path, {(e['folder'], e['stem']) for e in entries})


def normal_process_forced(base_path: str, force_normal: bool | None, interactive: bool,
                          what: str = 'download') -> tuple[bool, str | None]:
    """(forced, script_id) for a creator whose creator_config.json names a
    download_script. script_id None means no download_script is configured
    -- the normal process just runs, as always. Otherwise the normal
    process only runs when forced: explicitly via *force_normal*, by typing
    'force' at the prompt (interactive), or via the config's
    force_normal_download (unattended). Shared by find_and_download and
    extract_variant_archives.scan_and_extract."""
    sid = creator_config.download_script(base_path)
    if not sid:
        return True, None
    if force_normal is not None:
        return force_normal, sid
    if interactive:
        print(f'\nThis creator uses the custom download script "{sid}" (creator_config.json) — '
              f'the normal {what} is disabled for it so it can\'t undo that script\'s work.')
        ans = input("Press Enter to run the custom script instead, or type 'force' to run the "
                    f"normal {what} anyway: ").strip().lower()
        return ans == 'force', sid
    return bool(creator_config.get(base_path, 'force_normal_download', False)), sid


def _run_download_script(base_path: str, force_normal: bool | None, auto_confirm: bool | None,
                         script_options: dict | None) -> bool:
    """Run the creator's download_script instead of the normal download, if
    one is configured and the normal download isn't forced. Returns True if
    the normal download must not run (the script ran, or couldn't be found
    -- a misconfigured creator never silently falls back to the normal
    process it was configured to avoid)."""
    interactive = auto_confirm is None
    forced, sid = normal_process_forced(base_path, force_normal, interactive)
    if sid is None:
        return False
    if forced:
        print(f'[download-script] normal download forced despite "{sid}".')
        return False
    import creator_scripts_menu
    module = creator_scripts_menu.load(sid)
    if module is None:
        print(f'[download-script] "{sid}" (from creator_config.json) not found in scripts/creator_scripts/ '
              '— not running the normal download either. Fix the config or force the normal download.')
        return True
    print(f'[download-script] running "{sid}" instead of the normal download...\n')
    creator_scripts_menu.run_plugin(module, base_path, None if interactive else (script_options or {}))
    return True


def find_and_download(base_path: str, tasks: list | None = None, failures: list | None = None,
                       script_name: str = 'downloadContent', report_suffix: str = '',
                       *, require_funscript: bool | None = None, resume: bool | None = None,
                       auto_confirm: bool | None = None, ignore_consolidated: bool | None = None,
                       redownload_flagged: bool | None = None, force_normal: bool | None = None,
                       script_options: dict | None = None):
    """*tasks*/*failures*: pre-built task list (collect_tasks()'s return shape)
    to run instead of scanning description.json — used by
    find_and_download_from_funscript_metadata(). None (the default) collects
    tasks the normal way, prompting for require_funscript first.
    *script_name*/*report_suffix*: what to stamp folder_log entries and
    report filenames with, so a non-default caller's output doesn't overwrite
    or get confused with the regular download run's.

    *require_funscript*/*resume*/*auto_confirm*/*ignore_consolidated*/
    *redownload_flagged*: bypass this function's prompts (require_funscript,
    ignore_consolidated and redownload_flagged only apply when *tasks* isn't
    prebuilt) when given (True/False) instead of asking interactively. Each
    left as None (the default) still prompts exactly as before —
    redownload_flagged only actually prompts when collection_redownload_queue
    has something queued for *base_path* (see extract_variant_archives.py's
    _handle_bulk_collection), defaulting to not asking (and not running)
    when the queue is empty. Used by run_unattended.py to run this step with
    no prompts at all.

    *force_normal*/*script_options*: when the creator's creator_config.json
    names a download_script (see creator_config.py), the normal download
    doesn't run at all -- that creator script runs instead (see
    _run_download_script). *force_normal* True runs the normal download
    anyway; None asks interactively, or (unattended, i.e. *auto_confirm*
    given) follows the config's force_normal_download. *script_options* is
    handed to the creator script for an unattended run.
    """
    folder_log.ensure_library(base_path)
    prebuilt = tasks is not None
    if not prebuilt and _run_download_script(base_path, force_normal, auto_confirm, script_options):
        return
    flagged_entries: list[dict] = []
    if not prebuilt:
        if require_funscript is None:
            ans = input("Download even without a funscript file? (y/n, default n): ").strip().lower()
            require_funscript = ans != 'y'
        if ignore_consolidated is None:
            ans = input(
                "Re-check folders already consolidated by pack consolidation? "
                "(y/n, default n): "
            ).strip().lower()
            ignore_consolidated = ans == 'y'
        flagged_entries = collection_redownload_queue.load(base_path)
        if flagged_entries and redownload_flagged is None:
            ans = input(
                f"Found {len(flagged_entries)} flagged collection video(s) below your "
                "resolution target — try to download better copies now? (y/n, default n): "
            ).strip().lower()
            redownload_flagged = ans == 'y'

    # Load known failures so they can be skipped (SKIP_KNOWN_FAILURES=true).
    skip_known = os.getenv('SKIP_KNOWN_FAILURES', 'false').strip().lower() not in ('false', '0', 'no')
    known_failure_links: set[str] = set()
    if skip_known:
        known_failure_links = _load_known_failures(base_path)
        if known_failure_links:
            print(f'[skip-known-failed-url] {len(known_failure_links)} previously-failed link(s) will be skipped.')
    # Links proven dead for good (taken down) are never worth another attempt, whatever SKIP_KNOWN_FAILURES says.
    known_dead = report_store.known_dead_links(base_path)
    if known_dead:
        known_failure_links |= known_dead
        print(f'[skip-dead-url] {len(known_dead)} permanently dead link(s) will be skipped.')
    # Rate-limited links wait for their retry time; asking MEGA again before it only extends the block.
    cooling = report_store.cooling_down_links(base_path)
    if cooling:
        known_failure_links |= cooling
        print(f'[skip-cooling-down] {len(cooling)} rate-limited link(s) are not due for a retry yet.')

    if prebuilt:
        failures = failures or []
        many_funscripts: list = []
        manual_folders: list = []
        consolidated_folders: list = []
    else:
        tasks, failures, many_funscripts, manual_folders, consolidated_folders = collect_tasks(
            base_path, require_funscript=require_funscript, ignore_consolidated=bool(ignore_consolidated))
    failures = _RecordingList(base_path, 'failed', failures)
    _write_scan_reports(base_path, many_funscripts, manual_folders, consolidated_folders,
                        bool(ignore_consolidated), prebuilt)

    if not tasks:
        print("No valid download tasks found.")
        if flagged_entries and redownload_flagged:
            _run_flagged_collection_redownloads(base_path, flagged_entries, resume=resume, auto_confirm=auto_confirm)
        return

    tracker = ProgressTracker(base_path)
    if tracker.has_progress():
        if resume is None:
            ans = input(
                '\nA previous session was interrupted. Resume where it left off? '
                '(y/n, default y): '
            ).strip().lower()
            resume_it = ans != 'n'
        else:
            resume_it = resume
        if not resume_it:
            tracker.clear()
            print('Starting fresh — all links will be re-attempted.')
        else:
            print('Resuming previous session — completed links will be skipped.')

    print(f"\nFound {len(tasks)} folder(s) to process:")
    for t in tasks:
        print(f"  {_safe(t['basename'])}" + (' [already processed]' if tracker.is_folder_done(t['folder']) else ''))
        for link in t['links']:
            status = ' [done]' if tracker.is_done(t['folder'], link) else ''
            print(f"    -> {link}{status}")

    if auto_confirm is None:
        confirm = input("\nProceed with downloads? (y/n): ").strip().lower() == 'y'
    else:
        confirm = auto_confirm
    if not confirm:
        print("Aborted.")
        if flagged_entries and redownload_flagged:
            _run_flagged_collection_redownloads(base_path, flagged_entries, resume=resume, auto_confirm=auto_confirm)
        return

    # Becomes the undo target once anything actually gets saved below, via
    # _save_downloaded()'s and the AV-replace block's action_log.record() calls.
    action_log.start(script_name, base_path)

    recorder = run_stats.RunRecorder(
        base_path, script_name, version=run_stats.code_version(__file__),
        settings={k: os.getenv(k, '') for k in _RUN_SETTINGS if os.getenv(k) is not None})
    recorder.start()
    run_error: BaseException | None = None

    # Same convention as collect_tasks' mega-password lookup and
    # extract_variant_archives.py itself: the lowercased top-level scanned
    # folder name, since description.json carries no creator field of its own.
    creator_key = os.path.basename(os.path.normpath(base_path)).strip().lower()

    driver = setup_driver(tasks[0]['folder'])

    global _probe_browser
    # `driver` is rebound when the browser is restarted, so the closure reads whichever one is current.
    _probe_browser = lambda url: link_probe_browser.verdict_from_current_page(driver, url)

    # State tracked so KeyboardInterrupt can finish/clean the active download.
    current_folder: str = tasks[0]['folder']
    current_before_files: set[str] = set()

    newly_downloaded: list[str] = []
    uncertain: list[dict] = _RecordingList(base_path, 'uncertain')
    mega_error6: list[dict] = []
    link_statuses: dict[str, dict[str, str]] = {}  # folder → {url → status}
    total = len(tasks)
    global _last_fetch_original_name, _last_download_skipped
    completed_cleanly = False
    interrupted_run = False

    def _link_outcome(folder_: str, url_: str) -> str | None:
        return link_statuses.get(folder_, {}).get(url_)

    def _run_counts() -> dict:
        statuses = [st for per in link_statuses.values() for st in per.values()]
        count = statuses.count
        return {'tasks': total, 'links_seen': len(statuses),
                'downloaded': count('downloaded') + count('replaced_better_quality'),
                'duplicates': count('skipped_duplicate') + count('skipped_av_similar'),
                'failed': count('failed'), 'deferred': count('deferred_mega'),
                'skipped': count('previously_done') + count('skipped_known_failure'),
                'bytes_saved': sum(os.path.getsize(p) for p in newly_downloaded if os.path.isfile(p))}

    recorder.counts_fn = _run_counts

    def _protected() -> set[str]:
        """Absolute paths of everything successfully saved so far this run --
        passed to every _cleanup_temp_files() call below so it can never
        delete a file just because its (possibly ugly) real name happens to
        look like a temp file. See _cleanup_temp_files' own docstring."""
        return {os.path.abspath(p) for p in newly_downloaded}

    mega_worker: _MegaWorker | None = None

    def _leave_mega_for_later(jobs: list[dict]) -> None:
        """Note rate-limited links the worker never got to as retryable failures with the time they are due, so
        the next run skips them until then and retries them after."""
        due = _iso_time(max(_mega_cooldown.until(), time.time()))
        for job in jobs:
            failures.append({'link': job['link'], 'funscript_name': job['basename'], 'filename': 'unknown',
                             'save_directory': job['download_dir'], 'domain': 'mega.nz',
                             'reason': 'mega_too_many_requests', 'http_status': -_MEGA_RATE_LIMIT_EXIT,
                             'permanent': False, 'retry_after': due})

    def _drain_mega_results() -> None:
        """Process any completed background mega jobs and update shared state."""
        if mega_worker is None:
            return
        for res in mega_worker.drain_results():
            if res['success']:
                _mega_flatten_folders(res['download_dir'], res['before'])
                after = set(os.listdir(res['download_dir']))
                new_files = [f for f in after - res['before'] if not _is_temp_file(f)]
                for fname in new_files:
                    fpath = os.path.join(res['download_dir'], fname)
                    orig = Path(_decode_filename(fname)).stem
                    saved_path = _save_downloaded(fpath, res['download_dir'], newly_downloaded,
                                                  original_name=orig)
                    if saved_path and saved_path.lower().endswith(_VARIANT_ARCHIVE_EXTS):
                        _extract_archive_inline(saved_path, creator_key, base_path)
                tracker.mark_done(res['download_dir'], res['link'])
                link_statuses.setdefault(res['download_dir'], {})[res['link']] = 'downloaded'
                print(f'  [mega.nz] background download finished: {_safe(res["basename"])}')
            else:
                hint = res.get('filename', 'unknown')
                print(f'  [mega.nz] background download failed: {_safe(res["basename"])} (file: {_safe(hint)})')
                link_statuses.setdefault(res['download_dir'], {})[res['link']] = 'failed'
                fetch_diagnostics.log_link_failure(
                    {'link': res['link'], 'funscript_name': res['basename'],
                     'save_directory': res['download_dir'], 'domain': 'mega.nz'},
                    [f'background mega-get failed, exit code {res.get("exit_code")}, file hint: {hint}',
                     f'(full mega worker output: {mega_worker._log_path})'], outcome='failed (background)')
                _verdict = link_probe.mega_exit_verdict(res.get('exit_code'), res.get('link_status'))
                failures.append({'link': res['link'], 'funscript_name': res['basename'], 'filename': hint,
                                 'save_directory': res['download_dir'], 'domain': 'mega.nz',
                                 'reason': _verdict.reason, 'http_status': _verdict.http_status,
                                 'permanent': _verdict.permanent,
                                 'retry_after': (_iso_time(max(_mega_cooldown.until(), time.time()))
                                                 if res.get('exit_code') == _MEGA_RATE_LIMIT_EXIT and not _verdict.permanent
                                                 else None)})
                if res.get('exit_code') == _MEGA_RATE_LIMIT_EXIT and not _verdict.permanent:
                    mega_error6.append({'link': res['link'], 'funscript_name': res['basename'],
                                        'filename': hint, 'save_directory': res['download_dir']})

    prev_sigint = _install_graceful_sigint()
    stop_capture = fetch_diagnostics.start_capture()
    try:
        for task_idx, task in enumerate(tasks, start=1):
            if _stop_after_current.is_set():
                break
            folder   = task['folder']
            basename = task['basename']
            links    = task['links']

            current_folder = folder

            _drain_mega_results()
            if tracker.is_folder_done(folder):
                # Every link of this post was attempted before the interruption: don't touch the failures again
                # (they are already in the link outcomes table).
                for link in links:
                    link_statuses.setdefault(folder, {})[link] = (
                        'previously_done' if tracker.is_done(folder, link) else 'previously_failed')
                print(f"\n[{task_idx}/{total}] {_safe(basename)} — already processed, skipping")
                continue
            print(f"\n{'━' * 72}\n[{task_idx}/{total}] {_safe(basename)}")
            _cleanup_temp_files(folder, base_path, protected=_protected())

            # Health-check the browser before touching the task; restart if dead.
            driver = _ensure_driver_alive(driver, folder)
            set_download_dir(driver, folder)

            saved_for_folder = 0
            n_links = len(links)
            folder_deferred = False
            for link_idx, link in enumerate(links, start=1):
                if _stop_after_current.is_set():
                    break
                _last_fetch_original_name = None   # reset before each attempt
                _note_failure(None)
                net_stats.collector.begin_link(folder, link, _link_outcome)   # also finishes the previous link
                recorder.link_finished()
                fetch_diagnostics.reset_capture()
                _last_download_skipped = False

                print()   # blank line between links so each link's output reads as its own block
                if tracker.is_done(folder, link):
                    link_statuses.setdefault(folder, {})[link] = 'previously_done'
                    print(f"  [resume] already done — skipping: {link}")
                    continue

                if link in known_failure_links:
                    link_statuses.setdefault(folder, {})[link] = 'skipped_known_failure'
                    print(f"  [skip-known-failed-url] previously failed — skipping: {link}")
                    continue

                try:
                    domain  = check_domain(link)
                    handler = DOMAIN_HANDLERS[domain]
                except UnknownDomainError:
                    domain  = get_domain(link)
                    handler = download_ytdlp

                before_files: set[str] = set(os.listdir(str(folder)))
                current_before_files = before_files
                print(f"  [link {link_idx}/{n_links}] [{domain}] {link}")
                print("  Downloading...")

                # Health-check the browser before navigating; restart if dead.
                driver = _ensure_driver_alive(driver, folder)

                triggered = False
                _link_failed = False
                _link_deferred = False
                for _browser_attempt in range(2):
                    try:
                        triggered = handler(driver, link, folder)
                        break  # success — exit retry loop
                    except MegaRateLimitedError as rl_err:
                        if mega_worker is None:
                            mega_worker = _MegaWorker()
                            mega_worker.start()
                        mega_worker.submit(link, folder, basename, rl_err.remaining_delays)
                        _link_deferred = True
                        break
                    except CloudflareBlockedError as cf_err:
                        print(f'  [cloudflare] {cf_err}')
                        answer = input('  Switch to windowed mode and retry? (y/n): ').strip().lower()
                        if answer != 'y':
                            _triage_failure(
                                {'link': link, 'funscript_name': basename,
                                 'save_directory': folder, 'domain': domain},
                                folder, failures, uncertain)
                            _link_failed = True
                            break
                        # Restart the driver in windowed mode for this run only.
                        try:
                            driver.quit()
                        except WebDriverException:
                            pass
                        os.environ['BROWSER_HEADLESS'] = 'false'
                        print('  Restarting browser in windowed mode...')
                        driver = setup_driver(folder)
                        set_download_dir(driver, folder)
                        before_files = set(os.listdir(str(folder)))
                        try:
                            triggered = handler(driver, link, folder)
                        except CloudflareBlockedError:
                            print('  Still blocked after switching to windowed mode.')
                            _triage_failure(
                                {'link': link, 'funscript_name': basename,
                                 'save_directory': folder, 'domain': domain},
                                folder, failures, uncertain)
                            _link_failed = True
                        break
                    except (WebDriverException, urllib3.exceptions.ReadTimeoutError) as wd_err:
                        if _browser_attempt == 0:
                            print(f'  [browser] frozen during navigation ({wd_err.__class__.__name__}) — killing and restarting...')
                            try:
                                driver.quit()
                            except WebDriverException:
                                pass
                            driver = setup_driver(folder)
                            set_download_dir(driver, folder)
                            before_files = set(os.listdir(str(folder)))
                            current_before_files = before_files
                            # loop continues → second attempt with fresh driver
                        else:
                            print(f'  [browser] retry also failed: {wd_err.__class__.__name__}')
                            _triage_failure(
                                {'link': link, 'funscript_name': basename,
                                 'save_directory': folder, 'domain': domain},
                                folder, failures, uncertain)
                            _link_failed = True
                            break

                if domain == _EROSCRIPTS_HOST and not _link_failed and not _link_deferred:
                    # Whatever came of it, a resume must not hit the forum for this thread again: that many
                    # requests is what trips its rate limit. A fresh (non-resume) run clears this and retries.
                    tracker.mark_done(folder, link)

                if _link_deferred:
                    folder_deferred = True
                    link_statuses.setdefault(folder, {})[link] = 'deferred_mega'
                    continue  # mega retry handed off to background worker

                if _link_failed:
                    link_statuses.setdefault(folder, {})[link] = 'failed'
                    continue

                if _last_download_skipped:
                    link_statuses.setdefault(folder, {})[link] = 'skipped_duplicate'
                    tracker.mark_done(folder, link)
                    continue  # pre-download check found a duplicate — not a failure

                if not triggered:
                    print("  Could not trigger download — check the handler for this domain.")
                    link_statuses.setdefault(folder, {})[link] = 'failed'
                    _triage_failure(
                        {'link': link, 'funscript_name': basename,
                         'save_directory': folder, 'domain': domain},
                        folder, failures, uncertain)
                    continue

                downloaded = wait_for_download(folder, before_files,
                                              timeout=30,
                                              label=f'{domain} — {_safe(basename)}')

                if downloaded is None:
                    print("  Download did not complete.")
                    link_statuses.setdefault(folder, {})[link] = 'failed'
                    _triage_failure(
                        {'link': link, 'funscript_name': basename,
                         'save_directory': folder, 'domain': domain},
                        folder, failures, uncertain)
                    continue

                # AV similarity check: an existing video in the folder with the same
                # duration is the same content, e.g. a mega.nz 540p bundle downloaded
                # first and then a separate higher-quality source link for the same
                # post. Keep whichever resolution fits MAX_RESOLUTION better, renaming
                # the survivor to the existing file's name so it still matches the
                # funscript.
                if _peek_is_video(downloaded):
                    similar = _is_av_similar(downloaded, folder)
                    if similar:
                        max_res = _get_max_resolution()
                        new_h = (_video_quality(downloaded) or {}).get('height', 0)
                        old_h = (_video_quality(similar) or {}).get('height', 0)
                        if _closer_to_target_resolution(new_h, old_h, max_res) and not _protected_from_replace(similar):
                            kept_name = os.path.basename(similar)
                            print(f'  [replace] {_safe(os.path.basename(downloaded))} ({new_h}p) fits '
                                  f'MAX_RESOLUTION better than existing {_safe(kept_name)} ({old_h}p) — replacing')
                            try:
                                trash_dest = action_log.soft_delete(base_path, similar)
                                action_log.record('soft_delete', orig_path=similar, trash_path=trash_dest)
                            except OSError:
                                pass
                            dest_path = os.path.join(folder, kept_name)
                            os.rename(downloaded, dest_path)
                            newly_downloaded.append(dest_path)
                            action_log.record('copy', dst=dest_path)
                            link_statuses.setdefault(folder, {})[link] = 'replaced_better_quality'
                            tracker.mark_done(folder, link)
                            continue
                        print(f'  [SKIP] AV-similar to existing video: {_safe(os.path.basename(similar))}')
                        try:
                            os.remove(downloaded)
                        except OSError:
                            pass
                        link_statuses.setdefault(folder, {})[link] = 'skipped_av_similar'
                        tracker.mark_done(folder, link)
                        continue

                # Determine the original filename for use when there is no
                # funscript match.  Browser-based handlers preserve the real
                # name in the downloaded path; _direct_fetch stores it globally.
                orig_basename = os.path.basename(downloaded)
                if not _is_temp_file(orig_basename):
                    original_name: str | None = Path(_decode_filename(orig_basename)).stem
                elif _last_fetch_original_name:
                    original_name = Path(_decode_filename(_last_fetch_original_name)).stem
                else:
                    original_name = None

                is_archive = downloaded.lower().endswith(_VARIANT_ARCHIVE_EXTS)
                if is_archive:
                    # A password-protected variant archive (see
                    # extract_variant_archives.py) -- get its creator's current
                    # Discord password on record now, not only whenever
                    # extraction eventually runs. fetch_password_history only
                    # looks back a bounded number of messages, so a password
                    # valid at download time can scroll out of that window
                    # before a deferred extraction run ever looks it up;
                    # capturing it here (cached per creator per run, same as
                    # the mega-password lookup above) means creator_db already
                    # has it on file regardless of how long extraction waits.
                    _fetch_discord_password_cached(creator_key)

                saved_path = _save_downloaded(downloaded, folder, newly_downloaded,
                                              original_name=original_name)
                tracker.mark_done(folder, link)
                link_statuses.setdefault(folder, {})[link] = 'downloaded'
                if saved_path:
                    saved_for_folder += 1
                    if is_archive:
                        # Extract right now -- see _extract_archive_inline's
                        # docstring for why this can't wait for a later,
                        # separate run: a later link *in this same task* may
                        # need to AV-compare its own video against whatever
                        # this archive bundles.
                        _extract_archive_inline(saved_path, creator_key, base_path)

            # Every link attempted: a resume skips this post whatever failed. Not when the run was stopped partway
            # through it, nor when a mega retry is still queued in memory (an interruption would lose that retry).
            if not _stop_after_current.is_set() and not folder_deferred:
                tracker.mark_folder_done(folder)

            _cleanup_temp_files(folder, base_path, protected=_protected())

        # Wait for all background mega retries to finish, then process results.
        if mega_worker is not None and _stop_after_current.is_set():
            dropped = mega_worker.abort()
            _drain_mega_results()
            _leave_mega_for_later(dropped)
            if dropped:
                print(f'\n[mega.nz] stopped; {len(dropped)} queued retry(ies) left for a later run.')
        elif mega_worker is not None:
            pending = mega_worker._queue.unfinished_tasks
            if pending:
                print(f'\n[mega.nz] waiting for {pending} background download(s) to finish '
                      f'(up to {_MEGA_MAX_WAIT // 60} min; Ctrl+C to leave them for a later run)...')
            if mega_worker.wait_all(timeout=_MEGA_MAX_WAIT):
                _drain_mega_results()
                mega_worker.stop()
            else:
                leftover = mega_worker.abort()
                _drain_mega_results()
                _leave_mega_for_later(leftover)
                print(f'\n[mega.nz] still rate limited after {_MEGA_MAX_WAIT // 60} min; {len(leftover)} link(s) '
                      f'left for a later run (retried automatically once their time has passed).')

        if _stop_after_current.is_set():
            print('\nStopped early as requested — progress is kept; run again to resume.')
        else:
            completed_cleanly = True

    except Exception as e:                      # not Ctrl+C: a crash. The finally below still closes the record.
        run_error = e
        raise
    except KeyboardInterrupt:
        interrupted_run = True
        print('\n\nInterrupted.')
        if mega_worker is not None:
            _leave_mega_for_later(mega_worker.abort())
        try:
            current_files = set(os.listdir(current_folder)) if os.path.isdir(current_folder) else set()
            new_files = current_files - current_before_files
            already_complete = [f for f in new_files if not f.endswith(('.part', '.crdownload', '.tmp'))]
            in_progress = any(f.endswith(('.part', '.crdownload', '.tmp')) for f in new_files)

            if already_complete:
                # Download finished before the interrupt landed — save it immediately.
                downloaded: str | None = os.path.join(current_folder, already_complete[0])
            elif in_progress:
                print('  Download in progress — waiting up to 120 s for it to finish...')
                print('  Press Ctrl+C again to cancel immediately and discard the partial download.')
                downloaded = wait_for_download(current_folder, current_before_files, timeout=120)
            else:
                downloaded = None

            if downloaded:
                orig = os.path.basename(downloaded)
                if _is_temp_file(orig) and _last_fetch_original_name:
                    orig = _last_fetch_original_name
                _save_downloaded(downloaded, current_folder, newly_downloaded,
                                 original_name=Path(_decode_filename(orig)).stem)
            else:
                if in_progress:
                    print('  Download did not complete in time — removing temp files.')
                _cleanup_temp_files(current_folder, base_path, protected=_protected())
        except KeyboardInterrupt:
            print('\n  Cancelled — removing temp files.')
            _cleanup_temp_files(current_folder, base_path, protected=_protected())

    finally:
        stop_capture()
        if prev_sigint is not None:
            signal.signal(signal.SIGINT, prev_sigint)
        action_log.finish()
        _probe_browser = None
        recorder.finish('completed' if completed_cleanly else ('crashed' if run_error is not None else
                                                                 ('interrupted' if interrupted_run else 'stopped')),
                        _run_counts(), _link_outcome,
                        note=f'{type(run_error).__name__}: {run_error}' if run_error is not None else None)
        driver.quit()
        # Close the Discord browser too, if _fetch_discord_password_cached ever
        # opened one this run — checked via sys.modules rather than a top-level
        # import so runs that never needed a Discord password don't pay for it.
        if 'discord_browser' in sys.modules:
            sys.modules['discord_browser'].close()
        if completed_cleanly:
            _uncertain_folders = {u.get('save_directory') for u in uncertain}
            _logged = 0
            for task in tasks:
                _folder = task['folder']
                if _folder in _uncertain_folders:
                    continue
                # A post whose links were all attempted is logged even when some failed: otherwise it comes back as
                # a task on every run (hundreds of posts, each just re-skipping its known failures). The failed
                # links are kept out of the "seen" set (_previously_seen_links), so they still get retried.
                if not tracker.is_folder_done(_folder) and \
                        not all(tracker.is_done(_folder, lnk) for lnk in task['links']):
                    continue
                _saved = [os.path.basename(f) for f in newly_downloaded
                          if os.path.abspath(os.path.dirname(f)) == os.path.abspath(_folder)]
                folder_log.append_run(
                    _folder, script_name,
                    links=[{'url': url, 'status': st}
                           for url, st in link_statuses.get(_folder, {}).items()],
                    files_saved=_saved,
                )
                _logged += 1
            if _logged:
                print(f'\n[folder_log] {_logged} folder(s) logged as complete.')
            tracker.clear()
        # Links that got a result this run (downloaded, duplicate, ...) are no longer failures: drop their old
        # outcome rows. Failures were recorded as they happened; skipped-known, deferred and previously-failed links
        # keep what they had.
        _still_open = {(r.get('link'), r.get('save_directory')) for r in failures + uncertain}
        report_store.forget_many(base_path, [
            (url, fld) for fld, per in link_statuses.items() for url, st in per.items()
            if st not in ('skipped_known_failure', 'deferred_mega', 'previously_failed')
            and (url, fld) not in _still_open])
        _write_mega_error6_csv(base_path, mega_error6, report=f'mega_error6{report_suffix}')
        _write_playlist(base_path, newly_downloaded)

    if flagged_entries and redownload_flagged:
        _run_flagged_collection_redownloads(base_path, flagged_entries, resume=resume, auto_confirm=auto_confirm)


_stop_after_current = threading.Event()


def _install_graceful_sigint():
    """First Ctrl+C: finish the file being downloaded, then stop before the next one.
    Second Ctrl+C: raise KeyboardInterrupt as usual. Returns the previous handler to
    restore, or None if handlers can't be installed (not the main thread)."""
    _stop_after_current.clear()

    def _on_sigint(signum, frame):
        if _stop_after_current.is_set():
            raise KeyboardInterrupt
        _stop_after_current.set()
        print('\n  Ctrl+C: finishing the current file, then stopping '
              '(press Ctrl+C again to abort now).', flush=True)

    try:
        return signal.signal(signal.SIGINT, _on_sigint)
    except ValueError:
        return None


def _print_handlers():
    """Print available handler names for use in a .links filter file."""
    # Build reverse map: handler_name → [domains]
    by_handler: dict[str, list[str]] = {}
    for domain, fn in DOMAIN_HANDLERS.items():
        name = fn.__name__.removeprefix('download_')
        by_handler.setdefault(name, []).append(domain)

    print('Available handler names for .links filter files:')
    print()
    width = max(len(n) for n in by_handler) + 2
    for name in sorted(by_handler):
        domains = ', '.join(sorted(by_handler[name]))
        print(f'  {name:<{width}} {domains}')
    print(f'  {"ytdlp":<{width}} (fallback for all other domains)')
    print()
    print('Put one or more names in a .links file (one per line) inside a folder')
    print('to download only links handled by those handlers. Matching is by substring,')
    print('so "yandex" matches "yandex_disk", "rule34" matches both rule34 handlers, etc.')


def main():
    if '--handlers' in sys.argv:
        _print_handlers()
        return
    base_path = input("Enter full file path to scan for downloads: ").strip()
    if not os.path.isdir(base_path):
        print(f"Directory not found: {base_path}")
        return
    find_and_download(base_path)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print('\n\nCancelled.')