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

## Run it on a home server (Docker)

Prebuilt images for amd64 and arm64 are published to
`ghcr.io/awu05/youtube-downloader` for every version tag. On the server you only need
`docker-compose.yml` and `.env`:

```bash
cp .env.example .env                  # then set YTREC_PASSWORD (and TZ, paths) in .env
docker compose pull                   # get the published image
docker compose up -d --no-build       # dashboard at http://<server-ip>:8765
docker compose logs -f                # follow logs
docker compose down                   # stop (in-progress recordings are finalised)
```

To update: `docker compose pull && docker compose up -d --no-build`. To build from source
instead, use `docker compose up -d --build`.

### Publishing a new version

Push a version tag (or publish a GitHub release, which creates one):

```bash
git tag v1.0.0 && git push origin v1.0.0
```

The *Publish Docker image* workflow then builds and pushes `1.0.0`, `1.0`, `1` and `latest`.
Pre-release tags like `v1.1.0-rc.1` get only their own tag, not `latest`.

- **Login**: the dashboard asks for `YTREC_PASSWORD`. Sessions last 30 days; use *Sign out* to end one.
- **Auto-download**: when a recording or download finishes, an open dashboard tab saves the file to
  that device (toggle *Auto-download to this device*, remembered per browser). Playlists are listed
  under *Files on server* instead.
- **Files on server**: every file with its size and when it will be deleted, plus *Download* and
  *Delete* buttons, *Clean up expired* and *Delete all*. Files of a recording that is still running
  are never deleted.
- **Automatic cleanup**: the recordings folder is a cache. Any file older than *Keep files on server*
  (Settings, default 3 days, 0 = forever) is deleted, checked every 30 minutes.

| `.env` setting         | Default        | What it does                                              |
|------------------------|----------------|-----------------------------------------------------------|
| `YTREC_PASSWORD`       | (required)     | dashboard password                                        |
| `YTREC_PORT`           | `8765`         | port on the server                                        |
| `RECORDINGS_DIR`       | `./recordings` | where recordings/downloads are kept (until cleaned up)    |
| `CONFIG_DIR`           | `./config`     | `config.json`, `history.json`, login secret, `cookies.txt` |
| `TZ`                   | `UTC`          | time zone for timestamps, e.g. `America/New_York`         |
| `YTREC_SECURE_COOKIES` | `0`            | set to `1` when serving over HTTPS                        |

The output folder is fixed to `/recordings` inside the container, so leave the Output folder
setting alone. For cookies, put `cookies.txt` in the config folder and set the cookies file to
`/config/cookies.txt`.

**Reaching it from outside your home**: don't forward the port on your router. Use a VPN such as
Tailscale or WireGuard, or a reverse proxy with HTTPS (Caddy, nginx, Cloudflare Tunnel) and set
`YTREC_SECURE_COOKIES=1`.

To use the CLI against the container: `docker compose exec ytrec ytrec --config /config/config.json -o /recordings list`.
To update yt-dlp, rebuild with `docker compose build --no-cache && docker compose up -d`.

## Web dashboard

```bash
YTREC_PASSWORD=secret ytrec serve   # http://127.0.0.1:8765 (no login if YTREC_PASSWORD is unset)
```

- **Record live**: paste a live URL (or `@handle`), optionally **Check stream** to preview it, then pick a mode:
  - *From now*: record from the current moment, until it ends or for 15 min to 4 h
  - *Full stream*: record from the broadcast start (stream must be live or just ended)
  - *Time range*: e.g. `00:10:00 → 00:40:00` from the broadcast start; fetches up to the end time, then trims
  - Quality (Default / 4K / 1080p / 720p / 480p / Audio only) and **Include live chat** (`.live_chat.json`)
  - Stop finalises the file cleanly.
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
ytrec record @SomeChannel --from-start                  # current live, from the broadcast start
ytrec record URL --duration 30 -q 720 --chat            # next 30 min at ≤720p, plus live chat
ytrec record URL --range 0:10:00 0:40:00                # just that segment of the broadcast
ytrec record URL -a                                     # audio only (.m4a)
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
