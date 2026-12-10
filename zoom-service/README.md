# Standalone Zoom Recorder

The main Compose project includes **Record Zoom** on the existing dashboard. Use
[the combined setup](../README.md#record-a-zoom-meeting) to manage both recorders with one login.
The instructions below run the Zoom-only dashboard.

Host a password-protected Zoom recorder on a Linux server with Docker. The container includes
Chromium, virtual display and audio devices, and FFmpeg. Recording needs no API key, paid recording
service, Zoom desktop installation, or running dashboard tab.

## Run on your server

From the repository root:

```bash
cd zoom-service
cp .env.example .env
# Set ZOOM_PASSWORD in .env to your own password.
docker compose up -d --build
```

The dashboard listens on `127.0.0.1:8766` by default. Put it behind your HTTPS reverse proxy
and set `ZOOM_SECURE_COOKIES=1` when serving it over HTTPS. For per-client login throttling,
set `ZOOM_TRUSTED_PROXY` to the proxy's IP as seen by Waitress and configure that proxy to
replace `X-Forwarded-For` and `X-Forwarded-Proto` on incoming requests. Leave the setting
empty for direct access. Set `ZOOM_PORT` in `.env` to use a different host port.

Chromium requires unprivileged user namespaces on the Docker host. Compose enables its
namespace sandbox with the [upstream Playwright seccomp profile](https://github.com/microsoft/playwright/blob/v1.64.1/utils/docker/seccomp_profile.json)
plus `chroot` for Chromium's inner sandbox when the container drops all capabilities.
Use `docker compose logs -f` to view service logs.

## Recording quality and GPU setup

The recorder captures the server browser at 1920×1080 and 30 FPS. It encodes H.264 with
a 3.2 Mbps video target and 4.2 Mbps video cap, plus AAC at 128 kbps. Expect roughly 1.5 GB
per hour at the target rate. Actual size depends on the scene and encoder.

The default Compose service runs on the CPU if the container has no GPU. To expose a GPU,
run one of these commands from `zoom-service`:

- **Intel or AMD VAAPI.** Set `ZOOM_RENDER_DEVICE` in `.env` if your render node differs
  from `/dev/dri/renderD128`. Set `ZOOM_RENDER_GID` to the numeric group ID from
  `stat -c '%g' /dev/dri/renderD128`, using your render node path.
  Run `docker compose -f compose.yaml -f compose.vaapi.yaml up -d --build`.
- **NVIDIA NVENC.** Install the NVIDIA driver and NVIDIA Container Toolkit on the host.
  Run `docker compose -f compose.yaml -f compose.nvidia.yaml up -d --build`.
  [Docker GPU setup](https://docs.docker.com/compose/how-tos/gpu-support/)

The recorder checks that the selected hardware encoder can encode video. It uses CPU H.264
if the check fails. It also switches to CPU if hardware encoding exits with an error or
stops writing media mid-recording.
The dashboard shows the current encoder. If a switch happens after video was recorded,
the hardware and CPU portions are saved as separate files.

## Record a meeting

1. Sign into the recorder and paste a direct Zoom invite. Choose **Join automatically**
   or enter a **Join time** and select **Schedule join**. Automatic joining uses Zoom's
   browser join controls. **Open manually** opens the same preview for a manual join.
2. Use the preview if Zoom needs sign-in, verification, or a passcode you hadn't supplied.
   The host must allow browser joining and may need to admit the recorder from the
   waiting room. [Zoom browser join instructions](https://support.zoom.com/hc/en/article?id=zm_kb&sysparm_article=KB0059553)
3. Get permission and select **Record on join** when setting up an automatic join, or
   click **Start recording** once you're in the call. Automatic recording waits for
   Zoom's meeting and computer audio controls. Capture continues if you close the dashboard.
4. Use **Stop and save** to finish the file or **Leave meeting** to save it and close the server
   browser. You can also choose a recording duration before starting. Download the MKV from
   the dashboard, or click **Delete** beside it to remove it from the server.

Scheduled times use the dashboard browser's time zone. Click a scheduled join to edit it.
The invite link and passcode aren't shown again: leave them blank to keep the saved ones.
An invite for a different meeting drops the saved passcode, and **Remove the saved passcode**
clears it.
Pending invites and passcodes are
stored in the worker's settings volume and removed when the join opens, expires, or is
canceled. A pending join can start up to ten minutes late if the worker was busy or offline.

## Signed-in meetings

Some meetings only admit signed-in Zoom users. Click **Sign in to Zoom**, sign in through the
preview with any method Zoom offers, tick **Stay signed in** if Zoom shows it, then click **Done**. The worker keeps that browser profile
in `/data/zoom-profile` and opens it for joins marked **Join signed in**, whether automatic,
manual or scheduled. If Zoom has signed the profile out, the join stops at Zoom's sign-in page
and asks you to sign in through the preview. Google sign-in only works from **Sign in to Zoom**:
Google refuses browsers that are being automated, which an automatic join is. The server browser has no toolbar, so use **Back** under
the preview to leave a page you didn't mean to open. Back asks first outside sign-in, because in a
meeting it leaves the call, and it isn't available while recording. **Sign out of Zoom** deletes the profile.

The profile folder (`zoom-settings/zoom-profile/` in the Portainer stack) holds a working Zoom
login. Protect it like a password.

Each service instance handles one meeting at a time. Stop manually or set a duration for calls
that end while the Zoom browser stays open. Recordings are stored in a persistent Docker volume
mounted at `/recordings` and kept until you remove them. Joins that aren't signed in get a fresh
browser profile, which the service discards when you leave.

## Crash recovery

The recorder writes 60-second MKV segments to the recordings volume. On a normal stop or
container restart, it assembles the readable segments into a downloadable MKV, including any
readable video from the last interrupted segment. It checks that the assembled file contains
the expected video and audio packets before removing source segments. If assembly fails, the
dashboard lists the playable segments individually. Read errors leave the affected files
available for retry on restart, and malformed media is retained under `/recordings/.unverified`.
Keep the recordings volume across restarts and allow temporary disk space for the assembled copy.

Recovery restores the media already captured. To continue recording a live meeting after a
restart, open its invite and rejoin in the server browser. Meeting credentials and browser
profiles stay out of the recordings volume.
