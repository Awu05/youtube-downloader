"""Command line entry point: `ytrec serve | record | watch | add | list`."""
from __future__ import annotations

import argparse
import logging
import shutil
import signal
import sys
import time
from pathlib import Path

from .config import DEFAULT_PATH, ConfigStore
from .history import HistoryStore
from .monitor import Monitor, check_live, live_url_for
from .recorder import AUDIO_FORMATS, VIDEO_FORMATS, DownloadOptions, LiveOptions, RecordingManager


def _fmt(sec: int) -> str:
    h, rem = divmod(sec, 3600)
    return f"{h:d}:{rem // 60:02d}:{rem % 60:02d}"


def _follow(manager: RecordingManager, monitor: Monitor | None = None) -> None:
    """Print a status line until Ctrl+C (then stop recordings cleanly)."""
    stopping = False

    def on_sigint(*_):
        nonlocal stopping
        if stopping:
            sys.exit(1)
        stopping = True
        print("\nStopping — finalising files (Ctrl+C again to force)…")
        if monitor:
            monitor.stop()
        manager.stop_all()

    signal.signal(signal.SIGINT, on_sigint)
    last = ""
    while True:
        recs = manager.list()
        active = [r for r in recs if r.active]
        if stopping and not active:
            break
        if not monitor and recs and not active:
            break
        parts = [f"[{r.status}] {r.title[:40] or r.url} "
                 + (f"{r.progress or 0:.0f}% {r.item} {r.speed} ETA {r.eta}" if r.kind == "download"
                    else f"{_fmt(r.to_dict()['duration'])} {r.size}")
                 for r in active]
        line = " | ".join(parts) or ("watching… no channel live" if monitor else "starting…")
        if line != last:
            print("\r" + line.ljust(len(last)), end="", flush=True)
            last = line
        time.sleep(1)
    print()
    for r in manager.list():
        print(f"{r.status:9} {r.output_file or r.url}")
        if r.status == "failed":
            print("   " + "\n   ".join(list(r.log)[-5:]))


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="ytrec", description="Record YouTube live streams and download videos/audio.")
    p.add_argument("--config", type=Path, default=DEFAULT_PATH, help="config file path")
    p.add_argument("-o", "--output-dir", help="override output directory")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("serve", help="run web dashboard + channel monitor")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8765)

    rp = sub.add_parser("record", help="record one stream now (waits if scheduled)")
    rp.add_argument("url", help="video URL, or channel/@handle (records its current live)")
    rp.add_argument("--from-start", action="store_true", help="record the full stream from the broadcast start")
    rp.add_argument("--duration", type=int, default=0, metavar="MIN", help="stop after this many minutes")
    rp.add_argument("--range", nargs=2, metavar=("START", "END"),
                    help="record only this segment, e.g. --range 0:10:00 0:40:00 (from the broadcast start)")
    rp.add_argument("-q", "--quality", type=int, default=0, metavar="HEIGHT",
                    help="max height, e.g. 1080 or 720 (default: Settings quality)")
    rp.add_argument("-a", "--audio", action="store_true", help="audio only")
    rp.add_argument("--chat", action="store_true", help="also save the live chat (.live_chat.json)")

    dl = sub.add_parser("download", help="download regular videos/playlists as video or audio")
    dl.add_argument("urls", nargs="+", help="one or more video or playlist URLs")
    dl.add_argument("-a", "--audio", action="store_true", help="audio only")
    dl.add_argument("-f", "--format", help=f"video: {'/'.join(VIDEO_FORMATS)} (default mp4); "
                                           f"audio: {'/'.join(AUDIO_FORMATS)} (default mp3)")
    dl.add_argument("-q", "--quality", type=int, default=0, metavar="HEIGHT",
                    help="max video height, e.g. 1080 or 720 (default: best)")
    dl.add_argument("--bitrate", default="0", help="audio quality: 0 (best VBR) … 10, or e.g. 192K")
    dl.add_argument("-p", "--playlist", action="store_true", help="download the whole playlist")
    dl.add_argument("--subs", action="store_true", help="embed English subtitles (video)")

    sub.add_parser("watch", help="monitor saved channels in the terminal and auto-record")
    ap = sub.add_parser("add", help="add a channel to the watch list")
    ap.add_argument("url")
    ap.add_argument("--name", default="")
    dp = sub.add_parser("remove", help="remove a channel from the watch list")
    dp.add_argument("url")
    sub.add_parser("list", help="show watched channels and whether they're live")

    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(name)s: %(message)s")

    if not shutil.which("ffmpeg"):
        print("warning: ffmpeg not found on PATH — recording live streams requires it.", file=sys.stderr)

    store = ConfigStore(a.config)
    if a.output_dir:
        store.settings.output_dir = a.output_dir
        store.locked.add("output_dir")   # e.g. Docker's /recordings mount: can't be changed from the dashboard
    history = HistoryStore(Path(a.config).parent / "history.json")
    manager = RecordingManager(lambda: store.settings, on_finished=history.add)
    monitor = Monitor(store, manager)

    if a.cmd == "add":
        ch = store.add_channel(a.url, a.name)
        print(f"watching {ch.name} ({ch.url})")
    elif a.cmd == "remove":
        print("removed" if store.remove_channel(a.url) else "not found")
    elif a.cmd == "list":
        if not store.settings.channels:
            print("no channels — add one with: ytrec add https://www.youtube.com/@handle")
        for ch in store.settings.channels:
            info = check_live(live_url_for(ch.url), store.settings.cookies_file)
            state = f"LIVE: {info['title']}" if info else "offline"
            print(f"{'*' if ch.enabled else ' '} {ch.name:25} {state}")
    elif a.cmd == "record":
        mode = "range" if a.range else "full" if a.from_start else "now"
        lo = LiveOptions(mode=mode, duration=a.duration * 60, max_height=-1 if a.audio else a.quality,
                         chat=a.chat, **({"start": a.range[0], "end": a.range[1]} if a.range else {}))
        try:
            lo.validate()
        except ValueError as e:
            sys.exit(str(e))
        rec = manager.start(live_url_for(a.url) if "youtube.com/@" in a.url or a.url.startswith("@") else a.url,
                            opts=lo)
        print(f"recording: {rec.label}")
        _follow(manager)
    elif a.cmd == "download":
        mode = "audio" if a.audio else "video"
        opts = DownloadOptions(mode=mode, format=a.format or ("mp3" if a.audio else "mp4"),
                               max_height=a.quality, audio_quality=a.bitrate,
                               playlist=a.playlist, subtitles=a.subs)
        try:
            opts.validate()
        except ValueError as e:
            sys.exit(str(e))
        for u in a.urls:
            manager.download(u, opts)
        _follow(manager)
    elif a.cmd == "watch":
        if not store.settings.channels:
            sys.exit("no channels to watch — add one with: ytrec add <channel url>")
        monitor.start()
        _follow(manager, monitor)
    elif a.cmd == "serve":
        from waitress import serve

        from .storage import Storage
        from .web import create_app
        storage = Storage(lambda: store.settings, manager)
        app = create_app(store, manager, monitor, history, storage)
        monitor.start()
        storage.start()
        print(f"ytrec dashboard: http://{a.host}:{a.port}  (recordings → {store.settings.output_dir}, "
              f"kept {store.settings.retention_days or 'forever'} day(s))")
        try:
            # production WSGI server; enough threads for long file downloads + dashboard polling
            serve(app, host=a.host, port=a.port, threads=16, channel_timeout=300, ident="ytrec")
        finally:
            storage.stop()
            monitor.stop()
            manager.stop_all()
            # let each job finalise its file and write its history entry before exiting
            deadline = time.time() + 25
            while time.time() < deadline and any(r._proc and not r._done for r in manager.list()):
                time.sleep(0.2)


if __name__ == "__main__":
    main()
