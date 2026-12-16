"""Probe playable files on the file origin and record which ones are gone, so
export.py can leave them out of the site.

The backend sometimes still lists files its file server no longer serves
(2026-12-16: all 20 asmr2 .wav/.flac returned 404/416). Each probe is a 16-byte
Range GET. Only definitive answers (404/410/416) count as dead; timeouts, 429s
and 5xx are recorded but never hide a file. Resumable: paths checked within
--days are skipped, so a re-run after a crawl only probes new/stale entries.

    PYTHONUTF8=1 python crawler/check_dead.py               # all playable media
    PYTHONUTF8=1 python crawler/check_dead.py --days 0      # re-check everything
"""
import argparse
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common import DB_PATH, FILE_ORIGIN, UA  # noqa: E402

DEAD = (404, 410, 416)
PLAYABLE = ("SELECT path FROM nodes WHERE is_dir=0 AND (kind IN ('audio','hls') "
            "OR lower(ext) IN ('.mp4','.mkv','.webm','.mov','.m4v'))")


def probe(path):
    url = FILE_ORIGIN + "/".join(urllib.parse.quote(s, safe="") for s in path.split("/"))
    req = urllib.request.Request(url, headers={"Range": "bytes=0-15", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
            return path, r.status
    except urllib.error.HTTPError as e:
        return path, e.code
    except Exception:                                   # noqa: BLE001
        return path, 0                                  # network error: unknown


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--days", type=float, default=7,
                    help="skip paths checked within this many days")
    a = ap.parse_args()
    os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    c = sqlite3.connect(DB_PATH)
    c.execute("CREATE TABLE IF NOT EXISTS checks("
              "path TEXT PRIMARY KEY, status INT, checked REAL)")
    fresh = time.time() - a.days * 86400
    recent = {p for (p,) in c.execute("SELECT path FROM checks WHERE checked>?", (fresh,))}
    todo = [p for (p,) in c.execute(PLAYABLE) if p not in recent]
    print(f"to check: {len(todo)}  (skipped {len(recent)} checked recently)", flush=True)
    n = dead = unknown = 0
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        for path, status in ex.map(probe, todo):
            c.execute("INSERT OR REPLACE INTO checks VALUES(?,?,?)",
                      (path, status, time.time()))
            n += 1
            dead += status in DEAD
            unknown += status not in DEAD and status not in (200, 206)
            if status in DEAD:
                print(f"DEAD {status} {path}", flush=True)
            if n % 1000 == 0:
                c.commit()
                print(f"[{n}/{len(todo)}] dead={dead} unknown={unknown}", flush=True)
    c.commit()
    total = c.execute(f"SELECT COUNT(*) FROM checks WHERE status IN {DEAD}").fetchone()[0]
    print(f"Done. checked={n} dead={dead} unknown={unknown}  dead in DB={total}")


if __name__ == "__main__":
    main()
