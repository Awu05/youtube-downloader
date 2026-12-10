# ytrec — YouTube live recorder & downloader

Record YouTube live streams (on demand, or automatically whenever a watched
channel goes live), download regular videos/playlists as **video** or
**audio only**, and record Zoom calls from the web dashboard. Built on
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

Clone the repository on your Linux Docker host. Start the main service from
the repository root. Compose starts its Zoom worker automatically.

```bash
cp .env.example .env                  # then set YTREC_PASSWORD (and TZ, paths) in .env
docker compose up -d --build ytrec    # dashboard at http://<server-ip>:8765
docker compose logs -f                # follow logs
docker compose down                   # stop (in-progress recordings are finalised)
```

After updating the checkout, rerun `docker compose up -d --build ytrec`.

### Deploy with Portainer

1. On a Linux **Docker Standalone** endpoint, open **Stacks → Add stack → Git repository**.
2. Select the repository and branch containing this code. Set the Compose path to
   [`docker-compose.portainer.yml`](docker-compose.portainer.yml).
3. Under **Environment variables**, set `YTREC_PASSWORD` for the dashboard login.
   Set `PORTAINER_DATA_DIR` to a dedicated absolute directory on the Docker host,
   such as `/srv/ytrec`. Optionally set `YTREC_PORT` and `TZ`, or pin both
   images to the same published version with `YTREC_TAG`.
4. Deploy the stack and open `http://<server-ip>:8765` or your configured port.
   The **Record Zoom** tab uses the same login.

The stack uses prebuilt dashboard and Zoom images. Publish both from the same revision
using the workflow below, or load compatible images onto the Docker endpoint and set
`YTREC_IMAGE` and `ZOOM_IMAGE` to their names. For private packages, configure GHCR
credentials in Portainer. Everything the stack keeps lives under `PORTAINER_DATA_DIR`:
`config/` holds the dashboard settings, `zoom-settings/` holds the Zoom schedule,
`zoom-auth/` holds the token the dashboard uses to reach the Zoom worker, and
`recordings/` holds YouTube downloads in `downloads/` and Zoom recordings in
`zoom-recordings/`. If you used an earlier Portainer stack, its settings stay in the old
`dashboard-config` and `zoom-settings` volumes, and its recordings stay in
`PORTAINER_RECORDINGS_DIR` or the `dashboard-recordings` volume. Stop the stack before
copying those files into the new folders.

`zoom-settings/zoom-profile/` holds a working Zoom login when you use **Sign in to Zoom**.
Protect it like a password, and use **Sign out of Zoom** to remove it.

To build the images directly on the Docker endpoint, run these commands from the
repository root, then use the two resulting image names in Portainer:

```bash
docker build -t local/ytrec:portainer .
docker build -f zoom-service/Dockerfile -t local/ytrec-zoom:portainer .
```

Git deployment places the Chromium seccomp profile alongside the Compose file.
For **Upload** or **Web editor**, make
[`zoom-service/chromium-seccomp.json`](zoom-service/chromium-seccomp.json) available
to the Portainer process and set `ZOOM_SECCOMP_PROFILE` to that absolute path.
Keep it outside `recordings/`, where the dashboard would list and clean it up as a
recording file. Portainer reads the profile from inside its own container, so mount that
folder into Portainer at the same path it has on the host.
The Docker host needs unprivileged user namespaces for Chromium.
[Portainer stack documentation](https://docs.portainer.io/user/docker/stacks/add)

For GPU encoding with Git deployment, add `zoom-service/compose.nvidia.yaml` or
`zoom-service/compose.vaapi.yaml` under **Additional paths** and follow the
[GPU setup instructions](zoom-service/README.md#recording-quality-and-gpu-setup).

### Publishing a new version

Push a version tag (or publish a GitHub release, which creates one):

```bash
git tag v1.0.0 && git push origin v1.0.0
```

The *Publish Docker images* workflow publishes the dashboard and the `-zoom` worker image
to GHCR with the same `1.0.0`, `1.0`, `1` and `latest` tags. Pre-release tags such as
`v1.1.0-rc.1` get their own version tag without changing `latest`.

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
| `RECORDINGS_DIR`       | `./recordings` | common folder for YouTube downloads and Zoom recordings   |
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

### Record a Zoom meeting

1. Sign in to the main dashboard on port `8765` and select **Record Zoom**.
2. Paste the invite and click **Join automatically**, or set a **Join time** and click
   **Schedule join**. The date and time use your dashboard browser's time zone.
   Click a join under **Scheduled joins** to change its time, invite, display name,
   passcode or recording setting.
3. Select **Record on join** if you have permission and want unattended recording.
   For manual capture, click **Start recording** after joining. Use **Stop and save**
   and then **Download** or **Delete** under **Recordings**.
   While a recording runs, the **Record Zoom** tab shows a red dot, and the status line
   shows how long it has been recording.

Use the preview for sign-in, verification, or prompts automation cannot complete.
For meetings that only admit signed-in Zoom users, click **Sign in to Zoom**, sign in
through the preview (use **Back** under the preview to undo a wrong turn), and click **Done**. The sign-in is kept for joins marked
**Join signed in**, including scheduled ones. Other joins stay anonymous guests.
Zoom's waiting-room and browser-join settings still apply. Scheduled joins survive a
restart. If the worker is busy or offline, it can still join within ten minutes after
the scheduled time.

Compose starts the Zoom worker with `ytrec`. It uses the main dashboard login
and runs on Docker's private network.
Zoom files go in `zoom-recordings/` under `RECORDINGS_DIR`, or under
`PORTAINER_DATA_DIR/recordings` for Portainer. Manage Zoom files from **Record Zoom**. YouTube cleanup and **Delete all**
only see the YouTube files. A one-time setup service prepares the Zoom folder at startup.

Existing Zoom files stay in their original Docker volume. To bring them into the
dashboard, stop the recorder and copy the saved MKVs into the new `zoom-recordings/`
folder.

The Docker host must allow unprivileged user namespaces for Chromium. For GPU setup,
see the [Zoom recorder guide](zoom-service/README.md#recording-quality-and-gpu-setup). Run the appropriate override
from the repository root, for example
`docker compose -f docker-compose.yml -f zoom-service/compose.nvidia.yaml up -d --build ytrec`.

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
