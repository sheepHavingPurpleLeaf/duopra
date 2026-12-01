"""Private, bounded diagnostics for one SGLang preview session."""
import base64
from contextlib import ExitStack, suppress
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from time import monotonic_ns, time_ns
from typing import BinaryIO
import wave


SAMPLE_RATE = 24000
SAMPLE_WIDTH = 2
MAX_AUDIO_SAMPLES = 10 * 60 * SAMPLE_RATE
MAX_EVENT_BYTES = 8 * 1024 * 1024
MAX_SESSIONS = 20
TRUNCATION_LINE_RESERVE = 128
SESSION_DIRECTORY = re.compile(r'session-\d+-[a-z0-9_]{8}')


def open_private(path: Path) -> BinaryIO:
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb')


class PreviewTrace:
    def __init__(self, resources: ExitStack, events: BinaryIO, audio_file: BinaryIO,
                 writer: wave.Wave_write):
        self._resources = resources
        self._events = events
        self._audio_file = audio_file
        self._writer = writer
        self._start_ns = monotonic_ns()
        self._event_bytes = 0
        self._samples = 0
        self._events_done = False
        self._audio_done = False

    @classmethod
    def create(cls, directory: Path | None) -> 'PreviewTrace | None':
        if directory is None:
            return None
        session = None
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            existing = sorted(
                path for path in directory.iterdir()
                if SESSION_DIRECTORY.fullmatch(path.name)
                and not path.is_symlink() and path.is_dir()
            )
            with ExitStack() as resources:
                session = Path(tempfile.mkdtemp(prefix=f'session-{time_ns()}-', dir=directory))
                events = resources.enter_context(open_private(session / 'events.jsonl'))
                audio_file = resources.enter_context(open_private(session / 'assistant.wav'))
                writer = resources.enter_context(wave.open(audio_file, 'wb'))
                writer.setnchannels(1)
                writer.setsampwidth(SAMPLE_WIDTH)
                writer.setframerate(SAMPLE_RATE)
                writer.writeframes(b'')
                audio_file.flush()
                for old in existing[:max(0, len(existing) - MAX_SESSIONS + 1)]:
                    shutil.rmtree(old)
                return cls(resources.pop_all(), events, audio_file, writer)
        except (OSError, ValueError, wave.Error):
            if session is not None:
                shutil.rmtree(session, ignore_errors=True)
            return None

    def _line(self, kind: str, fields: dict) -> bytes:
        elapsed_ms = (monotonic_ns() - self._start_ns) / 1_000_000
        entry = {**fields, 'event': kind, 't_ms': round(elapsed_ms, 3)}
        return (json.dumps(entry, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
                + '\n').encode('utf-8')

    def event(self, kind: str, **fields) -> None:
        """Record explicit timing and status metadata from the bridge."""
        if self._events_done:
            return
        try:
            line = self._line(kind, fields)
        except (TypeError, ValueError, RecursionError):
            return
        if self._event_bytes + len(line) > MAX_EVENT_BYTES - TRUNCATION_LINE_RESERVE:
            self._events_done = True
            line = self._line('trace.truncated', {'stream': 'events'})
        if self._event_bytes + len(line) > MAX_EVENT_BYTES:
            return
        try:
            self._events.write(line)
            self._events.flush()
            self._event_bytes += len(line)
        except (OSError, ValueError):
            self._events_done = True

    def audio(self, encoded_pcm: str) -> tuple[int, int] | None:
        """Append assistant audio and return its sample range in the saved WAV."""
        if self._audio_done:
            return None
        try:
            pcm = base64.b64decode(encoded_pcm, validate=True)
        except (TypeError, ValueError):
            return None
        if not pcm or len(pcm) % SAMPLE_WIDTH:
            return None
        start = self._samples
        end = min(start + len(pcm) // SAMPLE_WIDTH, MAX_AUDIO_SAMPLES)
        size = (end - start) * SAMPLE_WIDTH
        if size:
            try:
                self._writer.writeframes(pcm[:size])
                self._audio_file.flush()
                self._samples = end
            except (OSError, ValueError, wave.Error):
                self._audio_done = True
                return None
        if size < len(pcm):
            self._audio_done = True
            self.event('trace.truncated', stream='assistant_audio')
        return (start, end) if size else None

    def close(self) -> None:
        self._events_done = self._audio_done = True
        with suppress(OSError, ValueError, wave.Error):
            self._resources.close()
