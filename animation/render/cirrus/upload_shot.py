#!/usr/bin/env python3
"""Upload one finished shot from the scene cache with its signed URL in SHOTS.

    python3 upload_shot.py /work/cache/<id>-<fingerprint>
"""
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

d = Path(sys.argv[1])
url = next((s["put"] for s in json.loads(os.environ["SHOTS"]) if s["key"] == d.name and "put" in s), None)
if url is None:
    sys.exit(f"shot {d.name}: no upload URL; job.py planned different shots than this checkout")
tar = Path("/work") / f"{d.name}.tar"
with tarfile.open(tar, "w") as t:
    t.add(d, arcname=d.name)
for attempt in range(3):
    if subprocess.run(["curl", "-fsS", "-T", str(tar), url]).returncode == 0:
        print(f"shot {d.name}: uploaded", flush=True)
        break
else:
    print(f"shot {d.name}: upload failed", flush=True)
tar.unlink()
