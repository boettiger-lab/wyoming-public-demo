#!/usr/bin/env python3
"""Render a storyboard of the migration and fire animation to video, one frame at a time.

Adapted from boettiger-lab/wyoming-public-demo animation/render/record.py. Shots
here can also set and fade the page's film state (window.anim.setState): the
projection, the H3 grid levels, the habitat map, the 30x30 overlay and the
statistics panel. In a shot, "set" fixes values from its first frame and "fade"
moves a numeric value from a to b, either over the whole shot ([a, b]) or
between two times in seconds within it ([a, b, t0, t1]). Values carry over from
one shot to the next.

The page (../index.html?capture=1) exposes window.anim. For every frame we set
the seasonal clock, the camera and the caption, wait until all tiles are loaded
and the frame is drawn, and save a screenshot. Frames depend only on their own
time and camera, so workers take short runs of frames from a shared queue.
Software WebGL (SwiftShader) is slow, but it changes only how long the render
takes, not what it looks like.

Usage:
    python3 render/record.py storyboards/wyoming-season.json OUT_DIR [--workers 2] [--preview]

Each worker is one headless Chromium of about 3 GB. In a shared JupyterHub pod
keep to the default of 2 workers; the script refuses to start workers that
would take more than half the container's free memory.

OUT_DIR gets frames/NNNNN.jpg and film.mp4. Keep it outside the repo. --preview
renders at half resolution (same framing) and 15 fps to check a storyboard quickly. Serve the
animation folder first, for example:
    python3 -m http.server 8767 -d animation
"""
import argparse
import asyncio
import hashlib
import json
import math
import os
import shutil
import subprocess
import time
from pathlib import Path

CHROME_ARGS = ["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
               "--ignore-gpu-blocklist"]
# A GPU node passes its own flags and browser channel, as found by
# render/cirrus/gpu_probe.py, for example
# RECORD_CHROME='{"channel": "chromium", "args": ["--use-angle=vulkan", ...]}'.
CHROME = json.loads(os.environ.get("RECORD_CHROME") or "{}")
CAPTION_FADE = 0.7  # seconds
# Measured peak RSS of one headless Chromium with this page at a 1920x1080 viewport.
BROWSER_MB = int(os.environ.get("RECORD_BROWSER_MB", 3000))


def available_mb():
    """Free memory under this container's cgroup limit, or None if unknown."""
    try:
        cg = Path("/sys/fs/cgroup")
        limit = (cg / "memory.max").read_text().strip()
        if limit == "max":
            return None
        used = int((cg / "memory.current").read_text())
        # Page cache from files the job has written can be reclaimed, so it is not counted as used.
        stat = dict(l.split() for l in (cg / "memory.stat").read_text().splitlines())
        used -= int(stat.get("inactive_file", 0))
        return (int(limit) - used) / 2**20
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


def camera_on_clock(cams, t):
    """Camera keyed to the clock: each keyframe has a clock day "t", and the
    camera follows a Catmull-Rom curve through them, so it keeps pace with
    animals whose position on each day is known."""
    ts = [c["t"] for c in cams]
    if t <= ts[0]:
        return {k: v for k, v in cams[0].items() if k != "t"}
    if t >= ts[-1]:
        return {k: v for k, v in cams[-1].items() if k != "t"}
    i = max(j for j in range(len(ts) - 1) if ts[j] <= t)
    w = (t - ts[i]) / (ts[i + 1] - ts[i])
    p = [cams[max(i - 1, 0)], cams[i], cams[i + 1], cams[min(i + 2, len(cams) - 1)]]

    def cr(v0, v1, v2, v3):
        return 0.5 * (2 * v1 + (v2 - v0) * w + (2 * v0 - 5 * v1 + 4 * v2 - v3) * w * w
                      + (3 * v1 - v0 - 3 * v2 + v3) * w ** 3)

    xy = [mercator(*c["center"]) for c in p]
    return {
        "center": list(unmercator(cr(*[q[0] for q in xy]), cr(*[q[1] for q in xy]))),
        **{k: cr(*[c.get(k, 0) for c in p]) for k in ("zoom", "pitch", "bearing")},
    }


def fade_at(f, secs, length):
    # A list of [a, b, t0, t1] segments plays them in turn.
    if isinstance(f[0], list):
        f = [g for g in f if g[2] <= secs][-1:] or f[:1]
        f = f[0]
    a, b = f[0], f[1]
    t0, t1 = (f[2], f[3]) if len(f) == 4 else (0, length)
    return round(lerp(a, b, ease((secs - t0) / max(t1 - t0, 1e-6))), 4)


def plan_frames(board, fps):
    """One dict per frame: clock day, camera, caption and its opacity, filter, film state."""
    frames = []
    state = dict(board.get("state", {}))
    for shot in board["shots"]:
        state.update(shot.get("set", {}))
        fades = shot.get("fade", {})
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
                "cam": (camera_on_clock(shot["camera"], lerp(c0, c1, u)) if "t" in shot["camera"][0]
                        else camera_at(shot["camera"], u)),
                "caption": cap or "",
                "op": round(op, 3),
                "filter": shot.get("filter"),
                "pinch": bool(shot.get("pinch")),
                "trail": shot.get("trail", board.get("trail", 7)),
                "wolfTrail": shot.get("wolf_trail", board.get("wolf_trail", 10)),
                "state": {**state, **{k: fade_at(f, secs, shot["seconds"]) for k, f in fades.items()}},
            })
        state.update({k: f[1] for k, f in fades.items()})
    return frames


# ── Scene cache ──────────────────────────────────────────────────────────────
# Frames depend only on their planned values, the frame size and the page, so a
# shot whose fingerprint is unchanged need not be rendered again. A shot's
# fingerprint hashes its planned frames (which carry the state inherited from
# earlier shots), the size and scale, and the git blob ids of the page and its
# local data. Map tiles fetched over the network are not part of it.
PAGE_PATHS = ["index.html", "data", "analysis"]


def page_hash(anim_dir, ref=None):
    """Hash of the page and its local data: git blob ids of the files at REF, or
    of the working tree (tracked files, uncommitted changes included) when REF
    is None. The two agree for a clean checkout of REF."""
    git = ["git", "-C", str(anim_dir)]
    run = lambda *a: subprocess.run(git + list(a), check=True, capture_output=True, text=True).stdout
    if ref:
        pairs = [(l.split("\t", 1)[1], l.split()[2]) for l in run("ls-tree", "-r", ref, "--", *PAGE_PATHS).splitlines()]
    else:
        files = run("ls-files", "--", *PAGE_PATHS).split()
        pairs = list(zip(files, run("hash-object", "--", *files).split()))
    tree = "".join(f"{h} {f}\n" for f, h in sorted(pairs))
    return hashlib.sha256(tree.encode()).hexdigest()[:16]


def plan_shots(board, frames, fps, size, scale, page):
    # The page's query string changes what is drawn, so it is hashed too.
    """One entry per shot: id, the range of its frames, fingerprint, cache key."""
    shots, a = [], 0
    for k, shot in enumerate(board["shots"]):
        n = round(shot["seconds"] * fps)
        body = json.dumps({"frames": frames[a:a + n], "fps": fps, "size": size, "scale": scale,
                           "page": page, "query": board.get("query")}, sort_keys=True)
        fp = hashlib.sha256(body.encode()).hexdigest()[:12]
        sid = shot.get("id", f"shot{k:02d}")
        shots.append({"id": sid, "start": a, "n": n, "fp": fp, "key": f"{sid}-{fp}",
                      "join": shot.get("join"), "join_seconds": shot.get("join_seconds", 0.5)})
        a += n
    return shots


def plan_shots_at(anim_dir, ref, storyboard, scale=1.0):
    """The full-size shots of STORYBOARD as committed at REF (a path under animation/)."""
    board = json.loads(subprocess.run(["git", "-C", str(anim_dir), "show", f"{ref}:./{storyboard}"],
                                      check=True, capture_output=True, text=True).stdout)
    fps, size = board.get("fps", 30), (board.get("width", 1920), board.get("height", 1080))
    return plan_shots(board, plan_frames(board, fps), fps, size, scale, page_hash(anim_dir, ref))


def restore_shot(shot, cache, frames_dir):
    """Copy a finished shot from the cache into the film's frames, if it is there."""
    d = cache / shot["key"]
    if not (d / "DONE").exists():
        return False
    for j in range(shot["n"]):
        dst = frames_dir / f"{shot['start'] + j:05d}.jpg"
        if not dst.exists():
            shutil.copyfile(d / f"{j:05d}.jpg", dst)
    return True


def store_shot(shot, cache, frames_dir):
    d = cache / shot["key"]
    d.mkdir(parents=True, exist_ok=True)
    for j in range(shot["n"]):
        shutil.copyfile(frames_dir / f"{shot['start'] + j:05d}.jpg", d / f"{j:05d}.jpg")
    (d / "DONE").write_text(json.dumps(shot))
    return d


def join_frames(shots, frames_dir, joined_dir):
    """Frame sequence of the film. A shot with "join": "fade" overlaps the end of
    the shot before it by join_seconds, blending the two, so the film is that
    much shorter. Without fades the frames are used as rendered."""
    if not any(s["join"] == "fade" for s in shots[1:]):
        return frames_dir
    from PIL import Image
    fps_n = lambda s: max(1, round(s["join_seconds"] * shots_fps))
    shutil.rmtree(joined_dir, ignore_errors=True)
    joined_dir.mkdir(parents=True)
    seq = []   # source frame paths, or (a, b, alpha) blends
    for k, s in enumerate(shots):
        own = [frames_dir / f"{s['start'] + j:05d}.jpg" for j in range(s["n"])]
        if k and s["join"] == "fade":
            m = min(fps_n(s), s["n"], len(seq))
            tail = seq[-m:]
            del seq[-m:]
            seq += [(tail[j], own[j], (j + 1) / (m + 1)) for j in range(m)]
            own = own[m:]
        seq += own
    for j, item in enumerate(seq):
        dst = joined_dir / f"{j:05d}.jpg"
        if isinstance(item, tuple):
            a, b, w = item
            a = a[1] if isinstance(a, tuple) else a   # a blend never overlaps a blend
            Image.blend(Image.open(a).convert("RGB"), Image.open(b).convert("RGB"), w).save(dst, quality=93)
        else:
            os.link(item, dst)
    return joined_dir


shots_fps = 30


CHUNK = 10   # frames a worker takes from the queue at a time


MAX_TRIES = 3  # attempts at a run of frames before a worker gives it up


async def open_page(p, wid, url, size, scale):
    kw = {"args": CHROME.get("args", CHROME_ARGS)}
    if CHROME.get("channel"):
        kw["channel"] = CHROME["channel"]
    browser = await p.chromium.launch(**kw)
    # The viewport is always the film's size, so the camera frames the same
    # area; a preview renders fewer pixels through the device scale factor.
    page = await browser.new_page(viewport={"width": size[0], "height": size[1]},
                                  device_scale_factor=scale)
    page.on("pageerror", lambda e: print(f"[w{wid}] pageerror: {e}"))
    # Software WebGL takes well over Playwright's 30 s default on steep terrain shots.
    # The globe frames near zoom 5 take about 140 s on a whole core and over
    # 10 minutes when 64 workers share 96 cores, so the limit is 30 minutes.
    page.set_default_timeout(1_800_000)
    await page.goto(url, wait_until="load")
    await page.evaluate("window.anim.ready")
    if wid == 0:
        renderer = await page.evaluate("""() => { const g = window.anim.map.painter.context.gl;
            const e = g.getExtension('WEBGL_debug_renderer_info');
            return e ? g.getParameter(e.UNMASKED_RENDERER_WEBGL) : g.getParameter(g.RENDERER); }""")
        print(f"WebGL renderer: {renderer}", flush=True)
    return browser, page


async def worker(wid, url, frames, queue, progress, out, size, scale, on_frame=None):
    """Render runs of frames from the queue. A run that fails (a timed-out
    screenshot, a crashed browser) goes back on the queue, up to MAX_TRIES
    times, and the worker starts a fresh browser."""
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        browser = page = None
        while not queue.empty():
            run, tries = queue.get_nowait()
            try:
                if page is None:
                    browser, page = await open_page(p, wid, url, size, scale)
                    current_filter = "unset"
                for i in run:
                    f = frames[i]
                    path = out / f"{i:05d}.jpg"
                    if path.exists():
                        continue
                    if json.dumps(f["filter"]) != current_filter:
                        await page.evaluate("f => window.anim.setFilter(f || {species: ['E','M','P'], herds: null})", f["filter"])
                        current_filter = json.dumps(f["filter"])
                    await page.evaluate(
                        """f => { window.anim.setState(f.state); window.anim.setTrail(f.trail); window.anim.setWolfTrail(f.wolfTrail);
                                  window.anim.setPinch(f.pinch); window.anim.jumpTo(f.cam); window.anim.setTime(f.t); window.anim.setCaption(f.caption, f.op); }""", f)
                    await page.evaluate("window.anim.frameReady()")
                    await page.screenshot(path=str(path), type="jpeg", quality=93)
                    progress["done"] += 1
                    if on_frame:
                        on_frame(i)
                    if progress["done"] % 50 == 0:
                        d, el = progress["done"], time.time() - progress["t0"]
                        print(f"{d}/{progress['n']} frames, {el / d:.1f} s per frame overall, "
                              f"about {(progress['n'] - d) * el / d / 60:.0f} min left", flush=True)
            except Exception as e:
                msg = str(e).splitlines()[0] if str(e) else type(e).__name__
                print(f"[w{wid}] frames {run[0]}-{run[-1]}, try {tries + 1}: {msg}", flush=True)
                if tries + 1 < MAX_TRIES:
                    queue.put_nowait((run, tries + 1))
                try:
                    await browser.close()
                except Exception:
                    pass
                browser = page = None
        if browser:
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
    ap.add_argument("--base", default="http://localhost:8767/")
    ap.add_argument("--preview", action="store_true")
    ap.add_argument("--frames", help="render only these frame numbers, e.g. 135,400; no video")
    ap.add_argument("--resume", action="store_true", help="skip frames already in OUT_DIR/frames")
    ap.add_argument("--cache", help="scene cache directory: reuse finished shots, store new ones")
    ap.add_argument("--on-shot", help="shell command run when a shot is stored; {} is its cache directory")
    ap.add_argument("--plan-shots", action="store_true", help="print the shots and their cache keys as JSON, then exit")
    ap.add_argument("--dedicated", action="store_true",
                    help="the container runs only this render, so workers may use all its free memory")
    args = ap.parse_args()

    board = json.loads(Path(args.storyboard).read_text())
    fps = board.get("fps", 30)
    size = (board.get("width", 1920), board.get("height", 1080))
    scale = 1.0
    if args.preview:
        fps, scale = 15, 0.5
    frames = plan_frames(board, fps)
    global shots_fps
    shots_fps = fps
    shots = plan_shots(board, frames, fps, size, scale, page_hash(Path(__file__).resolve().parent.parent))
    if args.plan_shots:
        print(json.dumps(shots, indent=1))
        return
    out = Path(args.out)
    (out / "frames").mkdir(parents=True, exist_ok=True)
    (out / "plan.json").write_text(json.dumps({"fps": fps, "size": size, "scale": scale,
                                               "frames": len(frames)}))
    url = args.base + board.get("query", "?capture=1")

    todo = [int(x) for x in args.frames.split(",")] if args.frames else list(range(len(frames)))
    cache = Path(args.cache) if args.cache else None
    hooks = []
    on_frame = None
    if cache:
        left = {}
        shot_of = {}
        for s in shots:
            if restore_shot(s, cache, out / "frames"):
                print(f"shot {s['key']}: from the cache")
                continue
            for i in range(s["start"], s["start"] + s["n"]):
                shot_of[i] = s
            left[s["key"]] = sum(not (out / "frames" / f"{i:05d}.jpg").exists()
                                 for i in range(s["start"], s["start"] + s["n"]))

        def finish(s):
            d = store_shot(s, cache, out / "frames")
            print(f"shot {s['key']}: stored", flush=True)
            if args.on_shot:
                hooks.append(asyncio.ensure_future(asyncio.create_subprocess_shell(
                    args.on_shot.replace("{}", str(d)))))

        def on_frame(i):
            s = shot_of.get(i)
            if s:
                left[s["key"]] -= 1
                if left[s["key"]] == 0:
                    finish(s)
        for s in shots:   # shots already complete on disk, e.g. after --resume
            if left.get(s["key"]) == 0:
                finish(s)
    if args.resume or cache:
        todo = [i for i in todo if not (out / "frames" / f"{i:05d}.jpg").exists()]
    n = len(todo)
    w = max(1, min(args.workers, n))
    share = 1 if args.dedicated else 2
    # The pod's memory is shared with other sessions, and an out-of-memory kill
    # takes all of them down. Use at most half of what is free.
    free = available_mb()
    if n and free is not None and w * BROWSER_MB > free / share:
        raise SystemExit(f"{w} workers need about {w * BROWSER_MB} MB; only {free:.0f} MB is free "
                         f"in this container. Use --workers {max(1, int(free / share // BROWSER_MB))} "
                         "or render on a cluster.")
    # Workers take short runs of consecutive frames from one queue, so a worker
    # on slow frames does not hold up the end while the others sit idle.
    queue = asyncio.Queue()
    for k in range(0, n, CHUNK):
        queue.put_nowait((todo[k:k + CHUNK], 0))
    progress = {"done": 0, "n": n, "t0": time.time()}
    print(f"{n} of {len(frames)} frames at {fps} fps, {round(size[0] * scale)}x{round(size[1] * scale)}, {w} workers")
    t0 = time.time()
    if n:
        await asyncio.gather(*[worker(i, url, frames, queue, progress, out / "frames", size, scale, on_frame)
                               for i in range(w)])
    print(f"rendered in {time.time() - t0:.0f} s")
    missing = [i for i in todo if not (out / "frames" / f"{i:05d}.jpg").exists()]
    if missing:
        raise SystemExit(f"{len(missing)} frames failed {MAX_TRIES} times, first {missing[:10]}")
    for h in hooks:
        proc = await h
        await proc.wait()
    if args.frames:
        return
    encode(join_frames(shots, out / "frames", out / "joined"), fps, out / "film.mp4")
    print(f"wrote {out / 'film.mp4'}")


if __name__ == "__main__":
    asyncio.run(main())
