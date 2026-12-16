# ASMR Mirror — operations

Personal catalog + player over the AList backend at `www.asmrgay.com`.
Content streams from origin `asmr.121231234.xyz`. Published **publicly** at
`yydsxxlb.github.io/asmr/` (owner's explicit choice — the site exposes the full
catalog + origin stream URLs).

## Audio sync pipeline (`sync.py`)

Downloads each catalog audio file, transcodes to **Opus 48 kHz VBR 48k**, deletes
the source, keeps only the `.opus` under `web/media/`. Parallel, resumable.

State lives on `nodes` in `graph.sqlite`:
`sync_state` ∈ `unsynced | failed | finished`, plus `opus_path`, `opus_size`.

### Resume / start the sync

```bash
cd <repo>
python sync.py --dl 16 --enc 20 > sync_full.log 2>&1 &
```

- **Resumable**: on start it runs `reconcile` (marks any on-disk `.opus` as
  finished), then skips `finished` and processes `unsynced`/`failed`.
- Safe to kill anytime — only in-flight downloads are lost (staging auto-deleted),
  retried next run.
- Progress: `tail -f sync_full.log`. Lines read `[done/total] ok= fail= <GB> f/s ETA`.
- Bottleneck is download bandwidth (~1 Gbit line), not CPU. Opus has no GPU encoder.

### Pause the sync (keep the web server up)

Kill only the `sync.py` python process (leave `serve.py` running):

```bash
# PowerShell: find + kill sync by command line
Get-CimInstance Win32_Process -Filter "Name='python3.13.exe'" |
  ? { $_.CommandLine -match 'sync\.py' } | % { Stop-Process -Id $_.ProcessId -Force }
```

### Known failures (expected)

- `asmr2` `.wav`/`.flac` (~20 files) → backend lists them but origin returns **404**.
  (`asmr2` `.mp3` plays fine as of 2026-12-16; the old blanket 403 is gone.)
- `__MACOSX*` / resource-fork junk entries → ffmpeg "Invalid data". Not real audio.

## Web server (`serve.py`) — MUST use this, not `http.server`

`serve.py` supports **HTTP Range** (206). Stock `python -m http.server` does NOT,
which breaks `<audio>` seek and shows wrong (few-seconds) duration.

```bash
cd <repo>
python serve.py --port 8901 > httpd.log 2>&1 &      # http://127.0.0.1:8901
```

## Crawl the catalog (`crawler/crawl.py`)

BFS-lists the AList tree into `nodes` in `graph.sqlite` and indexes names +
sidecar subtitles into FTS5. Resumable: every dir listed OK is recorded in
`crawl_state` and **skipped on later runs, whether or not it changed upstream**
(the `modified` column is never compared). So a plain run only lists dirs it has
never seen — on an already-crawled DB it lists nothing and exits.

```bash
cd <repo>
python crawler/crawl.py                 # list only never-seen dirs (resume)
python crawler/crawl.py --force         # re-list everything; NOT resumable if killed
python crawler/crawl.py --mount asmr    # single mount
python crawler/crawl.py --max-dirs 40   # bounded demo crawl (fast)
python crawler/crawl.py --workers 3     # parallel requests (default 8 gets 429s)
```

### Refresh an existing catalog (what actually works)

The catalog goes stale: upstream moves/deletes folders and old paths 404.
Refresh = full re-list, done resumably by clearing the checkpoint table:

```bash
python -c "import sqlite3;c=sqlite3.connect('graph.sqlite');c.execute('DELETE FROM crawl_state');c.commit()"
PYTHONUTF8=1 python -u crawler/crawl.py --workers 3 > crawl.log 2>&1
```

- `PYTHONUTF8=1` is required on Windows when output is redirected (CJK paths
  crash `print` under cp1252).
- The backend rate-limits: 8 workers → ~19% `429`, 3 workers → ~6%. A full pass
  is ~15k dirs, roughly 45-60 min.
- `FAIL` dirs are not recorded in `crawl_state`, but a plain re-run will not reach
  them (their parents are already marked done). Retry them explicitly via
  `crawl.crawl(MOUNTS, workers=2, seeds=[failed paths from the log])` and repeat
  until the pass reports `failed=0` (took 3 retry passes on 2026-12-16).
- Listings use `per_page=0` (everything). The old default of 200 silently
  truncated big dirs — 314 of them before 2026-12-16.

- **Prunes deletions**: when a dir is listed, DB children absent from the fresh
  listing (and their whole subtree) are removed from `nodes`/`files_fts`/`subs`/
  `subs_fts`/`crawl_state`. Only on a **non-empty** listing (a flaky empty 200
  must not wipe a folder). Final line reports `pruned=N`.
- Deletions are only detected when the parent dir is re-listed, i.e. during a
  refresh as above — never on a plain run.
- A re-list does not duplicate rows: `subs`/`subs_fts` are replaced per sub file
  and `files_fts` is rebuilt from `nodes` at the end of every crawl.
- Empty mounts `asmr3`/`asmr5` → backend 500 (`SharePoint Online` tenant has no
  SPO license). Nothing to crawl until the AList admin fixes the tenant.

Subtitles/lyrics (`.srt/.vtt/.ass/.lrc`): the crawl stores stripped `subs.text`
(for search) **and** timed `subs.cues` (for the synced overlay). To backfill cues
for sub rows crawled before this feature (re-fetches only the sub files, no BFS):

```bash
python crawler/backfill_cues.py         # fill missing cues
python crawler/backfill_cues.py --all   # re-parse every sub row
```

After a crawl, run `check_dead.py`, then `export.py` to rebuild the site data.

## Hide dead files (`crawler/check_dead.py`)

The backend keeps listing some files its file origin no longer serves (404/416).
`check_dead.py` sends a 16-byte Range GET for every playable file and stores the
status in table `checks`; `export.py` leaves out paths with 404/410/416.
Timeouts/429/5xx never hide a file. Paths checked within `--days` (default 7) are
skipped, so after a crawl only new/stale paths are probed. Full scan of ~72k
files with 8 workers ≈ 40-60 min.

```bash
PYTHONUTF8=1 python -u crawler/check_dead.py > dead.log 2>&1
```

The site also repairs saved playlists: when a queued track fails and its path is
no longer in `names.json`, it is repointed to the one catalog file with the same
file name (if exactly one exists).

## Refresh the site data (`export.py`)

Regenerates the **sharded** static catalog under `web/data/` from `graph.sqlite`
(GitHub-Pages ready — no monolithic `catalog.json` anymore):

- `index.json` — mounts + counts + `file_origin` + `generated` (tiny, instant paint).
- `tree/root.json`, `tree/<id>.json` — one shard per directory = its children;
  dir children carry their own shard `id`, fetched lazily on expand.
- `names.json` — flat search index of **playable** media paths `[path, ...]`
  (audio/hls/video); lazy-loaded on first search.
- `subs.json` — subtitle text search index (~9 MB gzipped). **Opt-in**: loaded
  only when the user clicks "Also search inside subtitle text" in search results
  (`index.json` carries `subs_bytes` for the size shown on that button).
- `lyrics/<bucket>.json` — `{media: [[seconds, line], ...]}` timed cues (from
  `subs.cues`), bucketed by `FNV-1a(utf8 path) % lyric_buckets` (1024, recorded in
  `index.json`; `lyr_bucket()` in `export.py` and `getCues()` in `index.html` must
  stay in sync). Playing a track fetches its one bucket (~10 KB gzipped). Drives
  the draggable subtitle overlay (only shows when the current track has cues;
  default on, hide → reopen button bottom-right).
- Dir entries also carry `n`/`sz` = recursive descendant file count / total bytes
  (shown per folder on the site).

Ships the **full tree** (all dirs + all leaves, every kind). **Everything streams
from `file_origin`** — there is no local media anymore (`web/media/` deleted, and
the opus/`.opus` local-playback path was removed from `export.py`/`index.html`).

```bash
python export.py        # re-run after more files finish, then reload the page
```

`web/sw.js` is a stale-while-revalidate service worker (instant repeat visits +
offline browse). Bump its `VERSION` const when the data layout changes.

## Git / deploy

Git repo initialized; public remote **github.com/yydsxxlb/asmr**, served at
**yydsxxlb.github.io/asmr/** via GitHub Actions (`.github/workflows/pages.yml`
uploads `web/`). Push to `main` → auto-deploy.

Remote is `yyds` (SSH). Pushing uses a repo-scoped GitHub **deploy key** wired in
through this clone's local `core.sshCommand`; the private key lives inside `.git/`
and must never be copied into the work tree or committed (the repo is public).

`deploy-pages` sometimes fails with `No artifacts named "github-pages"` right
after the upload; the workflow waits 30 s, and retries once after 90 s.

Heavy/dirty files stay untracked (`.gitignore`): `graph.sqlite`, `web/media/`,
`downloads/`, `sync_full.log`, `httpd.log`, `_dl_list.json`, `__pycache__/`.
The `web/data/` shards **are** committed (that's the site).

```bash
python export.py
git add -A && git commit -m "refresh catalog" && git push yyds main   # triggers deploy
```

## Next iteration

Videos / HLS (`.m3u8`, `kind='hls'`) — not synced yet. GPU (NVENC) applies there.
