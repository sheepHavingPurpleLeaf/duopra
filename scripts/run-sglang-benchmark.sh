#!/usr/bin/env bash
set -euo pipefail
umask 077

if (( $# < 5 )); then
    echo "Usage: $0 SGLANG_SOURCE VENV MODEL WAV NEW_OUTPUT_DIR [SGLANG_CONFIG_OVERRIDES...]" >&2
    exit 2
fi

source_dir=$(realpath "$1")
venv=$(realpath "$2")
model=$(realpath "$3")
sample=$(realpath "$4")
out=$(realpath -m "$5")
script_dir=$(dirname "$(realpath "$0")")
shift 5
python=$venv/bin/python
cli=$venv/bin/sgl-omni
test -x "$cli"
test -f "$sample"
test -d "$source_dir/sglang_omni"
mkdir "$out"

export PYTHONPATH="$source_dir${PYTHONPATH:+:$PYTHONPATH}"
export CUDA_VISIBLE_DEVICES=0 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
toolkit=$("$python" -c 'import sysconfig; print(sysconfig.get_path("purelib") + "/nvidia/cu13")')
if [[ -x "$toolkit/bin/nvcc" ]]; then
    export CUDA_HOME=$toolkit PATH="$toolkit/bin:$venv/bin:$PATH"
fi
cd "$source_dir"

revision=3ca67c18c90233017d7f6aae9a1d6cd70e2319a8
model_revision=4fa4bdd10242b3d1ae2ac99875547e24a5847efc
port=23480
opts=(--model-path "$model" --variant session --max_sessions 1
      --sampling.greedy true --sampling.force_listen_count 0
      --sampling.max_new_tokens_per_unit 50 --window.sliding_window_mode off "$@")
printf '%s\n' "$revision" > "$out/sglang-revision.txt"
printf '%s\n' "${DUOPRA_SGLANG_PARITY:-0}" > "$out/duopra-parity-enabled.txt"
"$python" - <<'PY' > "$out/runtime-versions.txt"
from importlib.metadata import version

for package in ('sglang-omni', 'sglang', 'torch', 'flashinfer-python'):
    print(f'{package} {version(package)}')
PY
printf '%q ' "${opts[@]}" > "$out/config-overrides.txt"
printf '\n' >> "$out/config-overrides.txt"
"$python" - "$sample" "$out/input.wav" <<'PY'
import sys
import wave

import numpy as np

with wave.open(sys.argv[1], 'rb') as wav:
    if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000):
        raise ValueError('Expected the original mono 16 kHz PCM16 fixture')
    samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2')
    params = wav.getparams()
# Match the original browser replay's PCM16 quantization and 20-second tail.
pcm = (samples.astype('float32') / 32768 * 32767).astype('<i2')
with wave.open(sys.argv[2], 'wb') as wav:
    wav.setparams(params)
    wav.writeframes(pcm.tobytes() + bytes(16000 * 2 * 20))
PY
sha256sum "$sample" "$out/input.wav" > "$out/audio-sha256.txt"
"$cli" config resolve "${opts[@]}" > "$out/resolved.yaml"

nvidia-smi --query-gpu=timestamp,memory.used --format=csv,nounits --loop-ms=250 > "$out/gpu-memory.csv" &
monitor=$!
setsid "$cli" serve "${opts[@]}" --model-name Chechen123/Duopra --enable-realtime \
    --host 127.0.0.1 --port "$port" > "$out/service.log" 2>&1 &
server=$!
cleanup() {
    kill -TERM -- "-$server" 2>/dev/null || true
    kill -TERM "$monitor" 2>/dev/null || true
    wait "$server" "$monitor" 2>/dev/null || true
}
trap cleanup EXIT

for ((attempt=0; attempt<300; attempt++)); do
    if curl --fail --silent --max-time 2 "http://127.0.0.1:$port/v1/realtime/capabilities" > "$out/capabilities.json"; then
        break
    fi
    if ! kill -0 "$server" 2>/dev/null; then
        break
    fi
    sleep 2
done
if [[ ! -s "$out/capabilities.json" ]]; then
    tail -50 "$out/service.log" >&2
    exit 1
fi
"$python" -c 'import json, sys; assert json.load(open(sys.argv[1]))["native_full_duplex"] is True' \
    "$out/capabilities.json"

run_replay() {
    "$python" - --url "ws://127.0.0.1:$port/v1/realtime" --profile minicpmo-native-pr2377 \
    --server-revision "$revision" --model Chechen123/Duopra --model-revision "$model_revision" \
    --audio "$out/input.wav" --output "$1" --timeout 120 <<'PY'
from benchmarks.duplex import client

# Use the same 100 ms packets as scripts/accept-local.py.
client.PACKET_MS = 100
client.PACKET_BYTES = client.SAMPLE_RATE * client.PACKET_MS // 1000 * 2
from benchmarks.eval.benchmark_duplex import main

main()
PY
}

if [[ ${DUOPRA_SGLANG_WARMUP:-0} == 1 ]]; then
    run_replay "$out/warmup" > "$out/warmup.log"
fi

profile_url="http://127.0.0.1:$port"
profile_spec=$("$python" -c 'import json,sys; print(json.dumps({"run_id": "duopra", "event_dir": sys.argv[1], "event_buffer_capacity": 8192}))' "$out/profile")
curl --fail --silent --show-error -H 'Content-Type: application/json' -d "$profile_spec" \
    "$profile_url/start_request_profile" > "$out/profile-start.json"

replay_status=0
run_replay "$out/replay" || replay_status=$?
curl --fail --silent --show-error -H 'Content-Type: application/json' -d '{}' \
    "$profile_url/stop_request_profile" > "$out/profile-stop.json"
# The profiler publishes each process's completion sidecar asynchronously.
shopt -s nullglob
for ((attempt=0; attempt<50; attempt++)); do
    statuses=("$out"/profile/run_status_*.json)
    if (( ${#statuses[@]} >= 5 )); then
        break
    fi
    sleep 0.2
done
if (( ${#statuses[@]} < 5 )); then
    echo "Incomplete profiler artifacts in $out/profile" >&2
else
    "$python" - "$out/profile" "$out/unit-timing.json" <<'PY'
import json
from pathlib import Path
import sys

from sglang_omni.profiler.duplex_metrics import build_duplex_session_metrics

profile = Path(sys.argv[1])
sidecars = [json.loads(path.read_text()) for path in sorted(profile.glob('run_status_*.json'))]
timing = build_duplex_session_metrics(profile)
timing['event_storage_complete'] = all(sidecar['complete'] for sidecar in sidecars)
Path(sys.argv[2]).write_text(json.dumps(timing, indent=2, allow_nan=False) + '\n')
PY
fi
if [[ -n ${DUOPRA_SGLANG_INTERRUPT_CONTEXT:-} ]]; then
    "$python" "$script_dir/accept-local-interruption.py" --backend sglang --port "$port" \
        --context "$DUOPRA_SGLANG_INTERRUPT_CONTEXT" --interrupt "$DUOPRA_SGLANG_INTERRUPT_CLIP" \
        --output "$out/interruption.json" > "$out/interruption.log" || replay_status=$?
fi
exit "$replay_status"
