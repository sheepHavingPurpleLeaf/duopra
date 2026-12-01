# Duopra on SGLang-Omni

This experiment runs the native MiniCPM-o full-duplex pipeline on one NVIDIA GPU with the original Duopra Safetensors. It uses the SGLang-Omni WebSocket on loopback. The existing Duopra browser, authentication, and default NVIDIA runtime have their own entry points.

## Live Duopra browser preview

The opt-in preview serves the existing Duopra interface over SGLang-Omni. It supports microphone conversations, audio-file replay, captions, and playback cancellation. A single live session owns the preview. Set the voice reference at model startup so both the speaker embedding and waveform decoder use the same WAV.

With the patches from the next section applied, start SGLang in its CUDA environment. Set `reference_wav` and `model_dir` to absolute paths readable by the GPU service. Keep the personal WAV outside the source checkout and web root.

```bash
DUOPRA_SGLANG_PARITY=1 DUOPRA_SGLANG_BF16_PROJECTOR=1 \
  sgl-omni serve --model-path "$model_dir" --variant session --enable-realtime \
  --host 127.0.0.1 --port 23480 --reference_audio "$reference_wav" \
  --max_sessions 1 --thinker.engine.dtype bfloat16 --talker.engine.dtype bfloat16 \
  --sampling.greedy true --sampling.force_listen_count 0 --sampling.max_new_tokens_per_unit 50 \
  --window.sliding_window_mode off
```

Run the bridge from the Duopra checkout with the project's Python dependencies. Use the same-machine loopback address or the local end of an SSH forward if the GPU is remote.

```bash
python backend/sglang_preview.py --port 23482 --upstream http://127.0.0.1:23480
```

Open [localhost:23482](http://localhost:23482), allow the microphone, and start a conversation. For private remote HTTPS access, set `DUOPRA_TAILNET_USER` and `DUOPRA_PUBLIC_ORIGIN` on the bridge and [serve its loopback port with Tailscale](https://tailscale.com/docs/features/tailscale-serve#identity-headers). The bridge verifies the authenticated account for both HTTP and WebSocket traffic. Use the exact HTTPS origin, including the port.

## Reproduce

Use SGLang-Omni commit `3ca67c18c90233017d7f6aae9a1d6cd70e2319a8` and Duopra weights at `4fa4bdd10242b3d1ae2ac99875547e24a5847efc`. The AutoDL environment used SGLang 0.5.23, Torch 2.14.1+cu130, FlashInfer 0.7.2, and a CUDA 13 toolkit. The original Duopra baseline used Torch 2.8.0+cu128 and Transformers 4.57.6.

For a wheel-provided CUDA 13 toolkit, `cu13/lib64` must resolve to the library directory and its `libcudart.so` must resolve to `libcudart.so.13`. Check these link names if FlashInfer fails to link with `-lcudart` during the first launch.

Run the original acceptance with `scripts/start.sh` and `scripts/accept-local.py --transport stream --speech-end-offset-seconds 13.84`. The sample is the repository's `docs/assets/audio/correction-user.mp3` decoded as mono 16 kHz PCM16 WAV. The measured WAV SHA-256 was `ff5027107e078846bbc6f1d5ab6244557c0441fcb146f9279153430a357ed2a5`.

Use a separate SGLang-Omni checkout for the patches. From the Duopra root, with `sglang_source`, `sglang_venv`, `model_dir`, `fixture_wav`, and `run_dir` set to absolute paths, run the stock test or apply the experimental patches. `run_dir` must be a new path under an existing directory.

```bash
bash scripts/run-sglang-benchmark.sh \
  "$sglang_source" "$sglang_venv" "$model_dir" "$fixture_wav" "$run_dir"
```

```bash
duopra_root=$PWD
for patch in duopra-runtime duopra-private-output duopra-fp32-kernels \
             duopra-fixture-tools duopra-voice-interrupt duopra-replay-cadence; do
  git -C "$sglang_source" apply --whitespace=error "$duopra_root/deploy/sglang/$patch.patch"
done

DUOPRA_SGLANG_PARITY=1 NVIDIA_TF32_OVERRIDE=0 \
  bash scripts/run-sglang-benchmark.sh \
  "$sglang_source" "$sglang_venv" "$model_dir" "$fixture_wav" "$run_dir" \
  --thinker.engine.dtype float32 --thinker.engine.attention_backend torch_native \
  --thinker.engine.disable_cuda_graph true --batch_sessions false --speech.gather_window_ms 0

python scripts/summarize-sglang-replay.py "$run_dir/replay" \
  --speech-end-offset-seconds 13.84 --gpu-memory "$run_dir/gpu-memory.csv"
```

Set `DUOPRA_SGLANG_WARMUP=1` to run a complete replay before opening the measured session. The runner stores the model revision, sample hashes, configuration, GPU residency samples, protocol trace, and per-unit profiler output. The summarizer exports the first audio-bearing response and measures arrival of its first PCM chunk above the original `0.001` peak threshold using the recorded send clock.

The original and SGLang runs use the same 100 ms packet size and padded PCM. The original runtime measures compute inside a synchronized inference step. The SGLang profiler observes wall time from input readiness through completion, including scheduling and interstage handoff. Keep those boundaries with the recorded values when comparing results.

## Tool and interruption fixtures

Run the original Duopra service with `DUPLEX_CUSTOM_TOOLS` pointing to `scripts/fixtures/correction-tools`. `scripts/accept-local-tool.py` accepts the same correction WAV and checks the fixture call, later result injection, and the amount spoken after injection. For the paired latency measurement, run that check once to warm the service, then run `scripts/accept-local.py` with `--fixture-tool currency.get_exchange_rate` and the same streaming options as the original benchmark. The SGLang experiment uses `DUOPRA_SGLANG_TOOL_FIXTURE` pointing to the same directory, `PYTHONPATH` including the original `backend/tools` and `backend/web`, and `DUOPRA_SGLANG_TOOL_EVENTS` pointing to a file inside the run directory. It delegates to the original `ToolSession` in fixture mode and exposes one local, read-only tool. The registered private tokens and their hidden rows are filtered before public transcript and speech conditioning.

`scripts/accept-local-interruption.py` supports the original browser protocol and `--backend sglang`. Use `context.wav` and `interrupt.wav` from `synthetic_user_interruption/10/` of the [pinned Full-Duplex-Bench mirror](https://huggingface.co/datasets/zhaochenyang20/full-duplex-bench/blob/800e9b2d5493880fdd9e3396e9586344ed707ea8/v1.0/synthetic_user_interruption.zip). The probe waits for audible output, sends the second clip during playout, and looks for model-driven cancellation and a new reply. Set `DUOPRA_SGLANG_INTERRUPT_CONTEXT` and `DUOPRA_SGLANG_INTERRUPT_CLIP` to their absolute paths to run this probe in the same SGLang service after the correction replay. The SGLang patch cancels an active reply when the model ends the turn after new speech.

## AutoDL measurements

The [recorded measurements](autodl-results-2026-12-01.json) include exact input hashes, observed response latency, per-unit timings, GPU residency, and separate behavior checks. Sessions ran serially on one RTX PRO 6000. The original acceptance stopped at the first reply, while the Omni replay drained all 34.5 seconds of input. Audio content and time spent speaking varied by runtime.
