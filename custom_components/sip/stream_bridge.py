"""Ponte browser <-> chiamata SIP tramite il WebSocket di Home Assistant.

Niente WebRTC: audio e video viaggiano come messaggi dentro la stessa
connessione che Home Assistant usa gia' per la pagina, quindi passano anche da
un tunnel o da un proxy (come le immagini delle telecamere).

Audio: il videocitofono manda PCM a 16 bit (stessa frequenza del codec SIP);
qui viene diviso in blocchi da 40 ms e inviato al browser.  Il microfono del
browser arriva nello stesso formato e va direttamente nel flusso RTP.

Video (il browser non invia video), in due modi:
* ``h264``: il video H.264 della chiamata e' inoltrato cosi' com'e', senza
  decodificarlo; lo decodifica il browser.  Fluido, leggero, nessun lavoro per
  Home Assistant e nessuna libreria in piu'.
* ``jpeg``: il video e' decodificato qui e rimandato come immagini JPEG
  (``fps`` al secondo).  Serve ``av`` (PyAV).  E' il ripiego per i browser che
  non sanno decodificare H.264.
Se manca ``av`` l'audio e il video ``h264`` funzionano lo stesso.

Anteprima (``preview``): mentre la chiamata squilla, prima di rispondere, la
sessione manda solo il video (niente audio, microfono ignorato) e si chiude da
sola quando la chiamata smette di squillare (risposta, rifiuto o fine).
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from fractions import Fraction
import logging
import time
from typing import Any

try:
    import av
except ImportError:  # il video e' facoltativo
    av = None

from .sip_client.audio import AudioSink

_LOGGER = logging.getLogger(__name__)

# Audio: blocchi da 40 ms (25 messaggi al secondo per verso).
_AUDIO_BLOCKS_PER_SECOND = 25
# Massimo microfono accettato in un messaggio (circa 0,5 s a 16 kHz).
_MAX_MIC_BYTES = 16384
_WATCH_INTERVAL = 0.5
# Video: fotogrammi in attesa di decodifica, larghezza massima e immagini al secondo.
_VIDEO_QUEUE = 400
_VIDEO_MAX_WIDTH = 640
_VIDEO_FPS = 5.0
VIDEO_MODES = ("h264", "jpeg")
_KEYFRAME_REQUEST_INTERVAL = 1.0


def _split_nals(access_unit: bytes) -> list[bytes]:
    """Divide un fotogramma H.264 Annex B (start code da 3 o 4 byte) nei suoi NAL."""
    nals: list[bytes] = []
    start = access_unit.find(b"\x00\x00\x01")
    while start >= 0:
        begin = start + 3
        nxt = access_unit.find(b"\x00\x00\x01", begin)
        nal = access_unit[begin : nxt if nxt >= 0 else len(access_unit)].rstrip(b"\x00")
        if nal:
            nals.append(nal)
        start = nxt
    return nals


def _avcc(sps: bytes, pps: bytes) -> bytes:
    """Descrizione del flusso (avcC) con un SPS e un PPS, come la vuole il decodificatore del browser."""
    return (
        bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1])
        + len(sps).to_bytes(2, "big")
        + sps
        + bytes([1])
        + len(pps).to_bytes(2, "big")
        + pps
    )


class _H264Decoder:
    """Decodifica fotogrammi H.264 (Annex B) in fotogrammi video."""

    def __init__(self) -> None:
        self._ctx: Any = None

    def decode(self, units: list[bytes]) -> Any:
        """Decodifica in ordine e restituisce solo l'ultimo fotogramma."""
        last = None
        for unit in units:
            if self._ctx is None:
                self._ctx = av.CodecContext.create("h264", "r")
            try:
                for frame in self._ctx.decode(av.Packet(unit)):
                    last = frame
            except Exception:  # noqa: BLE001 - flusso rovinato: si riparte pulito
                _LOGGER.debug("H.264 decode error", exc_info=True)
                self._ctx = None
        return last


class _JpegEncoder:
    """Trasforma un fotogramma video in un'immagine JPEG."""

    def __init__(self) -> None:
        self._ctx: Any = None
        self._size: tuple[int, int] | None = None
        self._count = 0

    def encode(self, frame: Any) -> bytes | None:
        width, height = frame.width, frame.height
        if width > _VIDEO_MAX_WIDTH:
            height = height * _VIDEO_MAX_WIDTH // width
            width = _VIDEO_MAX_WIDTH
        width -= width % 2
        height -= height % 2
        if width <= 0 or height <= 0:
            return None
        if self._ctx is None or self._size != (width, height):
            ctx = av.CodecContext.create("mjpeg", "w")
            ctx.width = width
            ctx.height = height
            ctx.pix_fmt = "yuvj420p"
            ctx.time_base = Fraction(1, 25)
            ctx.qmin = 5
            ctx.qmax = 10
            self._ctx = ctx
            self._size = (width, height)
        out = frame.reformat(width=width, height=height, format="yuvj420p")
        out.pts = self._count
        out.time_base = Fraction(1, 25)
        self._count += 1
        return b"".join(bytes(packet) for packet in self._ctx.encode(out)) or None


class _VideoPipeline:
    """Decodifica H.264 e, se richiesto, produce l'immagine JPEG (gira in un thread)."""

    def __init__(self) -> None:
        self._decoder = _H264Decoder()
        self._encoder = _JpegEncoder()

    def process(self, units: list[bytes], want_jpeg: bool) -> tuple[bytes | None, int, int]:
        frame = self._decoder.decode(units)
        if frame is None or not want_jpeg:
            return None, 0, 0
        return self._encoder.encode(frame), frame.width, frame.height


class _BridgeSink(AudioSink):
    """Riceve il PCM dal flusso RTP della chiamata e lo passa al ponte."""

    def __init__(self, bridge: SipStreamBridge) -> None:
        self._bridge = bridge

    def write(self, pcm_le: bytes) -> None:
        self._bridge.on_sip_audio(pcm_le)


class SipStreamBridge:
    """Una sessione del browser collegata alla chiamata SIP attiva."""

    def __init__(
        self,
        client: Any,
        send: Callable[[dict[str, Any]], None],
        *,
        video: bool = True,
        fps: float = _VIDEO_FPS,
        video_mode: str = "jpeg",
        on_closed: Callable[[SipStreamBridge], None] | None = None,
        preview: bool = False,
    ) -> None:
        self._client = client
        self.preview = preview
        self._send = send
        self._on_closed = on_closed
        self._want_video = video
        self._interval = 1.0 / max(fps, 1.0)
        self._mode = video_mode if video_mode in VIDEO_MODES else "jpeg"
        self._video_on = False
        self._sps: bytes | None = None
        self._pps: bytes | None = None
        self._sent_key = False
        self._last_key_request = 0.0
        self._sink = _BridgeSink(self)
        self._out = bytearray()
        self._pipeline: _VideoPipeline | None = None
        self._vqueue: asyncio.Queue[bytes] = asyncio.Queue(_VIDEO_QUEUE)
        self._need_key = True
        self._last_jpeg = 0.0
        self._video_frames = 0
        self._tasks: set[asyncio.Task] = set()
        self._closed = False
        self.muted = False

    # -- API pubblica ----------------------------------------------------
    def start(self) -> None:
        """Avvia la sessione: comunica al browser la frequenza audio e inizia a inviare."""
        with_video = (
            self._want_video
            and hasattr(self._client, "add_video_sink")
            and (self._mode == "h264" or av is not None)
        )
        self._send(
            {
                "s": {
                    "rate": int(self._client.codec.sample_rate),
                    "video": with_video,
                    "vm": self._mode,
                    "preview": self.preview,
                }
            }
        )
        if not self.preview:
            self._client.add_sink(self._sink)
        if with_video:
            if self._mode == "jpeg":
                self._ensure_jpeg()
            self._video_on = True
            self._client.add_video_sink(self._on_sip_video)
        self._spawn(self._watch_call())

    def set_video_mode(self, mode: str) -> None:
        """Cambia il modo del video (per esempio passa ai JPEG se il browser non decodifica H.264)."""
        if not self._video_on or self._closed or mode == self._mode or mode not in VIDEO_MODES:
            return
        if mode == "jpeg" and not self._ensure_jpeg():
            return
        self._mode = mode
        self._sent_key = False
        self._need_key = True
        self.request_keyframe()

    def request_keyframe(self) -> None:
        """Chiede al videocitofono un fotogramma completo (al massimo uno al secondo)."""
        now = time.monotonic()
        if self._closed or now - self._last_key_request < _KEYFRAME_REQUEST_INTERVAL:
            return
        self._last_key_request = now
        self._client.request_keyframe()

    async def async_close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self.preview:
            self._client.remove_sink(self._sink)
        if self._video_on:
            self._client.remove_video_sink(self._on_sip_video)
        current = asyncio.current_task()
        for task in list(self._tasks):
            if task is not current:
                task.cancel()
        try:
            self._send({"e": "end"})
        except Exception:  # noqa: BLE001 - il browser potrebbe essere gia' sparito
            _LOGGER.debug("Could not send end of stream", exc_info=True)
        if self._on_closed is not None:
            self._on_closed(self)

    def on_sip_audio(self, pcm_le: bytes) -> None:
        """Audio dal videocitofono verso il browser (chiamato dal ricevitore RTP)."""
        if self._closed:
            return
        self._out.extend(pcm_le)
        block = int(self._client.codec.sample_rate) // _AUDIO_BLOCKS_PER_SECOND * 2
        while len(self._out) >= block:
            chunk = bytes(self._out[:block])
            del self._out[:block]
            self._send({"a": base64.b64encode(chunk).decode("ascii")})

    def on_mic(self, data: str) -> None:
        """Microfono del browser verso il videocitofono (PCM 16 bit, base64)."""
        if self._closed or self.preview or self.muted or not self._client.in_call:
            return
        try:
            pcm = base64.b64decode(data, validate=True)
        except ValueError:
            return
        pcm = pcm[: min(len(pcm), _MAX_MIC_BYTES) // 2 * 2]
        if pcm:
            self._client.rtp.push_tx_audio(pcm)

    def _on_sip_video(self, unit: bytes, _stamp: int, keyframe: bool) -> None:
        """Fotogramma H.264 dal videocitofono (chiamato dal ricevitore video)."""
        if self._closed:
            return
        if self._need_key and not keyframe:
            return  # si riparte solo da un fotogramma completo
        if keyframe:
            self._need_key = False
        if self._mode == "h264":
            self._send_h264(unit, keyframe)
            return
        try:
            self._vqueue.put_nowait(unit)
        except asyncio.QueueFull:
            # Decodifica troppo lenta: si butta tutto e si riparte dal prossimo completo.
            while not self._vqueue.empty():
                self._vqueue.get_nowait()
            self._need_key = True

    def _send_h264(self, unit: bytes, keyframe: bool) -> None:
        """Inoltra il fotogramma H.264 al browser senza decodificarlo (formato avcC)."""
        slices: list[bytes] = []
        for nal in _split_nals(unit):
            kind = nal[0] & 0x1F
            if kind == 7:
                self._sps = nal
            elif kind == 8:
                self._pps = nal
            elif 1 <= kind <= 5:
                slices.append(nal)
        if not slices:
            return
        key = keyframe or any(nal[0] & 0x1F == 5 for nal in slices)
        if key and (self._sps is None or self._pps is None):
            return  # senza SPS/PPS il browser non puo' configurare il decodificatore
        if not key and not self._sent_key:
            return  # si parte sempre da un fotogramma completo
        payload = b"".join(len(nal).to_bytes(4, "big") + nal for nal in slices)
        event: dict[str, Any] = {"h": base64.b64encode(payload).decode("ascii"), "k": int(key)}
        if key and self._sps is not None and self._pps is not None:
            event["c"] = "avc1." + self._sps[1:4].hex()
            event["d"] = base64.b64encode(_avcc(self._sps, self._pps)).decode("ascii")
            self._sent_key = True
        self._send(event)

    def _ensure_jpeg(self) -> bool:
        """Prepara la decodifica in JPEG (serve PyAV). Restituisce False se non e' possibile."""
        if av is None:
            return False
        if self._pipeline is None:
            self._pipeline = _VideoPipeline()
            self._spawn(self._decode_video())
        return True

    # -- compiti interni -------------------------------------------------
    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _decode_video(self) -> None:
        """Decodifica il video in un thread e manda al browser poche immagini al secondo."""
        loop = asyncio.get_running_loop()
        pipeline = self._pipeline
        try:
            while not self._closed and pipeline is not None:
                units = [await self._vqueue.get()]
                while not self._vqueue.empty() and len(units) < _VIDEO_QUEUE:
                    units.append(self._vqueue.get_nowait())
                want = time.monotonic() - self._last_jpeg >= self._interval
                jpeg, width, height = await loop.run_in_executor(
                    None, pipeline.process, units, want
                )
                if not jpeg:
                    continue
                self._last_jpeg = time.monotonic()
                if self._video_frames == 0:
                    _LOGGER.info("SIP video: first frame %dx%d", width, height)
                self._video_frames += 1
                self._send({"v": base64.b64encode(jpeg).decode("ascii")})
        except Exception:  # noqa: BLE001 - un errore video non deve fermare HA
            _LOGGER.exception("Stream video failed")

    def _call_alive(self) -> bool:
        """L'anteprima vive finche' squilla, la sessione normale finche' c'e' la chiamata."""
        if self.preview:
            return bool(getattr(self._client, "early_media_active", False))
        return bool(self._client.in_call)

    async def _watch_call(self) -> None:
        """Chiude la sessione quando la chiamata SIP termina (o smette di squillare)."""
        while not self._closed:
            await asyncio.sleep(_WATCH_INTERVAL)
            if not self._call_alive():
                await self.async_close()
                return
