"""Per-creator behavior flags, stored as a plain hand-editable JSON file in
the root of the creator folder itself: <creator folder>/creator_config.json
(e.g. .../Patreon/Pize/creator_config.json).

Everything here is explicit opt-in. A missing file, or a missing key, means
"behave exactly as before this file existed" -- no script ever writes this
file on its own; it's only set by hand, by setup_unattended.py ('sa'), or by
the creator-scripts submenu's "Configure creator flags" entry, all at the
user's explicit request. In particular, having a creator script for a
creator does NOT imply any of these (MDemaxis's naming-fix plugin, for one,
has nothing to do with downloading).

Keys:
  download_script        id of a creator script (one declaring
                         REPLACES_DOWNLOAD = True) that runs *instead of*
                         the normal download step for this creator. The
                         normal download/extract then only runs when forced.
  force_normal_download  true = unattended runs use the normal download
                         anyway, despite download_script.
  sync_exclude           kinds ("video", "funscript", "archive") and/or
                         extensions (".mp4", ...) sync_new_folders must never
                         copy into this creator's folders.
  pixeldrain_archive     {"dir": "!archive", "discord_channel": "archive", "latest_only": true}: this creator's
                         pixeldrain archive is a share of loose files downloaded in full into <dir>
                         (creator_scripts/bekscript/loose_archive.py). The plugin that drove it (pixeldrain_archives) was removed when Pize
                         moved to the Discord bot + Mega; nothing runs this mode now.
  discord_pixeldrain_links
                         subfolder name (or true for 'discord'): this creator's
                         pixeldrain links live in a Discord channel, so its
                         pipeline fetches them (discord_pixeldrain_sync.py).
  eroscripts_title_search true (or a regex string): this creator puts the same text in the title of each Patreon
                         post and of its matching discuss.eroscripts.com thread (e.g. "FC-2026-114"). That text
                         is taken from the post folder's name and searched for in eroscripts thread *titles*;
                         the matching thread's video link is downloaded (needs the eroscripts login). true uses
                         a LETTERS-YEAR-NUMBER pattern; a regex string replaces it (group 1 is the text if it
                         has a group).
  patreon_data_folder    false (default) = the creator folder's root holds the Patreon post folders, as always.
                         true = the root belongs to the creator's own file structure (e.g. Pize's <year>/<month>/<video>
                         packages, as on a cloud share) and the Patreon post details (description.json, images, ...) live
                         in <root>/_patreon_data instead. A string names that folder yourself. Every core tool then works
                         on that folder only and leaves the rest of the root alone (protected_paths), sync_new_folders puts
                         new posts there, and a creator script asks library_dir() where its files go. A run can override
                         the setting (set_run_override / the 'patreon_data_folder' option of a creator script).
  protected_dirs         subfolders (relative to the creator folder) every
                         core tree-walking script must skip entirely, e.g.
                         ["_pixeldrain"] -- owned by a creator script, never
                         renamed/deduped/consolidated by core tools.
"""
import json
import os

FILENAME = 'creator_config.json'

PATREON_DATA_DIRNAME = '_patreon_data'      # the one place the default name is written down

DEFAULTS: dict = {
    'download_script': None,
    'force_normal_download': False,
    'sync_exclude': [],
    'protected_dirs': [],
    'patreon_data_folder': False,
}

# Same set as downloadContent._VIDEO_EXTENSIONS (not imported: this module
# must stay cheap to import from every tree walker).
_VIDEO_EXTS = ('.mp4', '.m4v', '.mkv', '.webm', '.avi', '.mov', '.wmv',
               '.flv', '.ts', '.m2ts', '.mts', '.mpg', '.mpeg', '.3gp')
_KIND_EXTS = {
    'video': _VIDEO_EXTS,
    'funscript': ('.funscript',),
    'archive': ('.rar', '.zip', '.7z'),
}

# How far up from a scanned path to look for a creator_config.json -- scripts
# are normally pointed at the creator folder itself, but some get a single
# post folder inside it.
_MAX_PARENT_LEVELS = 3


def find_root(path: str) -> str | None:
    """The folder holding the creator_config.json that applies to *path*
    (*path* itself or up to a few parents), or None if there isn't one."""
    cur = os.path.abspath(path)
    for _ in range(_MAX_PARENT_LEVELS + 1):
        if os.path.isfile(os.path.join(cur, FILENAME)):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


def _read(root: str) -> dict:
    try:
        with open(os.path.join(root, FILENAME), 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        print(f'  [creator_config] could not read {os.path.join(root, FILENAME)} — using defaults')
        return {}


def load(path: str) -> dict:
    """The effective flags for *path* -- DEFAULTS overlaid with whatever
    creator_config.json applies (see find_root). Always a full dict."""
    cfg = dict(DEFAULTS)
    root = find_root(path)
    if root is not None:
        cfg.update(_read(root))
    return cfg


def load_raw(creator_folder: str) -> dict:
    """Exactly what's in *creator_folder*/creator_config.json ({} if absent)
    -- for editing, so saving doesn't write every default back out."""
    if not os.path.isfile(os.path.join(creator_folder, FILENAME)):
        return {}
    return _read(creator_folder)


def save(creator_folder: str, cfg: dict) -> None:
    path = os.path.join(creator_folder, FILENAME)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
        f.write('\n')
    os.replace(tmp, path)


def get(path: str, key: str, default=None):
    value = load(path).get(key)
    return default if value is None else value


def download_script(path: str) -> str | None:
    return load(path).get('download_script') or None


# ---------------------------------------------------------------------------
# protected_dirs
# ---------------------------------------------------------------------------

def protected_paths(path: str) -> set[str]:
    """Absolute, normalized paths of every protected_dirs entry that applies
    to *path* -- and, when patreon_data_folder is on, every top-level folder of the
    creator folder except the Patreon data folder (the root is the creator's own then)."""
    root = find_root(path)
    if root is None:
        return set()
    dirs = _read(root).get('protected_dirs') or []
    out = {os.path.normpath(os.path.join(root, d)) for d in dirs if isinstance(d, str) and d.strip()}
    data_dir = patreon_data_dirname(root)
    if data_dir:
        try:
            out |= {os.path.normpath(os.path.join(root, n)) for n in os.listdir(root)
                    if n != data_dir and os.path.isdir(os.path.join(root, n))}
        except OSError:
            pass
    return out


def prune(protected: set[str], root: str, dirs: list[str]) -> None:
    """For use inside an os.walk loop, same spot the '.trash' pruning goes:
    drop any subdirectory of *root* that's a protected path, in place."""
    if not protected:
        return
    dirs[:] = [d for d in dirs if os.path.normpath(os.path.abspath(os.path.join(root, d))) not in protected]


def is_protected(protected: set[str], path: str) -> bool:
    """True if *path* is, or is inside, a protected directory."""
    p = os.path.normpath(os.path.abspath(path))
    return any(p == d or p.startswith(d + os.sep) for d in protected)


# ---------------------------------------------------------------------------
# sync_exclude
# ---------------------------------------------------------------------------

def sync_excluded_exts(path: str) -> tuple[str, ...]:
    """Lowercase extensions sync_new_folders must not copy for *path*'s
    creator. () when nothing is excluded (the default)."""
    exts: list[str] = []
    for item in load(path).get('sync_exclude') or []:
        if not isinstance(item, str):
            continue
        item = item.strip().lower()
        if item in _KIND_EXTS:
            exts.extend(_KIND_EXTS[item])
        elif item.startswith('.'):
            exts.append(item)
    return tuple(exts)


def is_sync_excluded(filename: str, excluded_exts: tuple[str, ...]) -> bool:
    return bool(excluded_exts) and filename.lower().endswith(excluded_exts)


# ---------------------------------------------------------------------------
# patreon_data_folder -- where the Patreon post details live, and so where everything else goes
# ---------------------------------------------------------------------------
#
# Resolution order, the same for every caller: an explicit *override* argument, then the run-wide override (set_run_override,
# for one run of a menu entry / automation), then the creator's creator_config.json, then off.

_run_override = None            # None = no override; True/False/'name' = for this process


def set_run_override(value) -> None:
    """Override patreon_data_folder for every lookup in this process (None clears it): "just this run"."""
    global _run_override
    _run_override = value


def ask_run_override(question: str, previous=None):
    """Ask whether patreon_data_folder is on for a profile's / plugin's runs: True ('y'), False ('n'), *previous* (Enter), or
    None (anything else = no override: creator_config.json decides)."""
    shown = 'yes' if previous else 'no' if previous is False else 'whatever creator_config.json says'
    ans = input(f'{question} (y / n / Enter = {shown}): ').strip().lower()
    return True if ans == 'y' else False if ans == 'n' else (previous if not ans else None)


def _setting(root: str | None, override=None):
    if override is not None:
        return override
    if _run_override is not None:
        return _run_override
    return _read(root).get('patreon_data_folder') if root else None


def patreon_data_dirname(path: str, override=None) -> str | None:
    """The Patreon data folder's NAME for the creator folder that applies to *path*, or None when the setting is off."""
    root = find_root(path)
    value = _setting(root, override)
    if isinstance(value, str) and value.strip():
        return value.strip().strip('/\\')
    return PATREON_DATA_DIRNAME if value is True else None


def patreon_data_enabled(path: str, override=None) -> bool:
    return patreon_data_dirname(path, override) is not None


def post_folder_root(path: str, override=None) -> str:
    """Where the Patreon post folders of *path*'s creator are: <creator folder>/<data folder> when the setting is on, else the
    creator folder itself. A path that already IS the data folder is returned as it is."""
    root = find_root(path) or os.path.abspath(path)
    name = patreon_data_dirname(path, override)
    if name is None or os.path.basename(os.path.normpath(os.path.abspath(path))) == name:
        return os.path.abspath(path)
    return os.path.join(root, name)


def library_dir(path: str, legacy_dirname: str, override=None) -> str:
    """Where a creator script keeps the creator's own files: the creator folder itself when patreon_data_folder is on (the
    root is theirs), else <creator folder>/<legacy_dirname> (the script's historic subfolder, e.g. '_pixeldrain')."""
    root = find_root(path) or os.path.abspath(path)
    return root if patreon_data_enabled(path, override) else os.path.join(root, legacy_dirname)
