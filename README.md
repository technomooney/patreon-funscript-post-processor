# Patreon Funscript Post-Processor

A toolkit for managing downloaded Patreon content — renaming files, downloading linked media, matching funscripts to videos, and keeping your library clean.

## Prerequisites — initial Patreon download

This tool **post-processes** content already downloaded from Patreon. The initial download must be done with [PatreonDownloader](https://github.com/AlexCSDev/PatreonDownloader).

Run it with these flags so the post-processor has everything it needs:

```
PatreonDownloader --json --embeds --descriptions --use-sub-directories --url <creator_url>
```

| Flag | Why it's needed |
|------|----------------|
| `--json` | Saves post metadata — the post-processor reads this to find linked media |
| `--embeds` | Saves embedded content references |
| `--descriptions` | Saves `description.json` per post — this is what the download script scans |
| `--use-sub-directories` | Creates one folder per post — required for the folder-based workflow |
| `--url` | The Patreon creator URL to download from |

## Features

- **Download linked media** from description.json files via Selenium (supports Patreon-hosted content, iwara.tv, mega.nz, pixeldrain, spankbang, hanime, gofile, rule34, e621, eporner, yt-dlp fallback, and more)
- **Fix garbled filenames** — percent-encoded URLs, mojibake (Latin-1/cp1252 mis-decoded UTF-8), and CJK truncation
- **Fix wrong/missing extensions** — detect video files and funscripts by content (magic bytes / JSON structure) and rename them correctly
- **Fuzzy funscript-to-video matching** — rename funscripts to match their video, handling axis-variant prefixes (HARD, SUCK, SIDE, etc.) and label suffixes (SMOOTH, max interval, etc.)
- **Deduplicate files** — hash-based exact duplicate removal with parallel I/O
- **Check funscript coverage** — report videos missing a matching funscript with fuzzy-match suggestions
- **Generate HTML overviews** — build a `description.html` visual summary in each post folder
- **Sync new folders** — copy newly downloaded Patreon folders into your working directory
- **Fix attachment ID prefixes** — strip numeric prefix added by the Patreon downloader
- **Extract variant archives** — extract password-protected script archives (e.g. Pize's pixeldrain-hosted, per-intensity `.rar`/`.zip`/`.7z` bundles) and rename their funscripts with the variant folded in; passwords resolved from a local history first, falling back to a live Discord fetch
- **Creator-specific script plugins** — one-creator naming quirks (e.g. MDemaxis's SMOOTH-prefix convention) live in `scripts/creator_scripts/` and show up automatically in a submenu; drop in your own `.py` file to add one without editing any core file — see `scripts/creator_scripts/README.md`
- **Generic tools (`t` menu)** — creator-agnostic utilities in `scripts/generic_tools/`: Pixeldrain repo sync and Mega repo sync download only what a library does not already have (AV1-encoded files are recognised and never re-fetched)
- **AI-generate a creator script (advanced, optional)** — from the creator scripts submenu, describe a naming quirk and an LLM drafts a plugin for it. Two providers: the Anthropic API (best quality, costs a few cents per generation) or a free local model via Ollama, which auto-detects your GPU's VRAM and picks the strongest coding model it can run (see `scripts/local_llm.py`). Either way the draft is never run or installed automatically — you review and move it into place yourself. The free, no-dependency default is still writing the plugin by hand

## Requirements

- Python 3.11+
- [Brave Browser](https://brave.com) (recommended — built-in ad blocker reduces popup interference during downloads; Chromium works as a fallback)
- ffmpeg / ffprobe (installed automatically by setup)
- `7z` on PATH (p7zip) — only needed for "Extract variant archives" (option 4), which extracts password-protected script archives
- [Ollama](https://ollama.com) + a GPU with enough VRAM — only needed for the free local-model path of "AI-generate a creator script" (see Features above); the Anthropic API path and every other feature work without it

## Setup

**Linux / macOS**
```bash
chmod +x setup.sh
./setup.sh
```

**Windows**
```
setup.bat
```

Setup will:
1. Create a Python virtual environment and install dependencies
2. Download portable ffmpeg/ffprobe binaries
3. Prompt for credentials (iwara.tv, mega.nz, pixeldrain, spankbang, hanime.tv) — stored in OS keyring
4. Configure settings (headless browser, max resolution, auto-dedup)
5. Run a disk I/O benchmark to find the optimal thread count for deduplication

Credentials are stored in the OS keyring (Windows Credential Manager, macOS Keychain, Linux Secret Service). Settings are written to `.env`.

## Usage

**Linux / macOS**
```bash
./run.sh
```

**Windows**
```
run.bat
```

### Menu options

| # | Option | Description |
|---|--------|-------------|
| 1 | Sync new folders | Copy new Patreon downloader output into the working directory (run this first) |
| 2 | Fix file prefixes | Strip the numeric attachment ID prefix from downloaded filenames |
| 3 | Download content | Find links in `description.json` files and download the associated media |
| 4 | Extract variant archives | Extract password-protected per-variant script archives (e.g. Pize) |
| 5 | Download from funscript metadata | Download a video from a funscript's own `metadata.video_url` field, for any funscript that has one set but no matching video yet |
| 6 | Fix garbled names | Four-pass cleanup: fix video extensions → fix funscript extensions → decode garbled names → match funscript names to videos |
| 7 | Check funscript match | Report videos missing a funscript with fuzzy-match suggestions |
| 8 | Dedupe only | Clean leftover temp files and remove exact duplicate files |
| 9 | Generate HTML | Build a `description.html` visual overview in each post folder |
| 10 | Audit report | Build `_reports/audit_report.html` summarizing what each script has done per folder |

### Fix garbled names (option 6) — detail

Runs four passes in order so each step sees already-corrected extensions:

1. **Media content fix** — reads magic bytes to detect video files with wrong or missing extensions (MP4, MKV, AVI, FLV) and renames them
2. **Funscript extension fix** — reads file content to detect `.json`, `.funsc`, or extension-less files that are actually funscripts and renames them to `.funscript`
3. **Garbled filename fix** — decodes percent-encoded filenames and reverses Latin-1/cp1252 mojibake
4. **Funscript-to-video match** — fuzzy-matches each funscript to the best video in the same folder; renames at ≥85% confidence, writes uncertain matches to a report for manual review

All changes are written to CSV reports in `_reports/`.

### Skipping folders

Place a file named `.manual` in any folder to exclude it from all automated processing.

## Configuration

All settings live in `.env` (created by setup). Key options:

| Variable | Default | Description |
|----------|---------|-------------|
| `BROWSER_HEADLESS` | `true` | Run Brave in headless mode. Set to `false` if sites block automation |
| `BROWSER_NO_SANDBOX` | `false` | Keep Chromium's `--no-sandbox` flag. Off by default so the sandbox stays on (and Brave shows no warning banner); set `true` when running as root or in a container |
| `MAX_RESOLUTION` | `1080` | Maximum download resolution |
| `SKIP_KNOWN_FAILURES` | `false` | Skip links recorded as failed in the library database |
| `MEGA_RETRY_MINUTES` | `5,15,30,60` | Steps the mega rate-limit search climbs through when it has no data (see below) |
| `MEGA_MAX_WAIT_MINUTES` | `120` | How long the end of a run waits for rate-limited mega links before leaving them for a later run (they are skipped until their retry time, then retried automatically) |
| `DEDUP_VERBOSE` | `false` | Print one line per file during dedup. Warning: very noisy on large libraries |
| `TRASH_RETENTION_DAYS` | `14` | Days a soft-deleted (dedup) file stays in `.trash` before permanent removal. Separate from the one-run-deep "undo last action" journal |
| `PROTECT_AV1_FROM_REPLACE` | `false` | Never let the "same content, strictly smaller file" download-replace rule swap a local AV1 video for a non-AV1 one. Enable after an AV1 library transcode: an already-heavily-compressed source can be smaller than its own transparent AV1 re-encode, and without this a re-download would trash the AV1 and restore the original |
| `MEGA_TIMEOUT_MINUTES` | `30` | Timeout for a single mega.nz download in minutes. Increase for very large files |
| `MEGA_HIDE_WINDOW` | `true` | Suppress MEGAcmd console popup on Windows. Set to `false` to see MEGAcmd output for debugging |
| `DEDUP_THREADS` | (benchmarked) | Parallel threads for hashing during dedup |
| `DISCORD_PASSWORD_FALLBACK` | `true` | Fall back to a creator's configured Discord channel for a mega.nz password missing from the post text. See `creator_profiles.py` |
| `PIXELDRAIN_ALLOW_ANONYMOUS` | `false` | Allow pixeldrain downloads with no API key (or after a configured one is rejected and you decline the replacement-key prompt). Opt-in only — pixeldrain's anonymous tier is capped at ~6GB/day |
| `SKIP_TITLE_KEYWORDS` | (none) | Semicolon-separated, case-insensitive words/phrases; a folder whose name contains any of them is skipped entirely before downloading — e.g. for a creator's periodic vote/poll posts that never have a funscript |

## Supported download sources

| Source | Notes |
|--------|-------|
| iwara.tv | Requires account credentials for 18+ content |
| mega.nz | Requires MEGAcmd and optional account for private links |
| pixeldrain.com | Optional API key for private files |
| spankbang.com | Requires account credentials |
| hanime1.me | Via browser automation |
| hanime.tv | Via browser automation; requires account credentials (the download links are only shown to signed-in users) |
| gofile.io | Public files |
| rule34.xxx / rule34.us / rule34video.com | rule34.us embeds its mp4 directly in the post page |
| e621.net | |
| eporner.com | |
| fap-nation.org | |
| faptap.net | Follows source links to the original host |
| disk.yandex.com | |
| yt-dlp fallback | Any site supported by yt-dlp |

## Output files

| File | Description |
|------|-------------|
| (library database) | Failed and uncertain links, with reason and HTTP status, are in `downloader_link_outcomes`; other reports are shown in the HTML audit report |
| `_reports/garbled_names.csv` | Garbled filename fix results |
| `_reports/funscript_renames.csv` | Funscript extension fix results |
| `_reports/funscript_video_matches.csv` | Funscript-to-video match results (renamed + uncertain) |
| `_reports/media_renames.csv` | Media extension fix results |
| `full_folder_playlist.m3u8` | Playlist of all videos in the scanned directory |
| `new_media_playlist.m3u8` | Playlist of videos downloaded in the last run |

---

## Shared library database and migration

History, file identity and pixeldrain state now live in one SQLite file per library, `<library>/.library-data/library.db`,
shared with the AV1 compressor (contract: `docs/LIBRARY_DB.md`, reasons: `docs/DECISIONS.md`). Per-user data (creator
profiles, passwords, browser logins) lives in your user data directory (`~/.local/share/library-tools`, or
`%LOCALAPPDATA%\library-tools`; override with `LIBRARY_TOOLS_HOME`), copied in from the old repo-folder files on first use.

To convert an existing library, run the migration **outside the menu**. It is a dry run unless you add `--apply`, never
moves or deletes anything, and is safe to repeat:

```
./migrate.sh /path/to/Patreon            # report only; every folder inside it becomes its own library
./migrate.sh /path/to/Patreon --apply
./migrate.sh /path/to/Patreon/Pize --self --apply   # or one folder as a single library
```

You give the tools the folder you work in (e.g. `Patreon`); **each folder directly inside it (Pize, Uberdude430, ...) is its own library** with its own `.library-data`, and the folder you gave holds none. Creator-specific
"Pixeldrain repo sync" and "Discord channel" plugins (menu `s`) then download only files you do not already own,
including ones the compressor transcoded.

### Starting a library over ("reset" -- the one nuke option)

To redo a whole library through the regular download process (for example after changing how files are compressed),
`reset.sh` (`reset.bat`) removes everything **except** folders holding a `.manual` marker, after saving a snapshot:

Easiest: run `./reset.sh` with nothing after it and follow the prompts (folder, which library, open the report and paste the token from it, type RESET).
Or with arguments:

```
./reset.sh /path/to/library                     # 1. plan: HTML report (what goes, what is kept, and the token -- the token is only in the report, never in the terminal); changes nothing
./reset.sh /path/to/library --confirm TOKEN     # 2. apply (resumable); type RESET to confirm
./compare_tree.sh /path/to/library              # later: what differs from the old layout (HTML report)
./compare_tree.sh /path/to/library --restore-names [--apply]   # put old post/file names back where they clearly match
```

The snapshot lives in `<library>/.library-data/previous/vNNN_<time>/` (every path with size and time, a copy of the
database, the old logs and Pize manifests). The removal itself is **not** undoable and the snapshot holds names and layout
only; the files come back through the normal download. See `docs/DECISIONS.md` (2026-10-18) for exactly what is kept.

## Disclaimer

This is a personal project provided **as-is**, without warranty of any kind. The author accepts no responsibility for any data loss, file corruption, or damage that may result from using this software. **Always keep backups of your files before running any automated renaming, deduplication, or download operations.**

Use at your own risk.

---

## Credits

Originally created by Marty M. Evolved and heavily influenced through collaborative development with [Claude](https://claude.ai) (Anthropic).

## Mega rate limits

MEGA does not publish how long its "too many requests" limit (mega-get exit 6) lasts, so the downloader works it out.
After an exit 6 every mega download pauses (other sites keep going). It waits 5 minutes and tries again; if it is still
limited it climbs to 15, then 30, then 60 minutes until one works. Once a wait is known to work, the next limit tests
between the longest wait that failed and the shortest that worked (for example 5 failed and 15 worked, so 10, then 13,
then 14 minutes) until the two are within a minute, and then uses that wait. Waits already known to fail are not
repeated, and if the settled wait stops working it climbs again.

Every step is printed as a `[mega.nz] rate limit ...` line and saved in the machine-wide app database
(`mega_ratelimit_events`: when, what happened, the wait, the longest that failed, the shortest that worked), so you can
browse how the number settles. The current numbers are kept between runs.

## Run statistics

Every download run records what it asked of the network, so slowdowns and rate limits can be measured instead of guessed:
requests, bytes, time and answers (ok, 4xx, 403, 429 or `mega-get` exit 6, 5xx, no answer) per host; per link, the
requests and bytes it cost, how long the pre-check and the download took, and what settled the pre-check (name match,
same-size shortcut, audio, visual, none). A run that is killed is still visible: it is marked `interrupted` by the next
run. The numbers are in each library's database, shown as Run History, Network by Host and Slowest Links in the HTML
audit report, and rolled up in the app database for comparing libraries.

    python scripts/run_stats_report.py [--days N] [--library NAME] [--html FILE]

prints (and optionally writes an HTML page of) the runs and the per-host totals across every library on this machine.
