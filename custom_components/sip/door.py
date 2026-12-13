"""Apriporta: logica condivisa dal pulsante, dall'azione e dalla card.

Prima prova il comando BPT ``OPEN_DOOR`` (un SIP MESSAGE, senza chiamare) e
aspetta la risposta del videocitofono. Se il comando non viene accettato e un
codice DTMF di ripiego e' configurato, esegue il vecchio metodo: risponde o
chiama il posto esterno, manda il codice e riaggancia.
"""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import (
    CONF_DOOR_DST_ADDR,
    CONF_DOOR_DTMF,
    CONF_DOOR_METHOD,
    CONF_DOOR_SRC_ADDR,
    CONF_DOOR_TARGET,
    DEFAULT_DOOR_DST_ADDR,
    DEFAULT_DOOR_DTMF,
    DEFAULT_DOOR_METHOD,
    DEFAULT_DOOR_SRC_ADDR,
    DEFAULT_DOOR_TARGET,
)
from .sip_client.sip_client import SipClient, SipState

# Attesa massima perche' la chiamata di ripiego sia in conversazione.
_WAIT_IN_CALL_SECONDS = 15.0
# Attesa dopo il codice DTMF prima di riagganciare (il videocitofono deve riceverlo).
_DTMF_HANGUP_DELAY = 1.5
# Attesa della risposta al comando OPEN_DOOR.
_MESSAGE_TIMEOUT = 12.0


async def async_send_open_door(
    hass: HomeAssistant, data: dict[str, Any], src: str, dst: str, target: str
) -> tuple[bool, int]:
    """Invia il comando OPEN_DOOR e aspetta la risposta. Torna (ok, codice SIP)."""
    client: SipClient = data["client"]
    future: asyncio.Future = hass.loop.create_future()

    def _done(ok: bool, code: int, fut: asyncio.Future = future) -> None:
        if not fut.done():
            fut.set_result((ok, code))

    client.open_door(src, dst, target, on_result=_done)
    try:
        return await asyncio.wait_for(future, timeout=_MESSAGE_TIMEOUT)
    except asyncio.TimeoutError:
        return (False, 0)


async def _wait_in_call(data: dict[str, Any]) -> bool:
    """Aspetta che la linea sia in conversazione."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _WAIT_IN_CALL_SECONDS
    while loop.time() < deadline:
        if data.get("state") == SipState.IN_CALL:
            return True
        await asyncio.sleep(0.2)
    return data.get("state") == SipState.IN_CALL


async def _door_dtmf(data: dict[str, Any], code: str, target: str) -> None:
    """Apre la porta col vecchio metodo: chiamata, codice DTMF, chiusura."""
    client: SipClient = data["client"]
    state = data.get("state")
    if state == SipState.IN_CALL:
        # Gia' in conversazione: basta il codice, non si chiude la chiamata.
        client.send_dtmf(code)
        return
    if state == SipState.INCOMING:
        client.answer()
    else:
        if not target:
            raise HomeAssistantError("open_door: no number to call the intercom")
        client.call(target)
    if not await _wait_in_call(data):
        client.hangup()
        raise HomeAssistantError("open_door: the intercom did not answer")
    client.send_dtmf(code)
    await asyncio.sleep(_DTMF_HANGUP_DELAY)
    client.hangup()


def _opt(entry: ConfigEntry | None, key: str, default: str) -> str:
    if entry is None:
        return default
    value = entry.options.get(key, default)
    return default if value is None else str(value)


async def async_open_door(
    hass: HomeAssistant,
    entry_id: str,
    data: dict[str, Any],
    overrides: dict[str, str] | None = None,
) -> None:
    """Apre la porta col metodo configurato (OPEN_DOOR, poi ripiego DTMF).

    Solleva HomeAssistantError se la porta non viene aperta, cosi' l'azione e il
    pulsante segnalano l'esito reale.
    """
    entry = hass.config_entries.async_get_entry(entry_id)
    ov = overrides or {}
    method = ov.get("method") or _opt(entry, CONF_DOOR_METHOD, DEFAULT_DOOR_METHOD)
    src = ov.get("src_addr") or _opt(entry, CONF_DOOR_SRC_ADDR, DEFAULT_DOOR_SRC_ADDR)
    dst = ov.get("dst_addr") or _opt(entry, CONF_DOOR_DST_ADDR, DEFAULT_DOOR_DST_ADDR)
    target = ov.get("target") or _opt(entry, CONF_DOOR_TARGET, DEFAULT_DOOR_TARGET)
    code = ov.get("dtmf") or _opt(entry, CONF_DOOR_DTMF, DEFAULT_DOOR_DTMF)

    if method != "dtmf":
        if not target:
            raise HomeAssistantError(
                "open_door: no outdoor station SIP user configured"
            )
        ok, sip_code = await async_send_open_door(hass, data, src, dst, target)
        if ok:
            return
        if not code:
            raise HomeAssistantError(
                f"open_door: refused by the intercom (SIP {sip_code})"
                if sip_code
                else "open_door: no reply from the intercom"
            )
        # Non accettato: si ripiega sul metodo con la chiamata e il DTMF.

    if not code:
        raise HomeAssistantError("open_door: no DTMF code configured")
    await _door_dtmf(data, code, target)
