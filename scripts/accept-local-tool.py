"""Replay the Duopra correction sample with a deterministic local currency tool."""
import argparse
import asyncio
import base64
from contextlib import suppress
import json
from pathlib import Path
import re
import runpy
import struct
from urllib.parse import urlencode
import wave

import httpx
import websockets
from websockets.exceptions import ConnectionClosed


SCRIPT_DIR = Path(__file__).resolve().parent
TOOL = 'currency.get_exchange_rate'
EXPECTED_ARGUMENTS = {'amount': 150, 'from_currency': 'EUR', 'to_currency': 'USD'}
EXPECTED_RESULT = {'status': 'success', 'converted_amount': 165, 'rate': 1.1}
RESULT_AMOUNT = re.compile(r'(?<!\d)165(?!\d)|onehundred(?:and)?sixtyfive', re.IGNORECASE)
PRIVATE_MARKERS = re.compile(r'</?\s*(?:delegate|backend)\b|["\'](?:call_id|arguments|fixture_key)["\']\s*:',
                             re.IGNORECASE)


async def replay(port, filename):
    with wave.open(str(filename), 'rb') as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 16000):
            raise ValueError('Replay requires the mono 16 kHz PCM16 correction sample')
        # The original streamed acceptance appends 20 seconds of silence.
        total_samples = audio.getnframes() + 20 * 16000
    final_tick = (total_samples - 16560) // 16000
    stream_audio = runpy.run_path(str(SCRIPT_DIR / 'accept-local.py'))['stream_audio']
    origin = f'http://127.0.0.1:{port}'
    async with httpx.AsyncClient(base_url=origin, timeout=30) as client:
        proof_response = await client.get('/api/model-proof')
        proof_response.raise_for_status()
        proof = proof_response.json()
        if not (proof['ready'] and proof['proof']['backend'] == 'nvidia-cuda'
                and proof['proof']['model_variant'] == 'Duopra' and proof['proof']['final_projector_loaded']):
            raise ValueError('Original NVIDIA Duopra model proof is missing')
    query = urlencode({'fixture_tools': '1', 'initial_tools': json.dumps([TOOL]), 'personal_authorized': 'false'})
    messages = []
    async with websockets.connect(f'ws://127.0.0.1:{port}/ws?{query}', origin=origin,
                                  max_size=4 * 1024 * 1024, open_timeout=120) as websocket:
        while True:
            ready = json.loads(await websocket.recv())
            if ready['type'] == 'fatal_error':
                raise RuntimeError(f'Session setup failed: {ready.get("code")}')
            if ready['type'] == 'ready':
                break
        state = ready['tool_state']
        if (state['executor_mode'] != 'fixture' or state['personal_authorized']
                or [tool['name'] for tool in state['hot_tools']] != [TOOL]):
            raise ValueError('Session did not enable only the local correction fixture')
        sender = asyncio.create_task(stream_audio(websocket, filename, {}))
        try:
            while True:
                message = json.loads(await websocket.recv())
                kind = message['type']
                if kind in {'tool_event', 'playback', 'text', 'timing', 'fatal_error', 'command_error'}:
                    messages.append(message)
                if kind in {'fatal_error', 'command_error'} or (kind == 'timing' and message['tick'] >= final_tick):
                    break
        finally:
            if not sender.done():
                sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        with suppress(ConnectionClosed):
            await websocket.send(json.dumps({'type': 'stop_session'}))
    return messages


def summarize(messages):
    tool_events = [message['event'] for message in messages if message['type'] == 'tool_event']
    calls = [event for event in tool_events if event['type'] == 'submitted']
    execution_id = calls[0]['execution_id'] if len(calls) == 1 else None
    related = [event for event in tool_events if execution_id and event.get('execution_id') == execution_id]
    completed = [event for event in related if event['type'] == 'completed']
    injected = [event for event in related if event['type'] == 'injected']
    delivered_unit = injected[0]['delivered_unit'] if len(injected) == 1 else None
    one_correct_call = len(calls) == 1 and calls[0]['tool'] == TOOL and calls[0]['arguments'] == EXPECTED_ARGUMENTS
    result_matches = (len(completed) == 1 and completed[0]['payload'].get('is_fixture') is True
                      and completed[0]['payload'].get('result') == EXPECTED_RESULT)
    result_reinjected = (delivered_unit is not None and len(completed) == 1
                         and injected[0]['action_kind'] == 'call'
                         and calls[0]['call_id'] == completed[0]['call_id'] == injected[0]['call_id']
                         and calls[0]['seq'] < completed[0]['seq'] < injected[0]['seq']
                         and calls[0]['unit_index'] < delivered_unit)
    text = []
    text_after_injection = []
    pcm = bytearray()
    received_injection = False
    for message in messages:
        if message['type'] == 'tool_event' and injected and message['event'] == injected[0]:
            received_injection = True
        elif message['type'] in {'playback', 'text'}:
            text.append(message.get('text', ''))
            if received_injection:
                text_after_injection.append(message.get('text', ''))
                if message['type'] == 'playback':
                    if (message['channels'], message['sample_rate']) != (1, 24000):
                        raise ValueError('Expected mono 24 kHz PCM output')
                    pcm.extend(base64.b64decode(message['data'], validate=True))
    session_errors = [message.get('code', message['type']) for message in messages
                      if message['type'] in {'fatal_error', 'command_error'}]
    checks = {
        'one_correct_call': one_correct_call,
        'completed_with_fixture_result': result_matches,
        'correlated_result_injected_in_later_unit': result_reinjected,
        # Native text deltas can drop whitespace at an inference-unit boundary.
        'public_reply_mentions_165_after_injection': bool(RESULT_AMOUNT.search(
            re.sub(r'[\s-]+', '', ''.join(text_after_injection)))),
        'non_silent_audio_after_injection': any(abs(sample) > 32.768 for sample, in struct.iter_unpack('<h', pcm)),
        'public_text_has_no_private_markers': not PRIVATE_MARKERS.search(''.join(text)),
        'no_private_audio_conditioning': all(message['private_conditioning_violations'] == 0
                                              for message in messages if message['type'] == 'timing'),
        'no_session_errors': not session_errors,
    }
    return ({'passed': all(checks.values()), 'checks': checks, 'tool_events': tool_events, 'session_errors': session_errors,
             'text': ''.join(text), 'text_after_injection': ''.join(text_after_injection)}, pcm)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=23479)
    parser.add_argument('--audio', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--timeout', type=float, default=120)
    args = parser.parse_args()

    async def run():
        return await asyncio.wait_for(replay(args.port, args.audio), timeout=args.timeout)

    result, pcm = summarize(asyncio.run(run()))
    args.output.mkdir(parents=True, exist_ok=True)
    report = json.dumps(result, ensure_ascii=False, indent=2) + '\n'
    (args.output / 'tool-result.json').write_text(report, encoding='utf-8')
    if pcm:
        with wave.open(str(args.output / 'response-after-tool.wav'), 'wb') as output:
            output.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
            output.writeframes(pcm)
    print(report, end='')
    raise SystemExit(0 if result['passed'] else 1)


if __name__ == '__main__':
    main()
