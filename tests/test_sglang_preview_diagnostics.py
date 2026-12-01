"""Exercise opt-in assistant-only diagnostics over the preview WebSocket."""
import asyncio
import base64
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import wave

from fastapi.testclient import TestClient

from backend.sglang_preview import create_preview


ORIGIN = 'http://127.0.0.1:23482'
UTTERANCE = 'test-reply'
MICROPHONE_PCM = struct.pack('<3h', 32000, -30000, 29000)
ASSISTANT_PCM = (struct.pack('<2h', 135, -246), struct.pack('<3h', 357, -468, 579))
CAPTION = 'synthetic caption should not be retained'
EXTRA_RECEIPT_FIELD = 'synthetic client field should not be retained'
WRONG_UTTERANCE = 'synthetic unknown utterance should not be retained'


def encoded(pcm):
    return base64.b64encode(pcm).decode('ascii')


class ScriptedUpstream:
    async def __aenter__(self):
        self.events = asyncio.Queue()
        self.input_audio = []
        self.events.put_nowait({'type': 'session.created'})
        return self

    async def __aexit__(self, *_):
        pass

    async def send(self, raw):
        message = json.loads(raw)
        if message['type'] == 'session.update':
            self.events.put_nowait({'type': 'session.updated', 'session': {'sglang': {'granted': {
                'native_full_duplex': True, 'first_unit_ms': 1035, 'native_unit_ms': 1000,
                'input_audio_format': {'type': 'audio/pcm', 'rate': 16000},
                'output_audio_format': {'type': 'audio/pcm', 'rate': 24000},
            }}}})
        elif message['type'] == 'input_audio_buffer.append':
            self.input_audio.append(base64.b64decode(message['audio'], validate=True))
            self.events.put_nowait({'type': 'response.output_audio_transcript.delta',
                                    'response_id': UTTERANCE, 'delta': CAPTION})
            for pcm in ASSISTANT_PCM:
                self.events.put_nowait({'type': 'response.output_audio.delta',
                                        'response_id': UTTERANCE, 'delta': encoded(pcm)})
            self.events.put_nowait({'type': 'response.done', 'response': {
                'id': UTTERANCE, 'status': 'completed', 'status_details': {'reason': 'end_of_turn'},
            }})

    async def recv(self):
        return json.dumps(await self.events.get())

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.recv()


class PreviewDiagnosticsTests(unittest.TestCase):
    def exercise_session(self, app):
        upstream = ScriptedUpstream()
        with patch('backend.sglang_preview.websockets.connect', return_value=upstream):
            with TestClient(app, base_url=ORIGIN) as client:
                with client.websocket_connect('ws://127.0.0.1:23482/ws?source=live',
                                              headers={'Origin': ORIGIN}) as websocket:
                    ready = websocket.receive_json()
                    self.assertEqual(ready['type'], 'ready')
                    websocket.send_json({'type': 'audio', 'format': 'pcm16', 'sample_rate': 16000,
                                         'sequence': 0, 'data': encoded(MICROPHONE_PCM)})
                    self.assertEqual(websocket.receive_json()['text'], CAPTION)
                    for sequence, pcm in enumerate(ASSISTANT_PCM, 1):
                        playback = websocket.receive_json()
                        self.assertEqual((playback['type'], playback['chunk_seq'], playback['data']),
                                         ('playback', sequence, encoded(pcm)))
                    self.assertEqual(websocket.receive_json()['type'], 'playback_end')
                    websocket.send_json({'type': 'playback_ack', 'utterance_id': WRONG_UTTERANCE, 'chunks': 2})
                    websocket.send_json({'type': 'client_timing', 'event': 'playback_received',
                                         'utterance_id': UTTERANCE, 'chunks': 2,
                                         'extra': EXTRA_RECEIPT_FIELD})
                    websocket.send_json({'type': 'playback_ack', 'utterance_id': UTTERANCE, 'chunks': 2,
                                         'client_received_to_playback_end_ms': 23})
                    websocket.send_json({'type': 'stop_session'})
                    self.assertEqual(websocket.receive()['type'], 'websocket.close')
        self.assertEqual(upstream.input_audio, [MICROPHONE_PCM])
        return ready['upload_token']

    def test_opt_in_trace_keeps_only_assistant_audio_and_playback_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            trace_root = Path(directory)
            self.exercise_session(create_preview())
            self.assertEqual(list(trace_root.iterdir()), [])

            upload_token = self.exercise_session(create_preview(trace_dir=trace_root))
            session_dir, = trace_root.iterdir()
            self.assertEqual(session_dir.stat().st_mode & 0o077, 0)
            self.assertEqual({path.name for path in session_dir.iterdir()}, {'events.jsonl', 'assistant.wav'})
            events_file = session_dir / 'events.jsonl'
            wav_file = session_dir / 'assistant.wav'
            for path in (events_file, wav_file):
                self.assertEqual(path.stat().st_mode & 0o077, 0)
            with wave.open(str(wav_file), 'rb') as recording:
                self.assertEqual((recording.getnchannels(), recording.getsampwidth(), recording.getframerate()),
                                 (1, 2, 24000))
                self.assertEqual(recording.readframes(recording.getnframes()), b''.join(ASSISTANT_PCM))

            raw_events = events_file.read_text(encoding='utf-8')
            for private in (CAPTION, EXTRA_RECEIPT_FIELD, WRONG_UTTERANCE, encoded(MICROPHONE_PCM), upload_token):
                self.assertNotIn(private, raw_events)
            events = [json.loads(line) for line in raw_events.splitlines()]
            sends = [event for event in events if event['event'] == 'audio_sent']
            self.assertEqual([(event['utterance_id'], event['chunk_seq'], event['samples'], event['sample_offset'])
                              for event in sends], [(UTTERANCE, 1, 2, 0), (UTTERANCE, 2, 3, 2)])
            finished, = [event for event in events if event['event'] == 'response_done']
            self.assertEqual((finished['utterance_id'], finished['status'], finished['reason']),
                             (UTTERANCE, 'completed', 'end_of_turn'))
            received, = [event for event in events if event['event'] == 'playback_received']
            ack, = [event for event in events if event['event'] == 'playback_ack']
            self.assertEqual((received['utterance_id'], received['chunk_seq']), (UTTERANCE, 2))
            self.assertEqual((ack['utterance_id'], ack['chunk_seq'], ack['client_received_to_playback_end_ms']),
                             (UTTERANCE, 2, 23))
            self.assertEqual((events[-1]['event'], events[-1]['reason']), ('session_closed', 'browser_stop'))


if __name__ == '__main__':
    unittest.main()
