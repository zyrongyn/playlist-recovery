# YouTube Playlist Song Recovery Bot

Videos in YouTube playlists sometimes go private or get deleted. The playlist keeps a `[Private video]` or `[Deleted video]` placeholder but hides what the video was. This bot takes a playlist link, finds every one of those placeholders and tries to recover the original title and channel.

## How it finds titles

For each missing video it checks, in order:

1. **Your local history (`songs_db.json`)**: every run saves the title of every working video. If one disappears later, the bot already knows what it was.
2. **YouTube oEmbed**: sometimes still returns a title for videos that are only unavailable.
3. **Wayback Machine**: archived copies of the video's watch page on archive.org.

If none of these has the title, the bot prints search links (Google, Filmot) for the video ID so you can look it up by hand.

## Setup

Requires Python 3.9 or newer.

```bash
pip install -r requirements.txt
```

## Usage

```bash
python recover.py                          # asks for a playlist link
python recover.py "<playlist link>"        # runs on that link
python recover.py "<link>" --all           # also lists every working video
python recover.py "<link>" --browser firefox   # private playlists: uses your browser's YouTube login
```

`--browser` accepts `firefox`, `edge`, `chrome`, `brave` and the other browsers yt-dlp supports. On Windows, Firefox is the most reliable. Chrome and Edge may need to be fully closed first.

Results are printed in the terminal and also saved as a CSV file in the `results/` folder.

## Tip

Run the bot on your playlists **while all the videos still work**. That saves every title to `songs_db.json`, so anything that disappears later can be recovered instantly, even if no archive ever saved it.

## Limitations

- Not every video can be recovered. A video that never got many views may never have been archived.
- Wayback Machine lookups are slow: each missing video can take up to about 30 seconds.
