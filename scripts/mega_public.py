"""List a public MEGA folder link without logging in, so a sync can see what is in it before downloading anything.

`mega-ls` cannot read a link (and `mega-login <folderlink>` would replace the user's account session), so this asks
MEGA's public API for the folder's node list -- one request -- and decrypts the names locally with the key that is in
the link. Files themselves are then fetched one at a time with `mega-get`, through a deep link to the single node:

    https://mega.nz/folder/<folder handle>#<key>/file/<node handle>        (verified: downloads just that file)

so a folder that grows only ever costs the new files, never a re-download of the whole thing.

Node attributes are AES-CBC under the node's own key; a node's key is AES-ECB-wrapped under the folder key. A node can
carry several wrapped keys ("<handle>:<key>/<handle>:<key>"): the ones addressed to other users do not open with the
folder key, so each is tried until the attributes decrypt.
"""
import base64
import json
import re
import struct
import urllib.parse
import urllib.request

_LINK = re.compile(r'mega\.(?:nz|co\.nz)/folder/([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)')


def parse_link(url: str) -> tuple[str, str]:
    """(folder handle, folder key) of a public folder link. ValueError for anything else."""
    m = _LINK.search(url or '')
    if not m:
        raise ValueError(f'not a MEGA folder link with a key: {url!r}')
    return m.group(1), m.group(2)


def folder_url(handle: str, key: str) -> str:
    return f'https://mega.nz/folder/{handle}#{key}'


def is_whole_folder(url: str) -> bool:
    """A whole folder is /folder/<id>#<key>; ONE file inside a folder is /folder/<id>#<key>/file/<handle> (the tail sits in the
    URL fragment) and, like a /file/ link, is a single file for mega-get."""
    parsed = urllib.parse.urlparse(url or '')
    return '/folder/' in parsed.path and '/file/' not in parsed.fragment


def file_link(url: str, node_handle: str) -> str:
    """A link to one file inside the folder, in the form `mega-get` accepts."""
    return f'{folder_url(*parse_link(url))}/file/{node_handle}'


def _b64d(s: str) -> bytes:
    s = s.replace('-', '+').replace('_', '/').replace(',', '')
    return base64.b64decode(s + '=' * (-len(s) % 4))


def _aes():
    from Cryptodome.Cipher import AES        # pycryptodomex (requirements.txt)
    return AES


class MegaRefused(RuntimeError):
    """MEGA answered the listing with an error number instead of the folder (.code: -9 not found, -16 blocked/taken
    down, -8 expired, -3/-4 asked us to slow down, ...)."""

    def __init__(self, code, message: str):
        super().__init__(message)
        self.code = code


def _api(request: dict, query: str = '', timeout: int = 60):
    """One anonymous request to MEGA's API: the decoded JSON answer."""
    req = urllib.request.Request(f'https://g.api.mega.co.nz/cs?id=1{query}', data=json.dumps([request]).encode(),
                                 headers={'Content-Type': 'application/json', 'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _fetch_nodes(handle: str) -> list[dict]:
    data = _api({'a': 'f', 'c': 1, 'r': 1}, f'&n={handle}')
    if not isinstance(data, list) or not data or isinstance(data[0], int):
        code = data if isinstance(data, int) else (data[0] if isinstance(data, list) and data and isinstance(data[0], int) else None)
        raise MegaRefused(code, f'MEGA refused the folder listing (answer: {data!r:.80})')
    return data[0]['f']


def _name_of(node: dict, folder_key: bytes) -> str | None:
    AES = _aes()
    for part in str(node.get('k', '')).split('/'):
        if ':' not in part:
            continue
        try:
            wrapped = _b64d(part.split(':', 1)[1])
            if len(wrapped) % 16:
                continue
            nk = AES.new(folder_key, AES.MODE_ECB).decrypt(wrapped)
            if node['t'] == 0:
                if len(nk) != 32:
                    continue
                w = struct.unpack('>8I', nk)
                key16 = struct.pack('>4I', w[0] ^ w[4], w[1] ^ w[5], w[2] ^ w[6], w[3] ^ w[7])
            else:
                key16 = nk[:16]
            attr = AES.new(key16, AES.MODE_CBC, b'\0' * 16).decrypt(_b64d(node['a'])).rstrip(b'\0')
            if attr.startswith(b'MEGA{'):
                return json.loads(attr[4:].decode('utf-8'))['n']
        except (ValueError, KeyError, UnicodeDecodeError, struct.error):
            continue
    return None


def decrypt_nodes(nodes: list[dict], folder_key_b64: str) -> list[dict]:
    """Rows {handle, parent, is_file, size, ts, name, path} for every node, root first. A name that cannot be
    decrypted is '?' (and counted by callers as unreadable)."""
    folder_key = _b64d(folder_key_b64)
    rows = {}
    for n in nodes:
        name = _name_of(n, folder_key)
        rows[n['h']] = {'handle': n['h'], 'parent': n.get('p'), 'is_file': n['t'] == 0, 'size': n.get('s') or 0,
                        'ts': n.get('ts'), 'name': name if name is not None else '?'}
    for r in rows.values():
        parts, cur, seen = [], r, set()
        while cur is not None and cur['handle'] not in seen:
            seen.add(cur['handle'])
            parts.append(cur['name'])
            cur = rows.get(cur['parent'])
        r['path'] = '/'.join(reversed(parts))
    return list(rows.values())


_FILE_LINK = re.compile(r'mega\.(?:nz|co\.nz)/file/([A-Za-z0-9_-]+)')
_TAKEDOWN_CODE = -6                       # public-node answer for a removed / suspended-owner link (observed live, see link_status)
# MEGA's answers that mean the link is dead for good: bad args, failed permanently, expired, not found, denied, bad key, "bad
# session" (OBSERVED LIVE 2026-12-15: a folder handle MEGA does not know answers [-15] to the anonymous listing, which uses no
# session -- so here it means "no such folder"), blocked.
GONE_CODES = frozenset({-2, -5, -8, -9, -11, -14, -15, -16})
DEAD_STATUSES = ('taken_down', 'gone')    # link_status answers after which the link is not worth another try


def link_status(url: str, fetch_file=None, fetch_folder=None) -> tuple[str, int | None]:
    """Ask MEGA ONE question about a public link, metadata only (nothing is downloaded, no transfer quota used):
    ('live', None), ('taken_down', -6), ('gone', code) or ('unknown', code-or-None).

    Why: mega-get exits 6 both for a rate limit and for a link that was taken down (the file removed for breaching the
    Terms of Service, or the sharing account suspended). Observed live 2026-12-15: for 7 old Pize post links the public-node
    API answers -6 every time while other links answer normally, and MEGA's web page for them says "removed after review
    for breaching our Terms of Service / the account that shared it was suspended". A file link is asked with the
    public-node request, a folder link (also one with a /file/ tail) with the folder listing. Anything that is not a
    clear answer -- no connection, a timeout, an error number that proves nothing -- is 'unknown'."""
    import urllib.error
    m = _FILE_LINK.search(url or '')
    try:
        if m and '/folder/' not in url:
            data = (fetch_file or _fetch_file)(m.group(1))
        else:
            handle, _key = parse_link(url)
            (fetch_folder or _fetch_nodes)(handle)
            return 'live', None
    except MegaRefused as e:
        return _classify_code(e.code)
    except (ValueError, OSError, urllib.error.URLError, KeyError, IndexError, TypeError):
        return 'unknown', None
    if isinstance(data, int):
        return _classify_code(data)
    return 'live', None


def _classify_code(code) -> tuple[str, int | None]:
    if code == _TAKEDOWN_CODE:
        return 'taken_down', code
    if code in GONE_CODES:
        return 'gone', code
    return 'unknown', code


def _fetch_file(handle: str):
    """The public-node answer for a file link: the metadata dict, or the error number (an int)."""
    data = _api({'a': 'g', 'p': handle}, timeout=30)
    return data[0] if isinstance(data, list) and data else data


def list_folder(url: str, fetch=None) -> list[dict]:
    """Every node of the public folder *url* (see decrypt_nodes). *fetch*(handle) is injectable for tests."""
    handle, key = parse_link(url)
    return decrypt_nodes((fetch or _fetch_nodes)(handle), key)


_FILE_LINK_KEY = re.compile(r'mega\.(?:nz|co\.nz)/file/([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)')


def is_file_link(url: str) -> bool:
    """A link to one stand-alone file (mega.nz/file/<handle>#<key>)."""
    return bool(_FILE_LINK_KEY.search(url or ''))


def file_info(url: str, fetch=None) -> dict:
    """{handle, name, size} of a stand-alone /file/ link, from MEGA's public-node answer (one metadata request) and the key
    in the link; nothing is downloaded. MegaRefused when MEGA answers an error number, ValueError for a link without a usable key.
    *fetch*(handle) is injectable for tests."""
    m = _FILE_LINK_KEY.search(url or '')
    if not m:
        raise ValueError(f'not a MEGA file link with a key: {url!r}')
    handle, key_b64 = m.groups()
    data = (fetch or _fetch_file)(handle)
    if not isinstance(data, dict):
        raise MegaRefused(data if isinstance(data, int) else None, f'MEGA refused the file lookup (answer: {data!r:.80})')
    key = _b64d(key_b64)
    if len(key) != 32:
        raise ValueError('the link carries no 32-byte file key')
    w = struct.unpack('>8I', key)
    key16 = struct.pack('>4I', w[0] ^ w[4], w[1] ^ w[5], w[2] ^ w[6], w[3] ^ w[7])
    attr = _aes().new(key16, _aes().MODE_CBC, b'\0' * 16).decrypt(_b64d(data['at'])).rstrip(b'\0')
    if not attr.startswith(b'MEGA{'):
        raise ValueError('the file attributes do not decrypt with the key in the link')
    return {'handle': handle, 'name': json.loads(attr[4:].decode('utf-8'))['n'], 'size': data.get('s') or 0}
