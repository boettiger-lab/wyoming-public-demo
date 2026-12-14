#!/usr/bin/env python3
"""Put the frames of a finished render into the scene cache in the bucket.

    python3 animation/render/cirrus/seed_cache.py REF FRAMES_DIR [--storyboard storyboards/wyoming-season.json]

FRAMES_DIR holds NNNNN.jpg for the whole film, rendered at full size from a
commit whose page and storyboard plan the same frames as REF (record.py, Scene
cache). Each shot not yet in the cache is uploaded as
films/<storyboard name>/shots/<id>-<fingerprint>.tar with the rclone remote
`mirror`.
"""
import argparse
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ANIM = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ANIM / "render"))
import record  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("ref")
ap.add_argument("frames")
ap.add_argument("--storyboard", default="storyboards/wyoming-season.json")
a = ap.parse_args()
frames = Path(a.frames)
name = Path(a.storyboard).stem
shots = record.plan_shots_at(ANIM, a.ref, a.storyboard)
total = shots[-1]["start"] + shots[-1]["n"]
have = len(list(frames.glob("*.jpg")))
if have != total:
    sys.exit(f"{frames} has {have} frames; the storyboard at {a.ref} plans {total}")
remote = f"mirror:glen-videos/films/{name}/shots"
cached = set(subprocess.run(["rclone", "lsf", remote], capture_output=True, text=True).stdout.split())
for s in shots:
    if f"{s['key']}.tar" in cached:
        print(f"shot {s['key']}: already cached")
        continue
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        tar = Path(tmp) / f"{s['key']}.tar"
        with tarfile.open(tar, "w") as t:
            for j in range(s["n"]):
                t.add(frames / f"{s['start'] + j:05d}.jpg", arcname=f"{s['key']}/{j:05d}.jpg")
            done = Path(tmp) / "DONE"
            done.write_text(json.dumps(s))
            t.add(done, arcname=f"{s['key']}/DONE")
        subprocess.run(["rclone", "copyto", str(tar), f"{remote}/{s['key']}.tar"], check=True)
    print(f"shot {s['key']}: uploaded")
