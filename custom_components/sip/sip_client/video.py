"""Ricezione del video RTP (H.264) di una chiamata SIP.

Il videocitofono manda il video in un flusso RTP separato dall'audio.  Qui si
apre la porta UDP, si ricompongono i pacchetti H.264 in "fotogrammi" completi
(formato Annex B) e li si consegna a chi li ha richiesti (per esempio il ponte
WebRTC).  Nessuna libreria esterna: la decodifica la fa chi riceve.

Gli ultimi fotogrammi, a partire dall'ultimo fotogramma "completo" (IDR), restano
in memoria: chi si collega a chiamata gia' avviata riparte subito da li' senza
dover aspettare il prossimo fotogramma completo.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import socket
import time

_LOGGER = logging.getLogger(__name__)

# Tipo di payload dichiarato nelle nostre offerte SDP (lo stesso del videocitofono).
DEFAULT_VIDEO_PT = 103
_START_CODE = b"\x00\x00\x00\x01"
# Massimo di video tenuto in memoria per ripartire da un fotogramma completo.
_MAX_GOP_BYTES = 6 * 1024 * 1024
_RTP_HEADER = 12
_KEYFRAME_RETRY_SECONDS = 2.0

# Chi riceve il video: (fotogramma Annex B, istante RTP a 90 kHz, e' un IDR).
VideoSink = Callable[[bytes, int, bool], None]


def nal_types(access_unit: bytes) -> list[int]:
    """Tipi di NAL presenti in un fotogramma Annex B."""
    return [nal[0] & 0x1F for nal in access_unit.split(_START_CODE)[1:] if nal]


class H264Depacketizer:
    """Ricompone i NAL H.264 dai payload RTP (RFC 6184: singolo, STAP-A, FU-A)."""

    def __init__(self) -> None:
        self._fragment = bytearray()
        self._fragmenting = False

    def reset(self) -> None:
        self._fragment = bytearray()
        self._fragmenting = False

    def push(self, payload: bytes) -> bytes:
        """Restituisce i NAL completi (con start code) contenuti nel payload."""
        if not payload:
            return b""
        kind = payload[0] & 0x1F
        if 1 <= kind <= 23:
            return _START_CODE + payload
        if kind == 24:  # STAP-A: piu' NAL in un pacchetto
            out = bytearray()
            pos = 1
            while pos + 2 <= len(payload):
                size = int.from_bytes(payload[pos : pos + 2], "big")
                pos += 2
                if size == 0 or pos + size > len(payload):
                    break
                out += _START_CODE + payload[pos : pos + size]
                pos += size
            return bytes(out)
        if kind == 28 and len(payload) >= 2:  # FU-A: NAL spezzato in piu' pacchetti
            header = payload[1]
            if header & 0x80:
                nal_header = (payload[0] & 0xE0) | (header & 0x1F)
                self._fragment = bytearray(_START_CODE + bytes([nal_header]))
                self._fragment += payload[2:]
                self._fragmenting = True
            elif self._fragmenting:
                self._fragment += payload[2:]
            else:
                return b""
            if header & 0x40 and self._fragmenting:
                data = bytes(self._fragment)
                self.reset()
                return data
        return b""


class VideoRtpReceiver:
    """Porta UDP che riceve il video RTP della chiamata corrente."""

    def __init__(self, preferred_port: int) -> None:
        self._preferred_port = preferred_port
        self._sock: socket.socket | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.port = 0
        self.session = -1
        self.payload_type = DEFAULT_VIDEO_PT
        self.on_keyframe_needed: Callable[[], None] | None = None
        self._sinks: list[VideoSink] = []
        self._timer: asyncio.TimerHandle | None = None
        self.rx_packets = 0
        self.rx_frames = 0
        self._reset_stream()

    # -- ciclo di vita -------------------------------------------------
    def open(self, session: int) -> int:
        """Apre la porta (se serve) e la lega alla chiamata ``session``."""
        if self._sock is not None and self.session == session:
            return self.port
        # Chi si e' gia' collegato (per esempio una registrazione avviata mentre
        # squilla) resta collegato quando la porta si apre.
        sinks = list(self._sinks)
        self.close()
        self._sinks = sinks
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        try:
            sock.bind(("0.0.0.0", self._preferred_port))
        except OSError:
            try:
                sock.bind(("0.0.0.0", 0))
            except OSError:
                sock.close()
                _LOGGER.warning("Video RTP port unavailable; call will have no video")
                return 0
        self._loop = asyncio.get_running_loop()
        self._loop.add_reader(sock.fileno(), self._on_readable)
        self._sock = sock
        self.port = sock.getsockname()[1]
        self.session = session
        self.rx_packets = 0
        self.rx_frames = 0
        self._reset_stream()
        _LOGGER.debug("Video RTP listening on port %s", self.port)
        return self.port

    def close(self, session: int | None = None) -> None:
        """Chiude la porta; con ``session`` solo se e' ancora quella chiamata."""
        if session is not None and session != self.session:
            return
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._sock is not None:
            try:
                if self._loop is not None:
                    self._loop.remove_reader(self._sock.fileno())
            except (OSError, ValueError):
                pass
            self._sock.close()
        self._sock = None
        self.port = 0
        self.session = -1
        self._sinks.clear()
        self._reset_stream()

    # -- chi riceve il video -------------------------------------------
    def add_sink(self, sink: VideoSink) -> None:
        if sink not in self._sinks:
            self._sinks.append(sink)
        # Chi arriva dopo parte dall'ultimo fotogramma completo gia' ricevuto.
        for unit, stamp, key in list(self._gop):
            self._deliver_to(sink, unit, stamp, key)
        if self._waiting_keyframe:
            self._schedule_keyframe_check(immediate=True)

    def remove_sink(self, sink: VideoSink) -> None:
        if sink in self._sinks:
            self._sinks.remove(sink)

    @property
    def has_sinks(self) -> bool:
        return bool(self._sinks)

    # -- ricezione -----------------------------------------------------
    def _reset_stream(self) -> None:
        self._depack = H264Depacketizer()
        self._unit = bytearray()
        self._stamp: int | None = None
        self._last_seq: int | None = None
        self._broken = False
        self._waiting_keyframe = True
        self._params: dict[int, bytes] = {}
        self._gop: list[tuple[bytes, int, bool]] = []
        self._gop_bytes = 0
        self._last_request = 0.0

    def _on_readable(self) -> None:
        sock = self._sock
        if sock is None:
            return
        for _ in range(512):
            try:
                data = sock.recv(2048)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            try:
                self._on_packet(data)
            except Exception:  # noqa: BLE001 - un pacchetto strano non ferma nulla
                _LOGGER.debug("Bad video RTP packet ignored", exc_info=True)

    def _on_packet(self, data: bytes) -> None:
        if len(data) < _RTP_HEADER or data[0] >> 6 != 2:
            return
        if (data[1] & 0x7F) != self.payload_type:
            return
        self.rx_packets += 1
        csrc = data[0] & 0x0F
        offset = _RTP_HEADER + 4 * csrc
        if data[0] & 0x10:  # estensione dell'intestazione
            if len(data) < offset + 4:
                return
            offset += 4 + 4 * int.from_bytes(data[offset + 2 : offset + 4], "big")
        end = len(data) - data[-1] if data[0] & 0x20 else len(data)
        if offset >= end:
            return
        seq = int.from_bytes(data[2:4], "big")
        stamp = int.from_bytes(data[4:8], "big")
        marker = bool(data[1] & 0x80)

        if self._stamp is not None and stamp != self._stamp:
            self._finish_unit()  # fotogramma senza marker finale
        self._stamp = stamp
        if self._last_seq is not None and seq != (self._last_seq + 1) & 0xFFFF:
            self._depack.reset()
            self._broken = True  # pacchetto perso: questo fotogramma e' inutilizzabile
        self._last_seq = seq
        self._unit += self._depack.push(data[offset:end])
        if marker:
            self._finish_unit()

    def _finish_unit(self) -> None:
        unit = bytes(self._unit)
        stamp = self._stamp or 0
        broken = self._broken
        self._unit = bytearray()
        self._broken = False
        self._stamp = None
        if not unit:
            return
        if broken:
            self._lose_sync()
            return
        types = nal_types(unit)
        for nal in unit.split(_START_CODE)[1:]:
            if nal and (nal[0] & 0x1F) in (7, 8):
                self._params[nal[0] & 0x1F] = nal
        key = 5 in types
        if key:
            if 7 not in types and 7 in self._params:
                unit = _START_CODE + self._params[7] + unit
            if 8 not in types and 8 in self._params:
                unit = _START_CODE + self._params[8] + unit
            self._gop = []
            self._gop_bytes = 0
            self._waiting_keyframe = False
        elif self._waiting_keyframe:
            return  # senza un fotogramma completo il resto non si decodifica
        self.rx_frames += 1
        self._gop.append((unit, stamp, key))
        self._gop_bytes += len(unit)
        if self._gop_bytes > _MAX_GOP_BYTES:
            self._lose_sync()
            return
        for sink in list(self._sinks):
            self._deliver_to(sink, unit, stamp, key)

    def _lose_sync(self) -> None:
        self._waiting_keyframe = True
        self._gop = []
        self._gop_bytes = 0
        self._schedule_keyframe_check(immediate=True)

    @staticmethod
    def _deliver_to(sink: VideoSink, unit: bytes, stamp: int, key: bool) -> None:
        try:
            sink(unit, stamp, key)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Video sink failed")

    # -- richiesta di un fotogramma completo ---------------------------
    def _schedule_keyframe_check(self, immediate: bool = False) -> None:
        if self._loop is None or self._timer is not None or not self._sinks:
            return
        self._timer = self._loop.call_later(
            0.0 if immediate else _KEYFRAME_RETRY_SECONDS, self._keyframe_check
        )

    def _keyframe_check(self) -> None:
        self._timer = None
        if self._sock is None or not self._sinks or not self._waiting_keyframe:
            return
        now = time.monotonic()
        if (
            self.on_keyframe_needed is not None
            and now - self._last_request >= _KEYFRAME_RETRY_SECONDS
        ):
            self._last_request = now
            try:
                self.on_keyframe_needed()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Keyframe request failed", exc_info=True)
        self._schedule_keyframe_check()
