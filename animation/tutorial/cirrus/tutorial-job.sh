#!/usr/bin/env bash
# Records the GLEN tutorial session on a GPU slice on cirrus and cuts a first
# film. The job holds no storage key: job.py signs the upload URLs.
# Progress: curl -s https://s3.carlboettiger.info/glen-videos/tutorials/wyoming/<ref>/record.log
set -euo pipefail
: "${REPO:=https://github.com/boettiger-lab/wyoming-public-demo}" "${REF:?}" "${LOG_URL:?}" "${FILM_URL:?}" "${CLEAN_URL:?}" "${TIMELINE_URL:?}" "${EVENTS_URL:?}"
exec > >(tee -a /work/record.log) 2>&1
upload_log() { curl -fsS -T /work/record.log "$LOG_URL" || true; }
trap upload_log EXIT
# Say so in the log when any step fails, so a watcher sees it at once.
trap 'echo "FAILED at line $LINENO: $BASH_COMMAND"' ERR
echo "node $NODE_NAME, $(grep -m1 'model name' /proc/cpuinfo), $(nproc --all) cores"
apt-get update -qq && apt-get install -y -qq ffmpeg git curl libvulkan1 libegl1 libgl1 vulkan-tools > /dev/null
pip install -q --break-system-packages playwright==1.66.0 pillow
git clone -q "$REPO" /work/repo && git -C /work/repo checkout -q "$REF"
echo "repo $REF"
nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv || true
BEST=$(python3 /work/repo/animation/render/cirrus/gpu_probe.py | tee /dev/stderr | sed -n 's/^BEST //p')
if [ -n "$BEST" ]; then export RECORD_CHROME="$BEST"; else echo "no GPU renderer found; using SwiftShader"; fi
( while sleep 120; do upload_log; done ) &

T=/work/repo/animation/tutorial
python3 "$T/record_session.py" "$T/${SCRIPT:-tutorial.json}" /work/run
# The frames are too large for one presigned upload (S3 caps a PUT at 5 GB), so
# the job keeps a clean cut at high quality and its timeline: compose.py can burn
# new captions onto it without the frames.
python3 "$T/compose.py" /work/run "$T/captions.json" /work/film.mp4 --clean /work/clean.mp4
curl -fsS -T /work/film.mp4 "$FILM_URL"
echo "uploaded film.mp4"
curl -fsS -T /work/clean.mp4 "$CLEAN_URL"
echo "uploaded clean.mp4"
curl -fsS -T /work/clean.json "$TIMELINE_URL"
echo "uploaded clean.json"
cp /work/run/events.json /work/events.json
curl -fsS -T /work/events.json "$EVENTS_URL"
echo "uploaded events.json"
echo "DONE"
