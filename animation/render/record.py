#!/usr/bin/env python3
"""Render a storyboard of the migration animation to video, one frame at a time.

The page (../index.html?capture=1) exposes window.anim. For every frame we set
the seasonal clock, the camera and the caption, wait until all tiles are loaded
and the frame is drawn, and save a screenshot. Frames depend only on their own
time and camera, so workers render contiguous ranges of frames in parallel.
Software WebGL (SwiftShader) is slow, but it changes only how long the render
takes, not what it looks like.

Usage:
    python3 render/record.py storyboards/first-cut.json OUT_DIR [--workers 8] [--preview]

Each worker is one headless Chromium of about 3 GB. In a shared JupyterHub pod
keep to the default of 2 workers; the script refuses to start workers that
would take more than half the container's free memory.

OUT_DIR gets frames/NNNNN.jpg and film.mp4. Keep it outside the repo. --preview
renders at half resolution (same framing) and 15 fps to check a storyboard quickly. Serve the
animation folder first, for example:
    python3 -m http.server 8765 -d animation
"""
import argparse
import asyncio
import json
import math
import os
import subprocess
import time
from pathlib import Path

from playwright.async_api import async_playwright

CHROME_ARGS = ["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
               "--ignore-gpu-blocklist"]
CAPTION_FADE = 0.7  # seconds
# Measured peak RSS of one headless Chromium with this page at a 1920x1080 viewport.
BROWSER_MB = 3000


def available_mb():
    """Free memory under this container's cgroup limit, or None if unknown."""
    try:
        cg = Path("/sys/fs/cgroup")
        limit = (cg / "memory.max").read_text().strip()
        if limit == "max":
            return None
        return (int(limit) - int((cg / "memory.current").read_text())) / 2**20
    except OSError:
        return None


def ease(u):
    """Smootherstep: zero velocity and acceleration at both ends."""
    u = min(max(u, 0.0), 1.0)
    return u * u * u * (u * (u * 6 - 15) + 10)


def lerp(a, b, u):
    return a + (b - a) * u


def mercator(lon, lat):
    return lon / 360 + 0.5, 0.5 - math.log(math.tan(math.pi / 4 + math.radians(lat) / 2)) / (2 * math.pi)


def unmercator(x, y):
    return (x - 0.5) * 360, math.degrees(2 * math.atan(math.exp((0.5 - y) * 2 * math.pi)) - math.pi / 2)


def camera_at(cams, u):
    """Camera along a list of keyframes, eased over the whole shot."""
    if len(cams) == 1:
        return cams[0]
    u = ease(u) * (len(cams) - 1)
    i = min(int(u), len(cams) - 2)
    a, b, w = cams[i], cams[i + 1], u - i
    ax, ay = mercator(*a["center"])
    bx, by = mercator(*b["center"])
    return {
        "center": list(unmercator(lerp(ax, bx, w), lerp(ay, by, w))),
        "zoom": lerp(a["zoom"], b["zoom"], w),
        "pitch": lerp(a.get("pitch", 0), b.get("pitch", 0), w),
        "bearing": lerp(a.get("bearing", 0), b.get("bearing", 0), w),
    }


def plan_frames(board, fps):
    """One dict per frame: clock day, camera, caption and its opacity, filter."""
    frames = []
    for shot in board["shots"]:
        n = round(shot["seconds"] * fps)
        c0, c1 = shot["clock"]
        cap = shot.get("caption")
        for k in range(n):
            u = k / max(n - 1, 1)
            secs = k / fps
            op = 0.0
            if cap:
                c_in, c_out = shot.get("caption_in", 0.5), shot.get("caption_out", shot["seconds"] - 0.5)
                op = min(1.0, max(0.0, (secs - c_in) / CAPTION_FADE), max(0.0, (c_out - secs) / CAPTION_FADE))
            frames.append({
                "t": lerp(c0, c1, u),
                "cam": camera_at(shot["camera"], u),
                "caption": cap or "",
                "op": round(op, 3),
                "filter": shot.get("filter"),
                "pinch": bool(shot.get("pinch")),
                "trail": shot.get("trail", board.get("trail", 7)),
            })
    return frames


async def worker(wid, url, frames, indices, out, size, scale):
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=CHROME_ARGS)
        # The viewport is always the film's size, so the camera frames the same
        # area; a preview renders fewer pixels through the device scale factor.
        page = await browser.new_page(viewport={"width": size[0], "height": size[1]},
                                      device_scale_factor=scale)
        page.on("pageerror", lambda e: print(f"[w{wid}] pageerror: {e}"))
        await page.goto(url, wait_until="load")
        await page.evaluate("window.anim.ready")
        current_filter = "unset"
        t0 = time.time()
        for done, i in enumerate(indices, 1):
            f = frames[i]
            path = out / f"{i:05d}.jpg"
            if path.exists():
                continue
            if json.dumps(f["filter"]) != current_filter:
                await page.evaluate("f => window.anim.setFilter(f || {species: ['E','M','P'], herds: null})", f["filter"])
                current_filter = json.dumps(f["filter"])
            await page.evaluate(
                """f => { window.anim.setPinch(f.pinch); window.anim.setTrail(f.trail); window.anim.jumpTo(f.cam); window.anim.setTime(f.t);
                          window.anim.setCaption(f.caption, f.op); }""", f)
            await page.evaluate("window.anim.frameReady()")
            await page.screenshot(path=str(path), type="jpeg", quality=93)
            if done % 25 == 0:
                rate = (time.time() - t0) / done
                print(f"[w{wid}] {done}/{len(indices)} frames, {rate:.1f} s each", flush=True)
        await browser.close()


def encode(frames_dir, fps, out_mp4):
    ffmpeg = os.environ.get("FFMPEG")
    if not ffmpeg:
        import imageio_ffmpeg   # bundles an ffmpeg with libx264
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-framerate", str(fps),
                    "-i", str(frames_dir / "%05d.jpg"), "-c:v", "libx264", "-preset", "slow",
                    "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out_mp4)],
                   check=True)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("storyboard")
    ap.add_argument("out")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--base", default="http://localhost:8765/")
    ap.add_argument("--preview", action="store_true")
    ap.add_argument("--frames", help="render only these frame numbers, e.g. 135,400; no video")
    args = ap.parse_args()

    board = json.loads(Path(args.storyboard).read_text())
    fps = board.get("fps", 30)
    size = (board.get("width", 1920), board.get("height", 1080))
    scale = 1.0
    if args.preview:
        fps, scale = 15, 0.5
    frames = plan_frames(board, fps)
    out = Path(args.out)
    (out / "frames").mkdir(parents=True, exist_ok=True)
    (out / "plan.json").write_text(json.dumps({"fps": fps, "size": size, "scale": scale,
                                               "frames": len(frames)}))
    url = args.base + board.get("query", "?capture=1")

    todo = [int(x) for x in args.frames.split(",")] if args.frames else list(range(len(frames)))
    n = len(todo)
    w = max(1, min(args.workers, n))
    # The pod's memory is shared with other sessions, and an out-of-memory kill
    # takes all of them down. Use at most half of what is free.
    free = available_mb()
    if free is not None and w * BROWSER_MB > free / 2:
        raise SystemExit(f"{w} workers need about {w * BROWSER_MB} MB; only {free:.0f} MB is free "
                         f"in this container. Use --workers {max(1, int(free / 2 // BROWSER_MB))} "
                         "or render on a cluster.")
    bounds = [round(i * n / w) for i in range(w + 1)]
    print(f"{n} of {len(frames)} frames at {fps} fps, {round(size[0] * scale)}x{round(size[1] * scale)}, {w} workers")
    t0 = time.time()
    await asyncio.gather(*[worker(i, url, frames, todo[bounds[i]:bounds[i + 1]], out / "frames", size, scale)
                           for i in range(w)])
    print(f"rendered in {time.time() - t0:.0f} s")
    if args.frames:
        return
    encode(out / "frames", fps, out / "film.mp4")
    print(f"wrote {out / 'film.mp4'}")


if __name__ == "__main__":
    asyncio.run(main())
