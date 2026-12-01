"""Check native voice interruption through Duopra's browser WebSocket protocol."""
import argparse
import asyncio
import base64
from dataclasses import dataclass
from hashlib import sha256
import json
from math import gcd
from pathlib import Path
import time

import numpy as np
from scipy.signal import resample_poly
import soundfile as sf
import websockets


INPUT_RATE = 16000
OUTPUT_RATE = 24000
PACKET_SAMPLES = 1600
FIRST_UNIT_SAMPLES = 16560
SILENCE = np.zeros(PACKET_SAMPLES, dtype='<i2')
POSTROLL_PACKETS = 200
SPEECH_RMS = 0.001


def pcm_input(filename):
    raw = Path(filename).read_bytes()
    waveform, rate = sf.read(filename, dtype='float32', always_2d=True)
    factor = gcd(rate, INPUT_RATE)
    samples = resample_poly(waveform.mean(axis=1), INPUT_RATE // factor, rate // factor)
    if not samples.size or not np.isfinite(samples).all():
        raise ValueError(f'Invalid input audio: {filename}')
    pcm = (np.clip(samples, -1, 1) * 32767).astype('<i2')
    padding = -len(pcm) % PACKET_SAMPLES
    return np.pad(pcm, (0, padding)), sha256(raw).hexdigest()


def voiced_spans(pcm, rate, start):
    frame_samples = rate // 50
    samples = pcm.astype('float32') / 32768
    for index in range(0, len(samples), frame_samples):
        frame = samples[index:index + frame_samples]
        if np.sqrt(np.mean(frame ** 2)) > SPEECH_RMS:
            yield start + index / rate, start + (index + len(frame)) / rate


@dataclass
class Playback:
    utterance_id: str
    chunk_seq: int
    end: float
    voiced: list[tuple[float, float]]


async def open_session(ws, backend):
    while True:
        ready = json.loads(await ws.recv())
        kind = ready['type']
        if kind in ('fatal_error', 'error'):
            raise RuntimeError(f'Session setup failed: {ready.get("error", ready.get("code"))}')
        if backend == 'sglang' and kind == 'session.created':
            await ws.send(json.dumps({'type': 'session.update', 'event_id': 'open',
                                      'session': {'output_modalities': ['audio']}}))
        elif backend == 'sglang' and kind == 'session.updated':
            session = ready['session']
            granted = session['sglang']['granted']
            first = granted['first_unit_ms'] * INPUT_RATE // 1000
            following = granted['native_unit_ms'] * INPUT_RATE // 1000
            if (not granted['native_full_duplex'] or granted['input_audio_format']['rate'] != INPUT_RATE
                    or granted['output_audio_format']['rate'] != OUTPUT_RATE
                    or session['model'].split('/')[-1] != 'Duopra'):
                raise RuntimeError('Session does not expose native SGLang Duopra audio')
            break
        elif backend == 'original' and kind == 'ready':
            first, following = ready['native_first_samples'], ready['native_subsequent_samples']
            if ready['model'] != 'Duopra':
                raise RuntimeError('Session does not expose Duopra audio')
            break
    if (first, following) != (FIRST_UNIT_SAMPLES, INPUT_RATE):
        raise RuntimeError(f'Unexpected native Duopra framing: {first}, {following}')
    return {'first_samples': first, 'following_samples': following}


def sglang_message(event):
    """Read the native realtime event using the original replay's event fields."""
    kind = event['type']
    if kind == 'response.output_audio.delta':
        unit = event['sglang']
        return {'type': 'playback', 'data': event['delta'], 'utterance_id': event['response_id'],
                'chunk_seq': unit['chunk_seq'], 'tick': int(unit['unit_id'].removeprefix('unit_')),
                'channels': 1, 'sample_rate': OUTPUT_RATE}
    if kind in ('response.output_text.delta', 'response.output_audio_transcript.delta'):
        return {'type': 'text', 'utterance_id': event['response_id'], 'text': event['delta']}
    if kind == 'response.done':
        response = event['response']
        if response['status'] == 'cancelled':
            return {'type': 'playback_cancel', 'utterance_ids': [response['id']],
                    'reason': response['status_details']['reason'],
                    'tick': int(event['sglang']['unit_id'].removeprefix('unit_'))}
        if response['status'] == 'completed':
            return {'type': 'playback_end', 'utterance_id': response['id']}
        return {'type': 'fatal_error', 'code': response['status']}
    if kind == 'sglang.unit.done':
        completed_tick = int(event['unit_id'].removeprefix('unit_'))
        return {'type': 'timing', 'input_processed_seconds': (FIRST_UNIT_SAMPLES / INPUT_RATE + completed_tick)}
    if kind == 'error':
        return {'type': 'fatal_error', 'code': event['error']['code']}
    return event


async def replay(args, context, interruption, result):
    origin = f'http://127.0.0.1:{args.port}'
    sglang = args.backend == 'sglang'
    endpoint = '/v1/realtime' if sglang else '/ws?initial_tools=%5B%5D&fixture_tools=1'
    uri = f'ws://127.0.0.1:{args.port}{endpoint}'
    async with websockets.connect(uri, origin=origin, max_size=4 * 1024 * 1024) as ws:
        result['framing'] = await open_session(ws, args.backend)

        started = time.perf_counter()
        chunks = []
        ended = set()
        cancelled = {}
        input_voice = []
        old = None
        new = None
        final_sample = None

        def now():
            return time.perf_counter() - started

        async def sender():
            nonlocal old, final_sample
            interruption_index = silence_count = 0
            sequence = 0
            acknowledgements = set()
            while True:
                sent_at = now()
                if not sglang:
                    for chunk in chunks:
                        key = chunk.utterance_id, chunk.chunk_seq
                        if (chunk.end <= sent_at and key not in acknowledgements
                                and chunk.utterance_id not in cancelled):
                            await ws.send(json.dumps({'type': 'playback_ack', 'utterance_id': key[0], 'chunks': key[1]}))
                            acknowledgements.add(key)

                packet_start = sequence * PACKET_SAMPLES
                if packet_start < len(context):
                    packet = context[packet_start:packet_start + PACKET_SAMPLES]
                else:
                    if old is None:
                        # Trigger from audible playout on a still-open model turn.
                        for chunk in chunks:
                            if (chunk.utterance_id not in ended and chunk.utterance_id not in cancelled
                                    and any(start <= sent_at < end for start, end in chunk.voiced)):
                                old = chunk.utterance_id
                                result['interrupted_utterance_id'] = old
                                result['interruption_first_send_seconds'] = sent_at
                                final_sample = packet_start + len(interruption) + POSTROLL_PACKETS * PACKET_SAMPLES
                                break
                    if old is not None and interruption_index < len(interruption):
                        packet = interruption[interruption_index:interruption_index + PACKET_SAMPLES]
                        interruption_index += PACKET_SAMPLES
                        input_voice.extend(voiced_spans(packet, INPUT_RATE, sent_at))
                    else:
                        if old is None and silence_count == POSTROLL_PACKETS:
                            raise RuntimeError('No audible, still-open reply while waiting to interrupt')
                        packet = SILENCE
                        silence_count += 1

                encoded = base64.b64encode(packet.tobytes()).decode()
                if sglang:
                    message = {'type': 'input_audio_buffer.append', 'event_id': f'audio-{sequence}',
                               'audio': encoded, 'sglang': {'seq': sequence, 't_start_ms': sequence * 100.0}}
                else:
                    message = {'type': 'audio', 'format': 'pcm16', 'sample_rate': INPUT_RATE,
                               'sequence': sequence, 'data': encoded}
                await ws.send(json.dumps(message))
                sequence += 1
                if final_sample is not None and sequence * PACKET_SAMPLES >= final_sample:
                    return
                await asyncio.sleep(0.1)

        async def receiver():
            nonlocal new
            while True:
                message = json.loads(await ws.recv())
                received_at = now()
                if sglang:
                    message = sglang_message(message)
                kind = message['type']
                if kind in ('command_error', 'fatal_error'):
                    raise RuntimeError(f'Native session error: {message.get("code", kind)}')
                if kind == 'playback':
                    if (message['channels'], message['sample_rate']) != (1, OUTPUT_RATE):
                        raise RuntimeError('Unexpected playback audio format')
                    utterance_id = message['utterance_id']
                    pcm = np.frombuffer(base64.b64decode(message['data'], validate=True), dtype='<i2')
                    cursor = max((chunk.end for chunk in chunks if chunk.utterance_id not in cancelled), default=0)
                    playout_start = cursor if cursor > received_at else received_at + 0.02
                    audio = list(voiced_spans(pcm, OUTPUT_RATE, playout_start))
                    chunks.append(Playback(utterance_id, message['chunk_seq'], playout_start + len(pcm) / OUTPUT_RATE, audio))
                    if old in cancelled and utterance_id != old and audio and new is None:
                        new = utterance_id
                        result['new_utterance_id'] = new
                        result['new_playback_tick'] = message['tick']
                if kind in ('playback', 'text') and message.get('text'):
                    texts = result['text_by_utterance']
                    utterance_id = message['utterance_id']
                    texts[utterance_id] = texts.get(utterance_id, '') + message['text']
                elif kind == 'playback_cancel':
                    for utterance_id in message['utterance_ids']:
                        cancelled[utterance_id] = received_at
                    if old in message['utterance_ids']:
                        result['cancellation'] = {'seconds': received_at, 'tick': message['tick'], 'reason': message['reason']}
                elif kind == 'playback_end':
                    ended.add(message['utterance_id'])
                    if message['utterance_id'] == old and old not in cancelled:
                        result['old_ended_before_cancellation'] = True
                    if message['utterance_id'] == new:
                        result['new_utterance_ended'] = True
                elif kind == 'timing':
                    if message.get('private_conditioning_violations', 0):
                        raise RuntimeError('Private data entered speech conditioning')
                    if new in ended:
                        return
                    if final_sample is not None:
                        last_full_unit = FIRST_UNIT_SAMPLES + (final_sample - FIRST_UNIT_SAMPLES) // INPUT_RATE * INPUT_RATE
                        if message['input_processed_seconds'] * INPUT_RATE >= last_full_unit - 0.5:
                            return

        send_task = asyncio.create_task(sender())
        receive_task = asyncio.create_task(receiver())
        try:
            done, _ = await asyncio.wait((send_task, receive_task), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            await receive_task
        finally:
            for task in (send_task, receive_task):
                task.cancel()
            await asyncio.gather(send_task, receive_task, return_exceptions=True)
            if old is not None:
                cancel_at = cancelled.get(old, float('inf'))
                result['voiced_overlap_ms'] = round(1000 * sum(
                    max(0, min(input_end, output_end, cancel_at) - max(input_start, output_start))
                    for input_start, input_end in input_voice
                    for chunk in chunks if chunk.utterance_id == old
                    for output_start, output_end in chunk.voiced
                ), 2)
        close = {'type': 'session.close', 'event_id': 'close'} if sglang else {'type': 'stop_session'}
        await ws.send(json.dumps(close))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', choices=('original', 'sglang'), default='original')
    parser.add_argument('--port', type=int, help='Defaults to 23479 for original or 23480 for SGLang')
    parser.add_argument('--context', required=True, type=Path)
    parser.add_argument('--interrupt', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--timeout', type=float, default=150)
    args = parser.parse_args()
    if args.port is None:
        args.port = 23480 if args.backend == 'sglang' else 23479
    context, context_hash = pcm_input(args.context)
    interruption, interrupt_hash = pcm_input(args.interrupt)
    result = {
        'backend': args.backend,
        'input_sha256': {'context': context_hash, 'interrupt': interrupt_hash},
        'client_cancel_sent': False, 'text_by_utterance': {}, 'voiced_overlap_ms': 0,
    }
    try:
        asyncio.run(asyncio.wait_for(replay(args, context, interruption, result), timeout=args.timeout))
    except (RuntimeError, TimeoutError, websockets.WebSocketException) as error:
        result['error'] = str(error) or type(error).__name__
    cancellation = result.get('cancellation', {})
    result['checks'] = {
        'voiced_playout_overlap': result['voiced_overlap_ms'] >= 20,
        'model_cancelled_old_reply': (cancellation.get('reason') == 'model_eos_after_user_speech'
                                      and not result.get('old_ended_before_cancellation')),
        'new_audible_reply_ended': (bool(result.get('new_utterance_ended'))
                                    and result['new_playback_tick'] > cancellation['tick']),
    }
    result['passed'] = 'error' not in result and all(result['checks'].values())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
