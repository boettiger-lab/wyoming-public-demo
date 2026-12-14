#!/usr/bin/env python3
"""Write the Armada job file for a full-size film render on cirrus.

    python3 animation/render/cirrus/job.py REF [--storyboard storyboards/wyoming-season.json]
    armadactl -c cirrus submit animation/render/cirrus/<jobset>.yaml

REF is the wyoming-public-demo commit to render. The job runs render-job.sh from that
commit in the Playwright image. Its film and log go to the bucket glen-videos
on the cirrus RustFS under films/<storyboard name>/<REF>/.

Finished shots are kept in the same bucket as the scene cache,
films/<storyboard name>/shots/<id>-<fingerprint>.tar (record.py, Scene cache).
This script plans the shots of the storyboard at REF and checks the bucket: the
job downloads the shots already there and renders only the rest, uploading each
as soon as it is done, so an evicted job loses at most the shots in progress.

The job holds no key. This script signs one URL per object with the rclone
remote `mirror` (~/.config/rclone/rclone.conf), valid for --hours. The URLs sit
in the job file, which is not committed.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

ANIM = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ANIM / "render"))
import record  # noqa: E402

IMAGE = "mcr.microsoft.com/playwright/python:v1.66.0-noble"
ENDPOINT = "https://s3.carlboettiger.info"   # the cirrus RustFS
BUCKET = "glen-videos"
REMOTE = "mirror"
# SwiftShader uses about two cores per worker. The first cirrus run held 16
# workers in about 12 Gi, but the 4 Gi shared-memory volume counts against the limit too;
# four workers OOMed in 8 Gi on 14 December 2026, so a worker is budgeted 3 Gi.

ap = argparse.ArgumentParser()
ap.add_argument("ref")
ap.add_argument("--storyboard", default="storyboards/wyoming-season.json")
ap.add_argument("--hours", type=int, default=24, help="how long the upload URLs stay valid")
ap.add_argument("--workers", type=int, default=16)
ap.add_argument("--node", help="kubernetes.io/hostname to pin the job to")
ap.add_argument("--cpu", type=int, help="CPU request; default 2 per worker")
ap.add_argument("--gpu", metavar="PRODUCT", nargs="?", const="Quadro-RTX-8000-SHARED",
                help="draw on one GPU slice (default an RTX 8000) instead of SwiftShader")
ap.add_argument("--frames", help="test: render only these frames, e.g. 150-209,2460-2489, and upload them")
a = ap.parse_args()
WORKERS, CPU, MEM = a.workers, a.cpu or (a.workers if a.gpu else 2 * a.workers), f"{max(12, 3 * a.workers)}Gi"
name = Path(a.storyboard).stem
GPU_TAG = ("-gb10" if "GB10" in a.gpu else "-rtx8000" if "RTX-8000" in a.gpu else "-gpu") if a.gpu else ""
jobset = f"film-{name}-{a.ref[:7]}-w{a.workers}{GPU_TAG}" + ("-test" if a.frames else "")
prefix = f"films/{name}/{a.ref[:7]}{GPU_TAG}" + ("-test" if a.frames else "")
boot = (f"apt-get update -qq && apt-get install -y -qq curl > /dev/null && "
        f"curl -fsSL https://raw.githubusercontent.com/boettiger-lab/wyoming-public-demo/{a.ref}/animation/render/cirrus/render-job.sh"
        f" -o /work/render-job.sh && exec bash /work/render-job.sh")


def signer():
    """An S3 client with the credentials of the rclone remote, read in place."""
    import configparser
    import boto3
    from botocore.client import Config
    c = configparser.ConfigParser()
    c.read(Path.home() / ".config/rclone/rclone.conf")
    r = c[REMOTE]
    return boto3.client("s3", endpoint_url=ENDPOINT, region_name=r.get("region", "us-east-1"),
                        aws_access_key_id=r["access_key_id"], aws_secret_access_key=r["secret_access_key"],
                        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}))


s3 = signer()
put = lambda key: s3.generate_presigned_url("put_object", Params={"Bucket": BUCKET, "Key": f"{prefix}/{key}"},
                                            ExpiresIn=a.hours * 3600)
get = lambda key: s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": key},
                                            ExpiresIn=a.hours * 3600)


def exists(key):
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
        return True
    except s3.exceptions.ClientError:
        return False


# The shots of the storyboard as committed at REF, at full size.
shots = [] if a.frames else record.plan_shots_at(ANIM, a.ref, a.storyboard)
plan = []
for s in shots:
    key = f"films/{name}/shots/{s['key']}.tar"
    if exists(key):
        plan.append({"key": s["key"], "get": get(key)})
    else:
        plan.append({"key": s["key"], "put": s3.generate_presigned_url(
            "put_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=a.hours * 3600)})
todo = [p["key"] for p in plan if "put" in p]
if shots:
    print(f"{len(shots) - len(todo)} shots cached, {len(todo)} to render: {', '.join(todo) or 'none'}")

env = {"REF": a.ref, "STORYBOARD": a.storyboard, "WORKERS": WORKERS, "RECORD_BROWSER_MB": 1200,
       "LOG_URL": put("render.log")}
if a.frames:
    env.update(FRAMES=a.frames, FRAMES_URL=put("frames.tar"))
else:
    env.update(FILM_URL=put("film.mp4"), SHOTS=json.dumps(plan))
if a.gpu:
    env.update(GPU=1, NVIDIA_DRIVER_CAPABILITIES="all")
lines = [f'            - {{name: {k}, value: {json.dumps(str(v))}}}' for k, v in env.items()]
lines.append("            - name: NODE_NAME\n              valueFrom: {fieldRef: {fieldPath: spec.nodeName}}")
node = ", ".join(x for x in (f"kubernetes.io/hostname: {a.node}" if a.node else "",
                             f"nvidia.com/gpu.product: {a.gpu}" if a.gpu else "") if x)
gpu = ', nvidia.com/gpu: "1"' if a.gpu else ""
runtime = "      runtimeClassName: nvidia\n" if a.gpu else ""
spec = f"""queue: cboettig
jobSetId: {jobset}
jobs:
  - namespace: armada-jobs
    priority: 1
    labels: {{app: wyoming-film}}
    podSpec:
      restartPolicy: Never
      priorityClassName: armada-default
{runtime}      nodeSelector: {{{node}}}
      containers:
        - name: render
          image: {IMAGE}
          command: ["bash", "-c", {boot!r}]
          env:
{chr(10).join(lines)}
          resources:
            requests: {{cpu: "{CPU}", memory: "{MEM}", ephemeral-storage: 24Gi{gpu}}}
            limits:   {{cpu: "{CPU}", memory: "{MEM}", ephemeral-storage: 24Gi{gpu}}}
          volumeMounts:
            - {{name: work, mountPath: /work}}
            - {{name: shm, mountPath: /dev/shm}}
      volumes:
        - {{name: work, emptyDir: {{sizeLimit: 22Gi}}}}
        - {{name: shm, emptyDir: {{medium: Memory, sizeLimit: 4Gi}}}}
"""
out = Path(__file__).parent / f"{jobset}.yaml"
out.write_text(spec)
print(f"{out}\nresults: {REMOTE}:{BUCKET}/{prefix}/")
