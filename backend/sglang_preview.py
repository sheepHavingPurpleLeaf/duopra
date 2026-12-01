"""Serve the Duopra browser with a loopback SGLang-Omni realtime backend."""
import argparse
import asyncio
import base64
from collections import deque
from contextlib import closing, suppress
from http.client import HTTPConnection, HTTPException as HTTPProtocolError
import json
import logging
import os
from pathlib import Path
import secrets
import sys
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import websockets

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'web'))
from security import PublicAccess
from upload_audio import MAX_BYTES, decode_audio

if __package__:
    from .sglang_preview_trace import PreviewTrace
else:
    from sglang_preview_trace import PreviewTrace

DEFAULT_UPSTREAM = 'http://127.0.0.1:23481'
DEFAULT_PORT = 23482
INPUT_RATE = 16000
OUTPUT_RATE = 24000
POSTROLL_SECONDS = 20
RECEIPTS = {'playback_ack', 'playback_started', 'playback_finished', 'client_timing'}
LOGGER = logging.getLogger(__name__)


class PreviewAccess(PublicAccess):
    def __init__(self, app, port, tailnet_user=None, origin=None):
        if bool(tailnet_user) != bool(origin) or (origin and not origin.startswith('https://')):
            raise ValueError('Set a tailnet user and exact HTTPS origin together')
        super().__init__(app, origin or f'http://127.0.0.1:{port}', development=True)
        self.tailnet_user = tailnet_user

    def accepts_origin(self, headers):
        if self.tailnet_user:
            return headers.get('origin') == self.origin
        return super().accepts_origin(headers)

    async def __call__(self, scope, receive, send):
        if self.tailnet_user and scope['type'] in ('http', 'websocket'):
            identity = [value.decode('utf-8', errors='replace')
                        for key, value in scope['headers'] if key.lower() == b'tailscale-user-login']
            if identity != [self.tailnet_user]:
                if scope['type'] == 'websocket':
                    return await send({'type': 'websocket.close', 'code': 1008})
                return await JSONResponse({'detail': 'Tailnet account required'}, status_code=403)(
                    scope, receive, send,
                )
        await super().__call__(scope, receive, send)


class PreviewSession:
    def __init__(self, browser, trace=None):
        self.browser = browser
        self.trace = trace
        self.upload_mode = browser.query_params.get('source') == 'audio_file'
        self.id = secrets.token_hex(12)
        self.token = secrets.token_urlsafe(24)
        self.upstream = None
        self.next_sequence = 0
        self.sent_samples = 0
        self.output_chunks = 0
        self.trace_chunks = deque(maxlen=128)
        self.first_samples = 0
        self.following_samples = 0
        self.closed = False
        self.close_reason = 'upstream_disconnected'
        self.upload_busy = False
        self.upload_task = None
        self.browser_send = asyncio.Lock()

    async def send_browser(self, message):
        async with self.browser_send:
            if not self.closed:
                await self.browser.send_json(message)

    async def send_upstream(self, message):
        await self.upstream.send(json.dumps(message))

    async def negotiate(self):
        async with asyncio.timeout(120):
            while True:
                message = json.loads(await self.upstream.recv())
                kind = message['type']
                if kind == 'error':
                    if message.get('error', {}).get('code') in ('admission_rejected', 'server_busy'):
                        return False
                    raise RuntimeError('SGLang rejected the realtime session')
                if kind == 'session.created':
                    await self.send_upstream({'type': 'session.update', 'event_id': 'open',
                                              'session': {'output_modalities': ['audio']}})
                elif kind == 'session.updated':
                    granted = message['session']['sglang']['granted']
                    break
        if (not granted['native_full_duplex']
                or granted['input_audio_format'] != {'type': 'audio/pcm', 'rate': INPUT_RATE}
                or granted['output_audio_format'] != {'type': 'audio/pcm', 'rate': OUTPUT_RATE}
                or not 0 < granted['first_unit_ms'] <= 2000
                or granted['native_unit_ms'] != 1000):
            raise RuntimeError('Unexpected SGLang realtime audio format')
        self.first_samples = granted['first_unit_ms'] * INPUT_RATE // 1000
        self.following_samples = granted['native_unit_ms'] * INPUT_RATE // 1000
        await self.send_browser({
            'type': 'ready', 'session_id': self.id, 'upload_token': self.token,
            'model': 'Duopra · SGLang', 'native_first_samples': self.first_samples,
            'native_subsequent_samples': self.following_samples,
            'manual_interrupt_supported': False, 'tool_state': {'hot_tools': []},
            'playback_diagnostics': self.trace is not None,
        })
        return True

    async def append_pcm(self, pcm):
        sequence = self.next_sequence
        await self.send_upstream({
            'type': 'input_audio_buffer.append', 'event_id': f'audio-{sequence}',
            'audio': base64.b64encode(pcm).decode('ascii'),
            'sglang': {'seq': sequence, 't_start_ms': self.sent_samples * 1000 / INPUT_RATE},
        })
        self.next_sequence += 1
        self.sent_samples += len(pcm) // 2

    async def read_browser(self):
        while True:
            message = await self.browser.receive_json()
            if message['type'] == 'stop_session':
                self.close_reason = 'browser_stop'
                if self.upload_task is not None:
                    self.upload_task.cancel()
                    await asyncio.gather(self.upload_task, return_exceptions=True)
                await self.send_upstream({'type': 'session.close', 'event_id': 'close'})
                return
            if message['type'] in RECEIPTS:
                if self.trace is not None:
                    self.trace_receipt(message)
                continue
            if message['type'] != 'audio':
                await self.send_browser({'type': 'command_error', 'error': 'Unsupported voice session command'})
                continue
            if self.upload_mode or (message['format'], message['sample_rate']) != ('pcm16', INPUT_RATE):
                raise ValueError('Expected microphone PCM16 at 16 kHz')
            sequence, encoded = message['sequence'], message['data']
            if type(sequence) is not int or sequence != self.next_sequence:
                raise ValueError('Audio packets are out of sequence')
            if not isinstance(encoded, str) or len(encoded) > 175000:
                raise ValueError('Invalid audio packet size')
            pcm = base64.b64decode(encoded, validate=True)
            if not pcm or len(pcm) % 2:
                raise ValueError('Expected whole PCM16 samples')
            await self.append_pcm(pcm)

    def trace_receipt(self, message):
        kind = message['type']
        if kind == 'client_timing' and message.get('event') == 'playback_received':
            kind = 'playback_received'
        if kind not in ('playback_received', 'playback_ack'):
            return
        utterance_id, sequence = message.get('utterance_id'), message.get('chunks')
        if type(sequence) is not int or (sequence, utterance_id) not in self.trace_chunks:
            return
        elapsed = message.get('client_received_to_playback_end_ms')
        timing = {}
        if kind == 'playback_ack' and type(elapsed) in (int, float) and 0 <= elapsed <= 3_600_000:
            timing['client_received_to_playback_end_ms'] = elapsed
        self.trace.event(kind, utterance_id=utterance_id, chunk_seq=sequence, **timing)

    async def read_upstream(self):
        async for raw in self.upstream:
            event = json.loads(raw)
            kind = event['type']
            if kind == 'response.output_audio.delta':
                self.output_chunks += 1
                utterance_id, encoded = event['response_id'], event['delta']
                if self.trace is not None:
                    self.trace_chunks.append((self.output_chunks, utterance_id))
                    offsets = self.trace.audio(encoded)
                    samples = (len(encoded) // 4 * 3 - encoded[-2:].count('=')) // 2
                    chunk = {
                        'utterance_id': utterance_id, 'chunk_seq': self.output_chunks, 'samples': samples,
                        'sample_offset': offsets[0] if offsets else None,
                        'recorded_samples': offsets[1] - offsets[0] if offsets else 0,
                    }
                    self.trace.event('audio_upstream', **chunk)
                await self.send_browser({
                    'type': 'playback', 'utterance_id': utterance_id, 'chunk_seq': self.output_chunks,
                    'format': 'pcm_s16le', 'sample_rate': OUTPUT_RATE, 'channels': 1, 'data': encoded,
                })
                if self.trace is not None:
                    self.trace.event('audio_sent', **chunk)
            elif kind in ('response.output_text.delta', 'response.output_audio_transcript.delta'):
                await self.send_browser({'type': 'text', 'utterance_id': event['response_id'], 'text': event['delta']})
            elif kind == 'response.done':
                response = event['response']
                reason = (response.get('status_details') or {}).get('reason')
                if self.trace is not None:
                    self.trace.event('response_done', utterance_id=response['id'],
                                     status=response['status'], reason=reason)
                if response['status'] == 'cancelled':
                    await self.send_browser({
                        'type': 'playback_cancel', 'utterance_ids': [response['id']],
                        'reason': reason or 'model_interrupt',
                    })
                elif response['status'] in ('completed', 'incomplete'):
                    await self.send_browser({'type': 'playback_end', 'utterance_id': response['id']})
            elif kind == 'sglang.unit.done':
                media = event.get('sglang', {}).get('media_time', {})
                duration = media.get('duration_ms', 0)
                await self.send_browser({
                    'type': 'timing', 'upstream_unit_id': event['unit_id'],
                    'input_seconds': duration / 1000,
                    'input_processed_seconds': (media.get('t_start_ms', 0) + duration) / 1000,
                })
            elif kind == 'error':
                fatal = event.get('sglang', {}).get('fatal', False)
                await self.send_browser({
                    'type': 'fatal_error' if fatal else 'command_error',
                    'error': 'SGLang could not process the realtime request.',
                })
                if fatal:
                    self.close_reason = 'upstream_fatal_error'
                    return

    async def replay_file(self, pcm):
        try:
            offset = 0
            while offset < len(pcm) + POSTROLL_SECONDS * INPUT_RATE * 2:
                samples = self.first_samples if offset == 0 else self.following_samples
                size = samples * 2
                block = pcm[offset:offset + size].ljust(size, b'\0')
                await self.append_pcm(block)
                offset += size
                await asyncio.sleep(samples / INPUT_RATE)
                if offset < len(pcm):
                    await self.send_browser({'type': 'media_status', 'state': 'feeding',
                                             'seconds': round(offset / (2 * INPUT_RATE), 2)})
            await self.send_browser({'type': 'media_status', 'state': 'complete',
                                     'seconds': round(len(pcm) / (2 * INPUT_RATE), 2)})
        except (websockets.WebSocketException, RuntimeError):
            with suppress(WebSocketDisconnect, RuntimeError):
                await self.send_browser({'type': 'media_status', 'state': 'error'})
        finally:
            self.upload_busy = False


def create_preview(port=DEFAULT_PORT, upstream=DEFAULT_UPSTREAM, *, tailnet_user=None, origin=None, trace_dir=None):
    location = urlsplit(upstream)
    if (location.scheme != 'http' or location.hostname not in ('127.0.0.1', 'localhost', '::1')
            or location.path not in ('', '/') or location.username or location.password or location.query
            or location.fragment):
        raise ValueError('The SGLang upstream must be a loopback HTTP origin')
    upstream_socket = f'ws://{location.netloc}/v1/realtime'
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    static = ROOT.parent / 'frontend/static'
    app.mount('/static', StaticFiles(directory=static), name='static')
    active = None
    features = {
        'backend': 'sglang', 'voice_only': True, 'model': 'Duopra · SGLang',
        'model_type': 'audio', 'input_modes': ['audio', 'audio_file'], 'upload_limit_mb': 10,
    }

    def upstream_ready():
        try:
            with closing(HTTPConnection(location.hostname, location.port, timeout=2)) as connection:
                connection.request('GET', '/v1/realtime/capabilities')
                response = connection.getresponse()
                if response.status != 200:
                    return False
                capabilities = json.loads(response.read(65536))
            return isinstance(capabilities, dict) and capabilities.get('native_full_duplex') is True
        except (OSError, ValueError, HTTPProtocolError):
            return False

    @app.get('/')
    async def index():
        return FileResponse(static / 'index.html')

    @app.get('/api/config')
    async def config():
        return features

    @app.get('/api/status')
    async def status():
        return {**features, 'configured': await asyncio.to_thread(upstream_ready), 'busy': active is not None}

    @app.get('/health')
    @app.get('/healthz')
    async def health():
        ready = await asyncio.to_thread(upstream_ready)
        return JSONResponse({'ready': ready, 'backend': 'sglang', 'busy': active is not None},
                            status_code=200 if ready else 503)

    @app.get('/api/tools')
    async def tools():
        return {'tools': [], 'meta_tools': []}

    @app.get('/api/personal/profile')
    async def personal():
        return {'available': False, 'reason': 'Organizer unavailable in SGLang voice preview'}

    @app.websocket('/ws')
    async def websocket(browser: WebSocket):
        nonlocal active
        await browser.accept()
        if active is not None:
            await browser.send_json({'type': 'fatal_error', 'code': 'busy'})
            await browser.close(code=1008)
            return
        trace = PreviewTrace.create(trace_dir)
        session = active = PreviewSession(browser, trace)
        if trace is not None:
            trace.event('session_opened')
        tasks = []
        try:
            async with websockets.connect(upstream_socket, proxy=None, open_timeout=10,
                                          max_size=4 * 1024 * 1024) as socket:
                session.upstream = socket
                if not await session.negotiate():
                    session.close_reason = 'upstream_rejected'
                    await session.send_browser({'type': 'fatal_error', 'code': 'busy'})
                    return
                tasks = [asyncio.create_task(session.read_browser()), asyncio.create_task(session.read_upstream())]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
        except WebSocketDisconnect:
            session.close_reason = 'browser_disconnected'
        except asyncio.CancelledError:
            session.close_reason = 'bridge_shutdown'
            raise
        except (OSError, ValueError, KeyError, TimeoutError, websockets.WebSocketException, RuntimeError) as error:
            session.close_reason = 'bridge_error'
            LOGGER.info('SGLang preview session ended with %s', type(error).__name__)
            if trace is not None:
                trace.event('bridge_error', error_type=type(error).__name__)
            with suppress(WebSocketDisconnect, RuntimeError):
                await session.send_browser({'type': 'fatal_error', 'code': 'backend_error',
                                            'error': 'The SGLang voice session ended unexpectedly.'})
        finally:
            session.closed = True
            if session.upload_task is not None:
                tasks.append(session.upload_task)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if trace is not None:
                trace.event('session_closed', reason=session.close_reason)
                trace.close()
            active = None
            with suppress(WebSocketDisconnect, RuntimeError):
                await browser.close()

    @app.post('/api/sessions/{session_id}/audio')
    async def upload(session_id: str, request: Request):
        import numpy as np

        session = active
        if session is None or session.id != session_id or not session.upload_mode or not session.first_samples:
            raise HTTPException(404, 'No active file session')
        if not secrets.compare_digest(request.headers.get('x-venus-session-token', ''), session.token):
            raise HTTPException(403, 'Session token mismatch')
        if session.upload_busy or session.next_sequence:
            raise HTTPException(409, 'An audio file is already active for this session')
        session.upload_busy = True
        try:
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > MAX_BYTES:
                    raise HTTPException(413, 'Maximum 10 MiB')
                raw.extend(chunk)
            wave = await asyncio.to_thread(decode_audio, bytes(raw))
            if session.closed or session is not active:
                raise HTTPException(409, 'Session ended during upload')
            pcm = np.rint(np.clip(wave, -1, 1) * 32767).astype('<i2').tobytes()
            session.upload_task = asyncio.create_task(session.replay_file(pcm))
            return {'accepted': True, 'seconds': len(wave) / INPUT_RATE, 'postroll_seconds': POSTROLL_SECONDS}
        except (ValueError, OSError, RuntimeError):
            raise HTTPException(400, 'Invalid or oversized audio file') from None
        finally:
            if session.upload_task is None:
                session.upload_busy = False

    return PreviewAccess(app, port, tailnet_user, origin)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    parser.add_argument('--upstream', default=DEFAULT_UPSTREAM)
    parser.add_argument('--tailnet-user', default=os.getenv('DUOPRA_TAILNET_USER'))
    parser.add_argument('--origin', default=os.getenv('DUOPRA_PUBLIC_ORIGIN'))
    parser.add_argument('--trace-dir', type=Path, help='Privately save assistant audio and playback events here')
    args = parser.parse_args()
    import uvicorn

    app = create_preview(args.port, args.upstream, tailnet_user=args.tailnet_user, origin=args.origin,
                         trace_dir=args.trace_dir)
    uvicorn.run(app, host='127.0.0.1', port=args.port, access_log=False, proxy_headers=False, ws_max_size=200000)


if __name__ == '__main__':
    main()
