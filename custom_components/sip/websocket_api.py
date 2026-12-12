"""API WebSocket e card per parlare con la chiamata SIP dal browser.

Audio e video viaggiano dentro il WebSocket di Home Assistant (nessun WebRTC),
quindi funzionano anche attraverso un tunnel o un proxy.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN, LOGGER
from .stream_bridge import VIDEO_MODES, SipStreamBridge

CARD_URL = f"/{DOMAIN}_static/sip-webrtc-card.js"
_REGISTERED_KEY = f"{DOMAIN}_webrtc_registered"
_BRIDGE_KEY = "stream_bridge"
# Anteprime video mentre squilla: una per collegamento (browser o app).
_PREVIEW_KEY = "stream_previews"
_CALL_POLL_INTERVAL = 0.25


async def async_register_webrtc(hass: HomeAssistant) -> None:
    """Registra i comandi WebSocket e la card (una sola volta)."""
    if hass.data.get(_REGISTERED_KEY):
        return
    hass.data[_REGISTERED_KEY] = True
    websocket_api.async_register_command(hass, ws_stream)
    websocket_api.async_register_command(hass, ws_stream_audio)
    websocket_api.async_register_command(hass, ws_stream_video)
    websocket_api.async_register_command(hass, ws_stream_close)

    if getattr(hass, "http", None) is None:
        return
    try:
        from homeassistant.components.frontend import add_extra_js_url
        from homeassistant.components.http import StaticPathConfig

        card = Path(__file__).parent / "frontend" / "sip-webrtc-card.js"
        await hass.http.async_register_static_paths(
            [StaticPathConfig(CARD_URL, str(card), cache_headers=False)]
        )
        add_extra_js_url(hass, CARD_URL)
    except Exception:  # noqa: BLE001 - la card e' opzionale
        LOGGER.warning("Could not register the SIP WebRTC card", exc_info=True)


def _get_entry_data(
    hass: HomeAssistant, entry_id: str
) -> tuple[Any, dict[str, Any]] | None:
    entry = hass.config_entries.async_get_entry(entry_id)
    if (
        entry is None
        or entry.domain != DOMAIN
        or entry.state is not ConfigEntryState.LOADED
    ):
        return None
    return entry, entry.runtime_data


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "sip/stream",
        vol.Required("entry_id"): str,
        vol.Optional("video", default=True): bool,
        vol.Optional("video_mode", default="jpeg"): vol.In(VIDEO_MODES),
        vol.Optional("fps", default=5): vol.All(
            vol.Coerce(float), vol.Range(min=1, max=25)
        ),
        vol.Optional("wait_for_call", default=30): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=120)
        ),
        vol.Optional("preview", default=False): bool,
    }
)
@websocket_api.async_response
async def ws_stream(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Collega il browser alla chiamata SIP: da qui arrivano audio e video."""
    found = _get_entry_data(hass, msg["entry_id"])
    if found is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "SIP entry not found")
        return
    _, data = found
    client = data.get("client")
    if client is None:
        connection.send_error(msg["id"], "not_ready", "SIP client is not running")
        return

    preview = msg["preview"]

    def _ready() -> bool:
        if preview:
            return bool(getattr(client, "early_media_active", False))
        return bool(client.in_call)

    # Aspetta che la chiamata (appena avviata) venga stabilita, o per
    # l'anteprima che arrivi il video mentre squilla.
    deadline = time.monotonic() + msg["wait_for_call"]
    while not _ready() and time.monotonic() < deadline:
        await asyncio.sleep(_CALL_POLL_INTERVAL)
    if not _ready():
        if preview:
            connection.send_error(msg["id"], "no_preview", "No video preview")
        else:
            connection.send_error(msg["id"], "not_in_call", "No active SIP call")
        return

    previews: dict[int, SipStreamBridge] = data.setdefault(_PREVIEW_KEY, {})
    conn_key = id(connection)
    if preview:
        old = previews.pop(conn_key, None)
    else:
        old = data.pop(_BRIDGE_KEY, None)
    if old is not None:
        await old.async_close()

    msg_id = msg["id"]

    @callback
    def _send(payload: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg_id, payload))

    @callback
    def _forget(closed: Any) -> None:
        if preview:
            if previews.get(conn_key) is closed:
                previews.pop(conn_key, None)
        elif data.get(_BRIDGE_KEY) is closed:
            data.pop(_BRIDGE_KEY, None)

    bridge = SipStreamBridge(
        client,
        _send,
        video=msg["video"],
        fps=msg["fps"],
        video_mode=msg["video_mode"],
        on_closed=_forget,
        preview=preview,
    )
    try:
        bridge.start()
    except Exception as err:  # noqa: BLE001
        LOGGER.exception("Stream start failed")
        await bridge.async_close()
        connection.send_error(msg_id, "stream_failed", str(err))
        return

    if preview:
        previews[conn_key] = bridge
    else:
        data[_BRIDGE_KEY] = bridge

    @callback
    def _cancel() -> None:
        # Il browser si e' scollegato (scheda chiusa o fine sessione).
        hass.async_create_task(bridge.async_close())

    connection.subscriptions[msg_id] = _cancel
    connection.send_result(msg_id)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "sip/stream_audio",
        vol.Required("entry_id"): str,
        vol.Required("audio"): str,
    }
)
@callback
def ws_stream_audio(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Microfono del browser (blocchi audio): nessuna risposta, per non appesantire."""
    found = _get_entry_data(hass, msg["entry_id"])
    if found is None:
        return
    bridge = found[1].get(_BRIDGE_KEY)
    if bridge is not None:
        bridge.on_mic(msg["audio"])


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "sip/stream_video",
        vol.Required("entry_id"): str,
        vol.Optional("mode"): vol.In(VIDEO_MODES),
        vol.Optional("keyframe", default=False): bool,
        vol.Optional("preview", default=False): bool,
    }
)
@callback
def ws_stream_video(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Il browser cambia il modo del video o chiede un fotogramma completo (nessuna risposta)."""
    found = _get_entry_data(hass, msg["entry_id"])
    if found is None:
        return
    if msg["preview"]:
        bridge = found[1].get(_PREVIEW_KEY, {}).get(id(connection))
    else:
        bridge = found[1].get(_BRIDGE_KEY)
    if bridge is None:
        return
    if "mode" in msg:
        bridge.set_video_mode(msg["mode"])
    if msg["keyframe"]:
        bridge.request_keyframe()


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "sip/stream_close", vol.Required("entry_id"): str}
)
@websocket_api.async_response
async def ws_stream_close(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Chiude la sessione audio/video (non la chiamata SIP)."""
    found = _get_entry_data(hass, msg["entry_id"])
    if found is not None:
        bridge = found[1].pop(_BRIDGE_KEY, None)
        if bridge is not None:
            await bridge.async_close()
    connection.send_result(msg["id"], {})
