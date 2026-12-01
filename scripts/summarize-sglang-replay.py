"""Measure audible playback in SGLang-Omni's native continuous replay trace."""
import argparse
import base64
import csv
import json
import math
from pathlib import Path
import struct
import wave


NON_SILENT_PEAK = 0.001
OUTPUT_SAMPLE_RATE = 24000


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def summarize(directory, speech_end_seconds):
    manifest = read_json(directory / 'manifest.json')
    input_rate = manifest['input']['sample_rate']
    case, = manifest['cases']
    trace = directory / case['trace_file']
    receipts = read_json(trace.with_name('input-send-receipts.json'))['appends']
    send_times = {receipt['event_id']: receipt['start_s'] for receipt in receipts}
    speech_end_ms = speech_end_seconds * 1000
    first_send_at = speech_end_send_at = None
    output_rate = None
    response_id = None
    response_status = None
    pcm = bytearray()
    non_silent_received_at = []
    server_errors = []
    peak = total_squared = 0
    with trace.open(encoding='utf-8') as lines:
        for line in lines:
            record = json.loads(line)
            event = record['event']
            kind = event.get('type')
            if record['direction'] == 'send' and kind == 'input_audio_buffer.append':
                sent_at = send_times.get(event['event_id'])
                if sent_at is None:
                    continue
                start_ms = event['sglang']['t_start_ms']
                if event['sglang']['seq'] == 0:
                    first_send_at = sent_at
                if start_ms <= speech_end_ms:
                    chunk = base64.b64decode(event['audio'], validate=True)
                    duration_ms = len(chunk) * 1000 / (input_rate * 2)
                    if speech_end_ms < start_ms + duration_ms:
                        speech_end_send_at = sent_at
            elif record['direction'] == 'receive' and kind == 'session.updated':
                output_rate = event['session']['audio']['output']['format']['rate']
            elif record['direction'] == 'receive' and kind == 'error':
                server_errors.append(event['error']['code'])
            elif record['direction'] == 'receive' and kind == 'response.output_audio.delta':
                if output_rate != OUTPUT_SAMPLE_RATE:
                    raise ValueError(f'Expected 24 kHz PCM output, got {output_rate}')
                if response_id is None:
                    response_id = event['response_id']
                if event['response_id'] == response_id:
                    chunk = base64.b64decode(event['delta'], validate=True)
                    pcm.extend(chunk)
                    chunk_peak = 0
                    for sample, in struct.iter_unpack('<h', chunk):
                        chunk_peak = max(chunk_peak, abs(sample))
                        total_squared += sample * sample
                    peak = max(peak, chunk_peak)
                    if chunk_peak / 32768 > NON_SILENT_PEAK:
                        non_silent_received_at.append(record['time_s'])
            elif record['direction'] == 'receive' and kind == 'response.done':
                if event['response']['id'] == response_id:
                    response_status = event['response']['status']
                    break

    def first_audio_latency(sent_at):
        if sent_at is None:
            return None
        first_audio = next((arrival for arrival in non_silent_received_at if arrival >= sent_at), None)
        return None if first_audio is None else (first_audio - sent_at) * 1000

    if pcm:
        with wave.open(str(directory / 'response.wav'), 'wb') as output:
            output.setparams((1, 2, OUTPUT_SAMPLE_RATE, 0, 'NONE', 'not compressed'))
            output.writeframes(pcm)

    return {
        'packet_ms': manifest['config']['packet_ms'],
        'response_status': response_status,
        'server_error_codes': server_errors,
        'stream_playback_latency': {
            'non_silent_peak_threshold': NON_SILENT_PEAK,
            'speech_end_offset_seconds': speech_end_seconds,
            'first_non_silent_from_first_pcm_send_ms': first_audio_latency(first_send_at),
            'first_non_silent_from_speech_end_pcm_send_ms': first_audio_latency(speech_end_send_at),
        },
        'non_silent_audio': bool(non_silent_received_at),
        'output_peak': peak / 32768,
        'output_rms': math.sqrt(total_squared / (len(pcm) // 2)) / 32768 if pcm else None,
        'output_seconds': len(pcm) / (2 * OUTPUT_SAMPLE_RATE),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('replay_directory', type=Path)
    parser.add_argument('--speech-end-offset-seconds', type=float, required=True)
    parser.add_argument('--gpu-memory', type=Path, help='nvidia-smi memory.used CSV from the run')
    args = parser.parse_args()
    if not math.isfinite(args.speech_end_offset_seconds) or args.speech_end_offset_seconds < 0:
        parser.error('--speech-end-offset-seconds must be finite and nonnegative')
    try:
        summary = summarize(args.replay_directory, args.speech_end_offset_seconds)
        if args.gpu_memory is not None:
            with args.gpu_memory.open(encoding='utf-8', newline='') as source:
                rows = csv.reader(source)
                next(rows, None)
                summary['gpu_peak_memory_mib'] = max((int(row[-1]) for row in rows if row), default=None)
    except (OSError, KeyError, ValueError, struct.error) as exc:
        parser.exit(2, f'Unable to summarize replay: {exc}\n')
    result = json.dumps(summary, indent=2, allow_nan=False) + '\n'
    (args.replay_directory / 'playback-summary.json').write_text(result, encoding='utf-8')
    print(result, end='')
    raise SystemExit(0 if summary['non_silent_audio'] else 1)


if __name__ == '__main__':
    main()
