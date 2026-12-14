#!/usr/bin/env python3
"""Cut the tutorial film from a recorded session.

    python3 animation/tutorial/compose.py RUN captions.json film.mp4 [--fonts DIR]

RUN is the output folder of record_session.py. The film plays the session in
real time, except while the chat agent works on an answer: there it keeps the
first and last moments and plays the rest faster, so each wait lasts about
WORK_SECONDS, and a label gives the speed and the agent's real time. The
captions in captions.json are timed from the session's marks, so they can be
edited and the film cut again without recording the session again.

Each caption is {"at": MARK, "after": seconds, "for": seconds, "text": ...},
where MARK is a step mark, or ask:NAME or done:NAME for an agent answer.

With --clean CLEAN.mp4 it also writes the cut without captions, at higher
quality, and CLEAN.json with the time of every mark in the cut. RUN may then be
that CLEAN.json in place of a session folder: the captions are burned onto the
clean cut, so they can be changed without the session's frames.
"""
import argparse
import bisect
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

FPS = 30
WORK_SECONDS = 4.0      # length of a sped-up wait in the film
KEEP_BEFORE, KEEP_AFTER = 1.5, 1.0  # real-time seconds kept at each end of a wait
MAP_CENTRE_X = 750      # the map spans x 0 to 1500 beside the 420 px sidebar

ap = argparse.ArgumentParser()
ap.add_argument("run")
ap.add_argument("captions")
ap.add_argument("film")
ap.add_argument("--fonts", help="folder with Inter-Regular.ttf for the captions")
ap.add_argument("--clean", help="also write the cut without captions here, with its timeline beside it")
ap.add_argument("--ffmpeg", default=os.environ.get("FFMPEG") or shutil.which("ffmpeg") or "ffmpeg")
a = ap.parse_args()

tmp = Path(tempfile.mkdtemp())
if a.run.endswith(".json"):
    # A clean cut and its timeline, from an earlier run of this script.
    tl = json.loads(Path(a.run).read_text())
    marks_out, fast_out, duration = tl["marks"], tl["fast"], tl["duration"]
    source = ["-i", str(Path(a.run).with_suffix(".mp4"))]
else:
    run = Path(a.run)
    frames = json.loads((run / "frames.json").read_text())
    events = json.loads((run / "events.json").read_text())
    marks = {e["name"]: e for e in events}
    t_start, t_stop = marks["start"]["t"], marks["stop"]["t"]

    # ---- time map: segments of source time with their speed ----
    # Stretches played faster: the agent's work, labelled with a badge, and
    # flights recorded in slow motion (slow:NAME to slowend:NAME), played at
    # their recorded factor with no badge.
    spans = []
    for e in events:
        if e["name"].startswith("ask:"):
            name = e["name"][4:]
            done = marks.get(f"done:{name}", marks["stop"])
            a0, d0 = e["t"] + KEEP_BEFORE, done["t"] - KEEP_AFTER
            if d0 - a0 > WORK_SECONDS:
                spans.append((a0, d0, (d0 - a0) / WORK_SECONDS, {"name": name, "took": done["t"] - e["t"]}))
        elif e["name"].startswith("slow:") and e.get("factor", 1) > 1:
            end = marks.get(f"slowend:{e['name'][5:]}", marks["stop"])
            spans.append((e["t"], end["t"], e["factor"], None))
    segs, t, fast = [], t_start, []
    for a0, d0, speed, badge in sorted(spans):
        a0 = max(a0, t)
        if d0 <= a0:
            continue
        segs.append((t, a0, 1.0))
        segs.append((a0, d0, speed))
        if badge:
            fast.append({**badge, "src": (a0, d0), "speed": speed})
        t = d0
    segs.append((t, t_stop, 1.0))

    out_starts, acc = [], 0.0
    for s0, s1, sp in segs:
        out_starts.append(acc)
        acc += (s1 - s0) / sp
    duration = acc


    def to_out(ts):
        for (s0, s1, sp), o in zip(segs, out_starts):
            if ts <= s1:
                return o + max(0.0, ts - s0) / sp
        return duration


    def to_src(to):
        i = max(0, bisect.bisect_right(out_starts, to) - 1)
        s0, s1, sp = segs[i]
        return min(s1, s0 + (to - out_starts[i]) * sp)


    # ---- frame list for ffmpeg's concat demuxer ----
    times = [f["t"] for f in frames]
    picks = []
    for k in range(int(duration * FPS)):
        j = max(0, bisect.bisect_right(times, to_src(k / FPS)) - 1)
        if picks and picks[-1][0] == j:
            picks[-1][1] += 1
        else:
            picks.append([j, 1])
    with open(tmp / "frames.txt", "w") as fh:
        for j, n in picks:
            fh.write(f"file '{(run / 'frames' / frames[j]['f']).resolve()}'\nduration {n / FPS:.6f}\n")
        fh.write(f"file '{(run / 'frames' / frames[picks[-1][0]]['f']).resolve()}'\n")


    marks_out = {name: to_out(e["t"]) for name, e in marks.items()}
    fast_out = [{"name": f["name"], "from": to_out(f["src"][0]), "to": to_out(f["src"][1]),
                 "speed": f["speed"], "took": f["took"]} for f in fast]
    source = ["-f", "concat", "-safe", "0", "-i", str(tmp / "frames.txt")]
    if a.clean:
        subprocess.run([a.ffmpeg, "-v", "error", "-y", *source, "-vf", f"fps={FPS}", "-c:v", "libx264",
                        "-preset", "slow", "-crf", "14", "-pix_fmt", "yuv420p", a.clean], check=True)
        Path(a.clean).with_suffix(".json").write_text(json.dumps(
            {"duration": duration, "marks": marks_out, "fast": fast_out}, indent=1))

# ---- captions as ASS subtitles ----
def ts(x):
    x = max(0.0, x)
    return f"{int(x // 3600)}:{int(x // 60 % 60):02d}:{x % 60:05.2f}"


def fmt_took(s):
    m, s = divmod(round(s), 60)
    return f"{m} min {s} s" if m else f"{s} s"


font = "Inter" if a.fonts else "DejaVu Sans"
ass = [
    "[Script Info]", "ScriptType: v4.00+", "PlayResX: 1920", "PlayResY: 1080", "",
    "[V4+ Styles]",
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
    "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
    f"Style: Caption,{font},34,&H00FFFFFF,&H00FFFFFF,&H50141414,&H50141414,0,0,0,0,100,100,0,0,3,14,0,8,60,480,40,1",
    f"Style: Badge,{font},24,&H00FFFFFF,&H00FFFFFF,&H40000000,&H40000000,0,0,0,0,100,100,0,0,3,8,0,9,0,0,0,1",
    "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
]
fade = r"{\fad(400,400)}"
for c in json.loads(Path(a.captions).read_text()):
    if c["at"] not in marks_out:
        print(f"no mark {c['at']}; caption skipped: {c['text'][:40]}")
        continue
    t0 = marks_out[c["at"]] + c.get("after", 0)
    ass.append(f"Dialogue: 0,{ts(t0)},{ts(t0 + c['for'])},Caption,,0,0,0,,"
               f"{{\\pos({c.get('x', MAP_CENTRE_X)},96)}}{fade}{c['text']}")
for f in fast_out:
    t0, t1 = f["from"], f["to"]
    ass.append(f"Dialogue: 1,{ts(t0)},{ts(t1)},Badge,,0,0,0,,{{\\pos(1476,84)}}{{\\fad(200,200)}}"
               f"▶▶ {f['speed']:.0f}× · the agent took {fmt_took(f['took'])}")
(tmp / "captions.ass").write_text("\n".join(ass) + "\n")

vf = f"fps={FPS},ass={tmp / 'captions.ass'}" + (f":fontsdir={a.fonts}" if a.fonts else "")
subprocess.run([a.ffmpeg, "-v", "error", "-y", *source, "-vf", vf, "-c:v", "libx264", "-preset", "slow", "-crf", "23", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart", a.film], check=True)
shutil.rmtree(tmp)
print(f"{a.film}: {duration:.1f} s; " + ", ".join(f"{f['name']} {f['speed']:.0f}x" for f in fast_out))
