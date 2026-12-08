"""
YouTube Playlist Song Recovery Bot
----------------------------------
Paste in a YouTube playlist link and this finds every video in it that has
gone private or been deleted, then tries to work out what the video was called.

Where titles are recovered from, in order:
  1. Your local memory file (songs_db.json): every time you run this bot it
     remembers the title of every working video, so if one disappears later
     the bot already knows what it was.
  2. YouTube's own oEmbed endpoint (works for some "unavailable" videos).
  3. The Internet Archive's Wayback Machine (archived copies of the watch page).

Usage (from the VS Code terminal):
  python recover.py                       -> asks you for a playlist link
  python recover.py "<playlist link>"     -> runs on that playlist
  python recover.py "<link>" --all        -> also lists every working song
  python recover.py "<link>" --browser firefox
                                          -> use your browser's login, for
                                             private playlists
"""

import argparse
import csv
import html
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import requests
    import yt_dlp
except ImportError:
    print("Missing libraries. Run this first:\n    pip install -U yt-dlp requests")
    sys.exit(1)

HERE = Path(__file__).resolve().parent
DB_FILE = HERE / "songs_db.json"
RESULTS_DIR = HERE / "results"

UNAVAILABLE_TITLES = {
    "[private video]",
    "[deleted video]",
    "[unavailable video]",
    "private video",
    "deleted video",
}

# Titles in archived pages that are not a real video title.
JUNK_TITLES = {
    "", "youtube", "- youtube", "before you continue to youtube",
    "before you continue", "youtube - broadcast yourself.",
}

HTTP = requests.Session()
HTTP.headers["User-Agent"] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
class C:
    """Terminal colours (VS Code's terminal supports these)."""
    GREEN = "\033[92m"
    RED = "\033[91m"
    YELLOW = "\033[93m"
    CYAN = "\033[96m"
    DIM = "\033[2m"
    BOLD = "\033[1m"
    END = "\033[0m"


def get(url, **kw):
    """GET with retries; returns a Response or None."""
    for attempt in range(3):
        try:
            r = HTTP.get(url, timeout=60, **kw)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(3 * (attempt + 1))
                continue
            return r
        except requests.RequestException:
            time.sleep(2 * (attempt + 1))
    return None


def load_db():
    if DB_FILE.exists():
        try:
            return json.loads(DB_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {}


def save_db(db):
    DB_FILE.write_text(json.dumps(db, indent=2, ensure_ascii=False), encoding="utf-8")


def is_unavailable(entry):
    title = (entry.get("title") or "").strip().lower()
    if title in UNAVAILABLE_TITLES or not title:
        return True
    availability = entry.get("availability")
    return availability in ("private", "needs_auth", "subscriber_only") and title.startswith("[")


def clean_title(raw):
    if not raw:
        return None
    t = html.unescape(raw).strip()
    t = re.sub(r"\s*-\s*YouTube\s*$", "", t).strip()
    if t.lower() in JUNK_TITLES or t.lower() in UNAVAILABLE_TITLES:
        return None
    return t


# --------------------------------------------------------------------------- #
# Step 1: read the playlist
# --------------------------------------------------------------------------- #
def fetch_playlist(url, browser=None):
    opts = {
        "extract_flat": "in_playlist",
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": True,
        "skip_download": True,
    }
    if browser:
        opts["cookiesfrombrowser"] = (browser,)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise RuntimeError("Could not read that playlist. Is the link right, and is it public/unlisted?")
    entries = [e for e in (info.get("entries") or []) if e and e.get("id")]
    return info.get("title") or "Playlist", entries


# --------------------------------------------------------------------------- #
# Step 2: recovery sources
# --------------------------------------------------------------------------- #
def from_oembed(video_id):
    r = get("https://www.youtube.com/oembed",
            params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"})
    if r is not None and r.ok:
        try:
            d = r.json()
            title = clean_title(d.get("title"))
            if title:
                return {"title": title, "channel": d.get("author_name"), "source": "YouTube oEmbed"}
        except ValueError:
            pass
    return None


def parse_watch_page(page):
    """Pull the title (and channel if possible) out of an archived watch page."""
    patterns = [
        r'<meta\s+name="title"\s+content="([^"]*)"',
        r'<meta\s+property="og:title"\s+content="([^"]*)"',
        r'"videoDetails"\s*:\s*\{[^{}]*?"title"\s*:\s*"((?:[^"\\]|\\.)*)"',
        r'<span[^>]*id="eow-title"[^>]*title="([^"]*)"',
        r'<h1[^>]*class="[^"]*watch-title[^"]*"[^>]*>\s*<span[^>]*>([^<]+)<',
        r"<title>([^<]*)</title>",
    ]
    title = None
    for p in patterns:
        m = re.search(p, page, re.I | re.S)
        if m:
            raw = m.group(1)
            if p.startswith('"videoDetails"'):
                try:
                    raw = json.loads(f'"{raw}"')
                except ValueError:
                    pass
            title = clean_title(raw)
            if title:
                break
    if not title:
        return None, None

    channel = None
    for p in [
        r'<link\s+itemprop="name"\s+content="([^"]*)"',
        r'"ownerChannelName"\s*:\s*"((?:[^"\\]|\\.)*)"',
        r'"author"\s*:\s*"((?:[^"\\]|\\.)*)"',
        r'<div class="yt-user-info">\s*<a[^>]*>([^<]+)</a>',
    ]:
        m = re.search(p, page, re.I | re.S)
        if m:
            try:
                channel = html.unescape(json.loads(f'"{m.group(1)}"'))
            except ValueError:
                channel = html.unescape(m.group(1))
            break
    return title, channel


def from_wayback(video_id, max_snapshots=10):
    """Look through archived copies of the watch page, newest first."""
    r = get("https://web.archive.org/cdx/search/cdx", params={
        "url": f"youtube.com/watch?v={video_id}",
        "matchType": "prefix",
        "output": "json",
        "fl": "timestamp,original,statuscode",
        "filter": "statuscode:200",
        "collapse": "digest",
        "limit": "-60",
    })
    snapshots = []
    if r is not None and r.ok:
        try:
            rows = r.json()[1:]  # first row is the header
            # The prefix match may include other IDs that start the same way; keep exact ones.
            snapshots = [row for row in rows
                         if re.search(rf"[?&]v={re.escape(video_id)}(?![A-Za-z0-9_-])", row[1])]
        except ValueError:
            snapshots = []

    if not snapshots:
        # Fallback: ask the simpler "closest snapshot" API.
        a = get("https://archive.org/wayback/available",
                params={"url": f"youtube.com/watch?v={video_id}"})
        if a is not None and a.ok:
            try:
                closest = a.json().get("archived_snapshots", {}).get("closest")
                if closest and closest.get("available"):
                    snapshots = [[closest["timestamp"], f"https://www.youtube.com/watch?v={video_id}", "200"]]
            except ValueError:
                pass

    for ts, original, _ in sorted(snapshots, key=lambda s: s[0], reverse=True)[:max_snapshots]:
        page = get(f"https://web.archive.org/web/{ts}id_/{original}")
        if page is None or not page.ok:
            continue
        title, channel = parse_watch_page(page.text)
        if title:
            date = datetime.strptime(ts[:8], "%Y%m%d").strftime("%Y-%m-%d")
            return {"title": title, "channel": channel, "source": f"Wayback Machine ({date})"}
        time.sleep(0.5)
    return None


def recover(video_id, db):
    if video_id in db and db[video_id].get("title"):
        rec = db[video_id]
        return {"title": rec["title"], "channel": rec.get("channel"),
                "source": f"Your saved history (seen {rec.get('seen', '?')})"}
    for fn in (from_oembed, from_wayback):
        found = fn(video_id)
        if found:
            return found
    return None


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main():
    if sys.platform == "win32":
        import os
        os.system("")  # turns on colour support in older Windows terminals
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except AttributeError:
            pass

    ap = argparse.ArgumentParser(description="Find the titles of private/deleted videos in a YouTube playlist.")
    ap.add_argument("url", nargs="?", help="YouTube playlist link")
    ap.add_argument("--all", action="store_true", help="also print every working video")
    ap.add_argument("--browser", help="read cookies from this browser (firefox, edge, chrome, brave...) "
                                      "for private playlists")
    args = ap.parse_args()

    url = args.url or input(f"{C.BOLD}Paste your YouTube playlist link:{C.END} ").strip()
    if not url:
        print("No link given.")
        return

    print(f"\n{C.CYAN}Reading playlist...{C.END}")
    try:
        name, entries = fetch_playlist(url, args.browser)
    except Exception as e:  # noqa: BLE001 - show any yt-dlp error in plain words
        print(f"{C.RED}Error: {e}{C.END}")
        return

    db = load_db()
    today = datetime.now().strftime("%Y-%m-%d")
    working, missing = [], []
    for i, e in enumerate(entries, 1):
        (missing if is_unavailable(e) else working).append((i, e))

    # Remember every working video so future losses can be recovered instantly.
    for _, e in working:
        db[e["id"]] = {"title": e.get("title"), "channel": e.get("channel") or e.get("uploader"),
                       "seen": today}
    save_db(db)

    print(f"{C.BOLD}{name}{C.END}: {len(entries)} videos, "
          f"{C.GREEN}{len(working)} working{C.END}, {C.RED}{len(missing)} private/deleted{C.END}\n")

    if args.all:
        for i, e in working:
            print(f"  {C.DIM}#{i:<4}{C.END} {e.get('title')}  {C.DIM}({e.get('channel') or ''}){C.END}")
        print()

    if not missing:
        print(f"{C.GREEN}No missing videos. Your songs are all there.{C.END}")
        print(f"{C.DIM}(All {len(working)} titles are saved in {DB_FILE.name} in case any vanish later.){C.END}")
        return

    rows = []
    for n, (i, e) in enumerate(missing, 1):
        vid = e["id"]
        status = e.get("title") or "[Unavailable]"
        print(f"{C.YELLOW}[{n}/{len(missing)}]{C.END} #{i} {vid} {C.DIM}{status}{C.END} ... ", end="", flush=True)
        found = recover(vid, db)
        if found:
            ch = f"  {C.DIM}by {found['channel']}{C.END}" if found.get("channel") else ""
            print(f"\n      {C.GREEN}{C.BOLD}{found['title']}{C.END}{ch}")
            print(f"      {C.DIM}source: {found['source']}{C.END}")
        else:
            print(f"\n      {C.RED}Not found in any archive.{C.END}")
            print(f"      {C.DIM}Try searching the ID: https://www.google.com/search?q=%22{vid}%22{C.END}")
            print(f"      {C.DIM}or: https://filmot.com/search/{vid}/1{C.END}")
        rows.append({
            "position": i,
            "video_id": vid,
            "status": status,
            "recovered_title": found["title"] if found else "",
            "channel": (found or {}).get("channel") or "",
            "source": found["source"] if found else "",
            "url": f"https://www.youtube.com/watch?v={vid}",
        })
        time.sleep(0.3)

    RESULTS_DIR.mkdir(exist_ok=True)
    safe = re.sub(r"[^\w\- ]", "", name)[:60].strip() or "playlist"
    out = RESULTS_DIR / f"{safe} - {datetime.now():%Y-%m-%d %H%M}.csv"
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    got = sum(1 for r in rows if r["recovered_title"])
    print(f"\n{C.BOLD}Recovered {got} of {len(rows)} missing titles.{C.END}")
    print(f"Results saved to: {out}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
