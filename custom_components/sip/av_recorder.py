"""Registrazione della chiamata in MP4: video H.264 e audio.

Il video del videocitofono arriva gia' compresso in H.264: viene copiato cosi'
com'e' nel file, senza ricomprimerlo (nessun lavoro per la CPU).  L'audio della
chiamata (PCM) viene compresso in AAC, il formato audio che tutti i browser e i
telefoni sanno riprodurre insieme al video MP4.

Tutto il lavoro sul file avviene in un thread separato: le funzioni chiamate dal
flusso RTP (``write`` e ``on_video``) mettono solo i dati in coda, cosi' la
chiamata non rallenta mai.  Serve PyAV (``av``); senza, resta la registrazione
in WAV del solo audio.

Nessun import di Home Assistant.
"""

from __future__ import annotations

import asyncio
from fractions import Fraction
import logging
import os
import queue
import threading
import time
from typing import Any

try:
    import av
except ImportError:  # la registrazione video e' facoltativa
    av = None

from .sip_client.audio import AudioSink

_LOGGER = logging.getLogger(__name__)

VIDEO_CLOCK = 90000
# Quanto aspettare il primo fotogramma completo prima di registrare solo l'audio.
_VIDEO_WAIT_SECONDS = 4.0
_QUEUE_MAX_ITEMS = 4000
_CLOSE_TIMEOUT_SECONDS = 15.0
_STOP = object()


def av_available() -> bool:
    """True se PyAV e' installato (serve per registrare in MP4)."""
    return av is not None


def _frame_size(unit: bytes) -> tuple[int, int]:
    """Larghezza e altezza del video, decodificando un fotogramma completo."""
    try:
        ctx = av.CodecContext.create("h264", "r")
        for frame in ctx.decode(av.Packet(unit)):
            return frame.width, frame.height
        for frame in ctx.decode(None):
            return frame.width, frame.height
    except Exception:  # noqa: BLE001 - la dimensione e' solo un'informazione in piu'
        _LOGGER.debug("Could not read the video size", exc_info=True)
    return 0, 0


class AvRecorderSink(AudioSink):
    """Registra audio e video della chiamata in un file MP4."""

    def __init__(self, path: str, sample_rate: int = 8000, *, video: bool = True) -> None:
        if av is None:
            raise RuntimeError("PyAV (av) is required to record MP4 files")
        self.path = path
        self._sample_rate = int(sample_rate)
        self._want_video = video
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=_QUEUE_MAX_ITEMS)
        self._closed = False
        self._dropped = False
        self._done = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="sip-mp4-recorder", daemon=True
        )
        self._thread.start()

    # -- chiamate dal flusso della chiamata (event loop) -----------------
    def write(self, pcm_le: bytes) -> None:
        """Audio della chiamata (PCM 16 bit mono)."""
        if not self._closed and pcm_le:
            self._put(("a", pcm_le, time.monotonic()))

    def on_video(self, unit: bytes, stamp: int, keyframe: bool) -> None:
        """Fotogramma H.264 (Annex B) con il suo istante RTP a 90 kHz."""
        if not self._closed and self._want_video and unit:
            self._put(("v", unit, stamp, keyframe, time.monotonic()))

    def _put(self, item: Any) -> None:
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            if not self._dropped:
                self._dropped = True
                _LOGGER.warning("Recording queue full; dropping data (%s)", self.path)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._queue.put_nowait(_STOP)
        except queue.Full:
            # Coda piena: il thread la svuota e vede comunque la chiusura.
            pass

    async def wait_closed(self) -> None:
        """Aspetta che il file MP4 sia completo e chiuso."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _CLOSE_TIMEOUT_SECONDS
        while not self._done.is_set():
            if loop.time() >= deadline:
                _LOGGER.warning("Timed out waiting for MP4 recording (%s)", self.path)
                return
            await asyncio.sleep(0.05)

    # -- thread di scrittura ---------------------------------------------
    def _next(self, timeout: float) -> Any:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            if self._closed:
                return _STOP
            return None

    def _run(self) -> None:
        writer: _Mp4Writer | None = None
        pending: list[Any] = []
        first_time: float | None = None
        try:
            # Fase 1: si aspetta il primo fotogramma completo (al massimo pochi
            # secondi) tenendo da parte l'audio, perche' nel file MP4 tutti i
            # flussi vanno dichiarati prima di scrivere il primo dato.
            while writer is None:
                item = self._next(0.1)
                if item is _STOP:
                    break
                if item is not None:
                    if first_time is None:
                        first_time = item[-1]
                    pending.append(item)
                    if item[0] == "v" and item[3]:
                        writer = self._open(first_time, item)
                        break
                if (
                    first_time is not None
                    and (not self._want_video or time.monotonic() - first_time >= _VIDEO_WAIT_SECONDS)
                ):
                    writer = self._open(first_time, None)
            if writer is None:
                return  # nessun dato: nessun file
            for item in pending:
                writer.add(item)
            pending.clear()
            # Fase 2: si scrive tutto quello che arriva fino alla chiusura.
            while True:
                item = self._next(0.1)
                if item is _STOP:
                    break
                if item is not None:
                    writer.add(item)
        except Exception:  # noqa: BLE001 - un errore non deve fermare Home Assistant
            _LOGGER.exception("MP4 recording failed (%s)", self.path)
        finally:
            if writer is not None:
                writer.finish()
            self._done.set()

    def _open(self, first_time: float, key_item: Any) -> _Mp4Writer:
        size = _frame_size(key_item[1]) if key_item is not None else None
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        writer = _Mp4Writer(self.path, self._sample_rate, first_time, size)
        _LOGGER.info(
            "MP4 recording started%s (%s)",
            "" if size else " without video",
            self.path,
        )
        return writer


class _Mp4Writer:
    """Scrive i pacchetti nel file (usato solo dal thread di registrazione)."""

    def __init__(
        self,
        path: str,
        sample_rate: int,
        start_time: float,
        video_size: tuple[int, int] | None,
    ) -> None:
        self._start = start_time
        self._rate = sample_rate
        self._out = av.open(path, "w", format="mp4")
        self._video = None
        if video_size is not None:
            width, height = video_size
            if hasattr(self._out, "add_mux_stream"):
                self._video = self._out.add_mux_stream("h264", width=width, height=height)
            else:  # PyAV vecchio: flusso con codec (non usato per comprimere)
                self._video = self._out.add_stream("h264")
                if width and height:
                    self._video.width = width
                    self._video.height = height
            self._video.time_base = Fraction(1, VIDEO_CLOCK)
        self._audio = self._out.add_stream("aac", rate=sample_rate, layout="mono")
        self._audio_samples: int | None = None
        self._video_base: tuple[int, int] | None = None  # (istante RTP, pts)
        self._last_stamp = 0
        self._video_offset = 0
        self._last_pts = -1

    def add(self, item: Any) -> None:
        if item[0] == "a":
            self._add_audio(item[1], item[2])
        elif self._video is not None:
            self._add_video(item[1], item[2], item[3], item[4])

    def _add_audio(self, pcm: bytes, when: float) -> None:
        samples = len(pcm) // 2
        if not samples:
            return
        if self._audio_samples is None:
            # L'audio parte dal momento in cui e' arrivato, rispetto all'inizio.
            self._audio_samples = max(0, round((when - self._start) * self._rate))
        frame = av.AudioFrame(format="s16", layout="mono", samples=samples)
        frame.planes[0].update(pcm[: samples * 2])
        frame.sample_rate = self._rate
        frame.pts = self._audio_samples
        frame.time_base = Fraction(1, self._rate)
        self._audio_samples += samples
        for packet in self._audio.encode(frame):
            self._out.mux(packet)

    def _add_video(self, unit: bytes, stamp: int, key: bool, when: float) -> None:
        if self._video_base is None:
            if not key:
                return
            self._video_base = (stamp, max(0, round((when - self._start) * VIDEO_CLOCK)))
            self._last_stamp = stamp
        base_stamp, base_pts = self._video_base
        # L'istante RTP e' a 32 bit: quando ricomincia da zero si prosegue.
        if stamp < self._last_stamp and self._last_stamp - stamp > 0x80000000:
            self._video_offset += 0x100000000
        self._last_stamp = stamp
        pts = base_pts + (stamp + self._video_offset - base_stamp)
        if pts <= self._last_pts:
            pts = self._last_pts + 1
        self._last_pts = pts
        packet = av.Packet(unit)
        packet.stream = self._video
        packet.pts = packet.dts = pts
        packet.time_base = self._video.time_base
        packet.is_keyframe = key
        self._out.mux(packet)

    def finish(self) -> None:
        try:
            for packet in self._audio.encode(None):
                self._out.mux(packet)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not flush the audio encoder", exc_info=True)
        try:
            self._out.close()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not finish the MP4 file")
