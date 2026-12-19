#!/usr/bin/env python3
"""Write the Armada job file that records the GLEN tutorial for the Wyoming app on cirrus.

    python3 animation/tutorial/cirrus/job.py REF [--gpu PRODUCT]
    armadactl -c cirrus submit animation/tutorial/cirrus/<jobset>.yaml

The job records the session in tutorial.json (or --script) at commit REF on one GPU slice,
then uploads a first cut of the film, a clean cut without captions with its
timeline (clean.mp4, clean.json), the session's events and the log to
the bucket glen-videos on the cirrus RustFS, under tutorials/wyoming/<REF>/ (<REF>-<name> with --name),
which anyone can read at https://s3.carlboettiger.info/glen-videos/tutorials/wyoming/<REF>/. Recaption
locally with compose.py clean.json captions.json film.mp4.

The job holds no key: this script signs one upload URL per object with the
rclone remote `mirror`, as render/cirrus/job.py does. The job file is not committed.
"""
import argparse
import configparser
import json
from pathlib import Path

import boto3
from botocore.client import Config

IMAGE = "mcr.microsoft.com/playwright/python:v1.66.0-noble"
ENDPOINT, BUCKET, REMOTE = "https://s3.carlboettiger.info", "glen-videos", "mirror"

ap = argparse.ArgumentParser()
ap.add_argument("ref")
ap.add_argument("--gpu", default="Quadro-RTX-8000-SHARED")
ap.add_argument("--hours", type=int, default=24)
ap.add_argument("--script", default="tutorial.json", help="the session script in animation/tutorial")
ap.add_argument("--name", help="a suffix for the job set and folder, for a take of another script")
a = ap.parse_args()

c = configparser.ConfigParser()
c.read(Path.home() / ".config/rclone/rclone.conf")
r = c[REMOTE]
s3 = boto3.client("s3", endpoint_url=ENDPOINT, region_name=r.get("region", "us-east-1"),
                  aws_access_key_id=r["access_key_id"], aws_secret_access_key=r["secret_access_key"],
                  config=Config(signature_version="s3v4", s3={"addressing_style": "path"}))
tag = a.ref[:7] + (f"-{a.name}" if a.name else "")
prefix = f"tutorials/wyoming/{tag}"
put = lambda key: s3.generate_presigned_url("put_object", Params={"Bucket": BUCKET, "Key": f"{prefix}/{key}"},
                                            ExpiresIn=a.hours * 3600)
jobset = f"tutorial-{tag}"
boot = (f"apt-get update -qq && apt-get install -y -qq curl > /dev/null && "
        f"curl -fsSL https://raw.githubusercontent.com/boettiger-lab/wyoming-public-demo/{a.ref}/animation/tutorial/cirrus/tutorial-job.sh"
        f" -o /work/tutorial-job.sh && exec bash /work/tutorial-job.sh")
env = {"REF": a.ref, "SCRIPT": a.script, "LOG_URL": put("record.log"), "FILM_URL": put("film.mp4"), "CLEAN_URL": put("clean.mp4"),
       "TIMELINE_URL": put("clean.json"), "EVENTS_URL": put("events.json"),
       "NVIDIA_DRIVER_CAPABILITIES": "all"}
lines = [f'            - {{name: {k}, value: {json.dumps(str(v))}}}' for k, v in env.items()]
lines.append("            - name: NODE_NAME\n              valueFrom: {fieldRef: {fieldPath: spec.nodeName}}")
spec = f"""queue: cboettig
jobSetId: {jobset}
jobs:
  - namespace: armada-jobs
    priority: 1
    labels: {{app: glen-videos}}
    podSpec:
      restartPolicy: Never
      priorityClassName: armada-default
      runtimeClassName: nvidia
      nodeSelector: {{nvidia.com/gpu.product: {a.gpu}}}
      containers:
        - name: record
          image: {IMAGE}
          command: ["bash", "-c", {boot!r}]
          env:
{chr(10).join(lines)}
          resources:
            # About 15,000 frames and their tar: well over the namespace's 8Gi default.
            requests: {{cpu: "4", memory: "8Gi", ephemeral-storage: "40Gi", nvidia.com/gpu: "1"}}
            limits:   {{cpu: "4", memory: "8Gi", ephemeral-storage: "40Gi", nvidia.com/gpu: "1"}}
          volumeMounts:
            - {{name: work, mountPath: /work}}
            - {{name: shm, mountPath: /dev/shm}}
      volumes:
        - {{name: work, emptyDir: {{sizeLimit: 36Gi}}}}
        - {{name: shm, emptyDir: {{medium: Memory, sizeLimit: 2Gi}}}}
"""
out = Path(__file__).parent / f"{jobset}.yaml"
out.write_text(spec)
print(f"{out}\nresults: {REMOTE}:{BUCKET}/{prefix}/")
