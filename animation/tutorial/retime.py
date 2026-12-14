"""Retime a clean cut so each stretch between two marks plays in a set time.

    python3 retime.py CLEAN.json PACE.json OUT.mp4 [--ffmpeg PATH]

CLEAN.json is the timeline compose.py writes beside a clean cut (--clean), with
the cut itself beside it as CLEAN.mp4. PACE.json maps a mark to the seconds the
stretch from that mark to the next one should take; a stretch is only ever sped
up, never slowed, and marks not listed keep their speed. OUT.json, written beside
OUT.mp4, is the new timeline: pass it to compose.py in place of a session to burn
the captions. The speed shown on each agent badge is multiplied by the speed of
its stretch.
"""
import argparse
import json
import subprocess
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("clean")
ap.add_argument("pace")
ap.add_argument("out")
ap.add_argument("--ffmpeg", default="ffmpeg")
a = ap.parse_args()

tl = json.loads(Path(a.clean).read_text())
pace = json.loads(Path(a.pace).read_text())
marks = sorted(tl["marks"].items(), key=lambda m: m[1])
edges = [0.0] + [t for _, t in marks if 0 < t < tl["duration"]] + [tl["duration"]]
names = ["start"] + [n for n, t in marks if 0 < t < tl["duration"]]
edges = sorted(set(edges))
names = names[:len(edges) - 1]

segs = []   # (src0, src1, speed)
for name, s0, s1 in zip(names, edges, edges[1:]):
    want = pace.get(name)
    sp = max(1.0, (s1 - s0) / want) if want else 1.0
    segs.append((s0, s1, sp))

out_at, acc = [], 0.0
for s0, s1, sp in segs:
    out_at.append(acc)
    acc += (s1 - s0) / sp


def to_out(t):
    for (s0, s1, sp), o in zip(segs, out_at):
        if t <= s1 + 1e-6:
            return o + max(0.0, t - s0) / sp
    return acc


def speed_at(t):
    for s0, s1, sp in segs:
        if s0 <= t <= s1:
            return sp
    return 1.0


chains = [f"[0:v]trim={s0:.4f}:{s1:.4f},setpts=(PTS-STARTPTS)/{sp:.5f}[v{i}]"
          for i, (s0, s1, sp) in enumerate(segs)]
graph = ";".join(chains) + ";" + "".join(f"[v{i}]" for i in range(len(segs))) + \
    f"concat=n={len(segs)}:v=1:a=0,fps=30[out]"
src = str(Path(a.clean).with_suffix(".mp4"))
subprocess.run([a.ffmpeg, "-v", "error", "-y", "-i", src, "-filter_complex", graph, "-map", "[out]",
                "-c:v", "libx264", "-preset", "slow", "-crf", "14", "-pix_fmt", "yuv420p", a.out], check=True)

fast = [{**f, "from": to_out(f["from"]), "to": to_out(f["to"]),
         "speed": f["speed"] * speed_at((f["from"] + f["to"]) / 2)} for f in tl["fast"]]
Path(a.out).with_suffix(".json").write_text(json.dumps(
    {"duration": acc, "marks": {n: to_out(t) for n, t in tl["marks"].items()}, "fast": fast}, indent=1))
print(f"{a.out}: {acc:.1f} s from {tl['duration']:.1f} s")
