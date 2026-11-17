# ytrec — YouTube live recorder & downloader

Record YouTube live streams (on demand, or automatically whenever a watched
channel goes live) and download regular videos/playlists as **video** or
**audio only**. Comes with a web dashboard and a CLI. Built on
[yt-dlp](https://github.com/yt-dlp/yt-dlp) + ffmpeg.

## Install

Requires Python 3.10+ and **ffmpeg** on your PATH
(`brew install ffmpeg`, `sudo apt install ffmpeg`, or `winget install ffmpeg`).

```bash
pip install -e .
```

Keep yt-dlp up to date. YouTube changes often:

```bash
pip install -U yt-dlp
```

## Web dashboard

```bash
ytrec serve            # http://127.0.0.1:8765
```

- **Record live**: paste a live URL (or `@handle`) and hit Record. Stop finalises the file cleanly.
- **Download video / audio**: paste a video or playlist URL, then pick
  - Video: MP4 / MKV / WebM, max quality from best down to 360p, optional subtitles
  - Audio only: MP3 / M4A / Opus / FLAC / WAV, best VBR or 320/192/128 kbps
  - "Whole playlist" downloads every item into a folder named after the playlist
- **Watched channels**: add channels and they are recorded automatically when they go live.
- **Settings**: output folder, check interval, live quality/container, record-from-start, cookies file.

## CLI

```bash
# live streams
ytrec record https://www.youtube.com/watch?v=XXXX       # waits if the stream is only scheduled
ytrec record @SomeChannel --from-start                  # current live, including the DVR buffer
ytrec add https://www.youtube.com/@SomeChannel          # add to the watch list
ytrec watch                                             # auto-record watched channels (terminal)
ytrec list                                              # show watched channels + live status

# regular videos
ytrec download URL                                      # best quality MP4
ytrec download URL -q 720 -f mkv --subs                 # ≤720p MKV with subtitles
ytrec download URL -a                                   # MP3 audio (best quality)
ytrec download URL -a -f flac                           # lossless-container audio
ytrec download URL -a --bitrate 192K                    # 192 kbps MP3
ytrec download PLAYLIST_URL -p -a                       # whole playlist as MP3s
ytrec download URL1 URL2 URL3                           # several at once
```

Press Ctrl+C once to stop and finalise files, twice to force-quit.
Global options: `-o DIR` (output folder), `--config FILE`, `-v`.

## Where files go

```
~/ytrec-recordings/
  <Channel>/2026-11-17 <title> [<id>].mkv     # live recordings
  downloads/video/<title> [<id>].mp4
  downloads/audio/<title> [<id>].mp3
  downloads/{video,audio}/<Playlist>/01 - <title> [<id>].ext
```

Settings and the watch list are stored in `~/.ytrec/config.json`.

## Tips

- **Members-only / age-restricted**: export your browser cookies to a `cookies.txt`
  file (e.g. with a "Get cookies.txt" extension) and set it in Settings.
- **Live MKV vs MP4**: MKV (default) stays playable if a recording is cut off unexpectedly.
- **Run it 24/7**: start `ytrec serve --host 0.0.0.0` on a home server or NAS
  (behind your firewall, since the dashboard has no login).

## Legal

Only record or download content you have the right to. Downloading may break
YouTube's Terms of Service, and copyright law applies.
