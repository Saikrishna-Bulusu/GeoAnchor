#!/usr/bin/env python3
"""Record the dashboard to an MP4 while a run plays, with no screen attached.

    .venv/bin/python scripts/record_dashboard.py --out demo/dashboard_scene10.mp4

Opens the dashboard in headless Chromium, captures it through the DevTools
screencast (frames arrive whenever the page repaints, stamped on arrival) and
assembles them into a constant-rate H.264 video with ffmpeg, each frame held
until the next one arrived -- so the video runs in real time and a latency
the dashboard shows is a latency the viewer sees.

`--tour` scrolls the page between panels on a timeline, "seconds:Panel title"
separated by ';' (the titles are the <h2> text of each panel; 'top' is the
page top). Recording stops `--tail-s` seconds after the data layer reports the
feed ended (DL-23 or DL-19), or at `--max-s`.

The recorder waits for the API before it loads the page. With the run started
under `data_layer.feed.start_paused=true`, `--resume-at S` presses Resume S
seconds into the recording, so the video opens on the dashboard and then the
flight starts from its first frame.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import websockets

REPO = Path(__file__).resolve().parent.parent
TOUR = "0:top;12:Position;75:Fix quality;100:Time per fix, by stage;118:Pi health;130:Position"

SCROLL_JS = """(() => {
  const want = %s;
  if (want === 'top') { window.scrollTo({top: 0, behavior: 'smooth'}); return 'top'; }
  const h = [...document.querySelectorAll('section.panel h2')].find(e => e.textContent.trim() === want);
  if (!h) return 'missing';
  const y = h.closest('section').getBoundingClientRect().top + window.scrollY - 10;
  window.scrollTo({top: y, behavior: 'smooth'});
  return 'ok';
})()"""


def get_json(url: str, timeout: float = 3.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def post_json(url: str, body: dict, timeout: float = 3.0):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


async def record(a) -> list:
    chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    if not chromium:
        sys.exit("chromium not found")
    W, H = (int(v) for v in a.size.split("x"))
    prof = tempfile.mkdtemp(prefix="rec-chromium-")
    port = 9333
    proc = subprocess.Popen(
        [chromium, "--headless", "--no-sandbox", "--disable-gpu", "--no-first-run",
         "--disable-extensions", "--disable-background-networking", "--disable-component-update",
         "--password-store=basic", "--use-mock-keychain", f"--user-data-dir={prof}",
         f"--remote-debugging-port={port}", f"--window-size={W},{H}", "--hide-scrollbars",
         "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ws_url = None
    for _ in range(100):
        try:
            pages = [t for t in get_json(f"http://127.0.0.1:{port}/json/list") if t["type"] == "page"]
            if pages:
                ws_url = pages[0]["webSocketDebuggerUrl"]
                break
        except Exception:
            pass
        await asyncio.sleep(0.2)
    if not ws_url:
        proc.kill()
        sys.exit("chromium did not open a debugging port")

    for _ in range(300):                 # the API serves the page: wait for it
        try:
            if len(get_json(a.api + "/api/state")["layers"]) >= 3:
                break
        except Exception:
            pass
        await asyncio.sleep(1.0)
    frames, ids = [], iter(range(1, 10 ** 9))
    out_dir = Path(a.frames_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    async with websockets.connect(ws_url, max_size=64 * 2 ** 20) as ws:
        async def send(method, **params):
            await ws.send(json.dumps({"id": next(ids), "method": method, "params": params}))

        await send("Emulation.setDeviceMetricsOverride", width=W, height=H,
                   deviceScaleFactor=1, mobile=False)
        await send("Page.enable")
        await send("Page.navigate", url=a.url)
        await asyncio.sleep(2.0)
        await send("Page.startScreencast", format="jpeg", quality=int(a.quality),
                   maxWidth=W, maxHeight=H, everyNthFrame=1)

        t0 = time.monotonic()
        tour = []
        for item in (a.tour or "").split(";"):
            if item.strip():
                s, title = item.split(":", 1)
                tour.append((float(s), title.strip()))
        ended_at, next_poll = None, 0.0
        resume_at = a.resume_at

        while True:
            now = time.monotonic() - t0
            while tour and tour[0][0] <= now:
                _, title = tour.pop(0)
                await send("Runtime.evaluate", expression=SCROLL_JS % json.dumps(title))
            if resume_at is not None and now >= resume_at:
                resume_at = None
                if a.restart_feed:
                    # A camera-like feed (camsim, csi) runs from the moment it
                    # opens, paused or not; reopening it starts the flight over.
                    post_json(a.api + "/api/control", {"layer": "data", "cmd": "reopen_feed"})
                post_json(a.api + "/api/control", {"layer": "data", "cmd": "resume"})
                print(f"  resumed the feed at {now:.1f} s", flush=True)
            if now >= next_poll:
                next_poll = now + 2.0
                try:
                    st = get_json(a.api + "/api/state", timeout=1.5)
                    started = st.get("server_time", 0) - st.get("uptime_s", 0)
                    if ended_at is None and any(
                            l["code"] in ("DL-23", "DL-19") and l["t_unix"] > started + 5
                            and l["t_unix"] > time.time() - now
                            for l in st.get("logs", [])):
                        ended_at = now
                        print(f"  feed ended at {now:.0f} s; recording {a.tail_s:g} s more", flush=True)
                except Exception:
                    pass
            if (ended_at is not None and now - ended_at >= a.tail_s) or now >= a.max_s:
                break
            try:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=0.2))
            except asyncio.TimeoutError:
                continue
            if msg.get("method") == "Page.screencastFrame":
                p = msg["params"]
                f = out_dir / f"{len(frames):06d}.jpg"
                f.write_bytes(base64.b64decode(p["data"]))
                frames.append((time.monotonic() - t0, f))
                await send("Page.screencastFrameAck", sessionId=p["sessionId"])
                if len(frames) % 200 == 0:
                    print(f"  {len(frames)} frames, {now:.0f} s", flush=True)
        await send("Page.stopScreencast")
    proc.terminate()
    shutil.rmtree(prof, ignore_errors=True)
    frames.append((time.monotonic() - t0, None))
    return frames


def assemble(frames: list, out: Path, fps: float) -> None:
    """Hold each captured frame until the next arrived, then resample to a
    constant rate. The concat demuxer takes the holds as durations."""
    listing = out.with_suffix(".frames.txt")
    lines = []
    for (t, f), (t_next, _) in zip(frames[:-1], frames[1:]):
        lines.append(f"file '{f}'\nduration {max(0.001, t_next - t):.4f}")
    lines.append(f"file '{frames[-2][1]}'")         # the concat demuxer needs the last one twice
    listing.write_text("\n".join(lines) + "\n")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
                    "-i", str(listing), "-vf", f"fps={fps:g},format=yuv420p",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "20",
                    "-movflags", "+faststart", str(out)], check=True)
    listing.unlink()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000/")
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--out", default=str(REPO / "demo" / "dashboard.mp4"))
    ap.add_argument("--size", default="1920x1080")
    ap.add_argument("--fps", type=float, default=15.0)
    ap.add_argument("--quality", type=int, default=82)
    ap.add_argument("--tour", default=TOUR)
    ap.add_argument("--tail-s", type=float, default=8.0)
    ap.add_argument("--max-s", type=float, default=300.0)
    ap.add_argument("--frames-dir", default=None)
    ap.add_argument("--restart-feed", action="store_true",
                    help="with --resume-at: reopen the feed first, so a camera-like feed starts at frame 0")
    ap.add_argument("--resume-at", type=float, default=None,
                    help="seconds in: send the data layer 'resume' (run started paused)")
    a = ap.parse_args()
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    if a.frames_dir is None:
        tmp = tempfile.mkdtemp(prefix="rec-frames-")
        a.frames_dir = tmp
    frames = asyncio.run(record(a))
    if len(frames) < 3:
        print("no frames captured")
        return 2
    assemble(frames, out, a.fps)
    dur = frames[-1][0] - frames[0][0]
    print(f"{out}: {dur:.0f} s, {len(frames) - 1} captured frames "
          f"({(len(frames) - 1) / max(dur, 1e-6):.1f} per second), resampled to {a.fps:g} fps")
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
