"""The SIP Client integration."""

from __future__ import annotations

import asyncio
import datetime
import time
from typing import Any

import voluptuous as vol

from homeassistant.auth.permissions.const import CAT_ENTITIES, POLICY_CONTROL
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import (
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.service import async_extract_config_entry_ids

from .assist_user import remove_assist_user
from .call_notify import CallNotifier
from .const import (
    CONF_CALLER_ID,
    CONF_DOMAIN,
    CONF_LOCAL_RTP_PORT,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_REGISTER_EXPIRATION,
    CONF_SERVER,
    CONF_USERNAME,
    CONF_OUTBOUND_PROXY,
    CONF_AUTH_USERNAME,
    CONF_MEDIA_TIMEOUT,
    CONF_USE_OBSERVED_ADDRESS,
    DEFAULT_USE_OBSERVED_ADDRESS,
    CONF_MAX_CALL_DURATION,
    CONF_CODEC_PREFERENCE,
    CONF_RECORDING_FORMAT,
    CONF_RECORDING_FOLDER,
    CONF_RECORDING_RETENTION_DAYS,
    DEFAULT_CODEC_PREFERENCE,
    DEFAULT_RECORDING_FORMAT,
    DEFAULT_RECORDING_FOLDER,
    DEFAULT_RECORDING_RETENTION_DAYS,
    DEFAULT_MEDIA_TIMEOUT,
    DEFAULT_MAX_CALL_DURATION,
    DOMAIN,
    EVENT_SIP_CALL_CONNECTED,
    EVENT_SIP_CALL_ENDED,
    EVENT_SIP_DTMF_DIGIT,
    EVENT_SIP_INCOMING_CALL,
    EVENT_SIP_PLAYBACK_DONE,
    EVENT_SIP_REGISTERED,
    EVENT_SIP_RECORDING_STARTED,
    EVENT_SIP_RECORDING_STOPPED,
    EVENT_SIP_STATE_CHANGED,
    LOGGER,
)
from .door import async_open_door as async_open_door_full
from .recording import (
    auto_recording_name,
    close_recorder_slot,
    default_recording_dir,
    delete_old_recordings,
    is_video_recording,
    RecordingPathError,
    resolve_recording_path,
    validate_recording_target,
)
from .repairs import (
    is_register_auth_failure,
    register_auth_issue_id,
    should_open_auth_repair,
)
from .sip_client.sip_client import SipCallbacks, SipClient, SipConfig, SipState
from .sip_client.trace import mask_number
from .websocket_api import async_register_webrtc

def _recording_extra_roots(hass: HomeAssistant) -> list[str]:
    """Configured recording roots; pure, no filesystem access."""
    return [*hass.config.allowlist_external_dirs, *hass.config.media_dirs.values()]


def _fire_recording_stopped(hass: HomeAssistant, entry_id: str, data: dict) -> None:
    stop_data = {"sip_account": data["config"].username}
    device_id = _sip_device_id(hass, entry_id)
    if device_id:
        stop_data["device_id"] = device_id
    hass.bus.async_fire(EVENT_SIP_RECORDING_STOPPED, stop_data)
    async_dispatcher_send(
        hass,
        f"{DOMAIN}_event_{entry_id}",
        EVENT_SIP_RECORDING_STOPPED,
        None,
    )


def _detach_recorder(client: SipClient, recorder: Any) -> None:
    """Stop feeding a recorder with the call audio and video."""
    client.remove_sink(recorder)
    on_video = getattr(recorder, "on_video", None)
    if on_video is not None:
        client.remove_video_sink(on_video)


async def async_start_recording(
    hass: HomeAssistant, entry_id: str, data: dict[str, Any], target_file: str
) -> bool:
    """Start recording the call of one account to ``target_file``.

    ``.mp4`` records audio and video, ``.wav`` the audio only. A recording
    already running for the account is closed first. Returns False when the
    file is not allowed or MP4 recording is not available.
    """
    from .av_recorder import AvRecorderSink, av_available
    from .sip_client.audio import WavRecorderSink

    client: SipClient = data["client"]
    base_dir = default_recording_dir(hass.config.media_dirs, hass.config.path())
    # Path policy does blocking filesystem I/O (realpath, isdir, stat).
    try:
        target_file = await hass.async_add_executor_job(
            validate_recording_target,
            str(target_file),
            base_dir,
            hass.config.config_dir,
            _recording_extra_roots(hass),
            list(hass.config.media_dirs.values()),
        )
    except RecordingPathError as err:
        LOGGER.error("%s", err)
        return False

    video = is_video_recording(target_file)
    if video and not av_available():
        LOGGER.error(
            "Recording %s needs PyAV (av) for MP4; use a .wav file for audio only",
            target_file,
        )
        return False

    old = close_recorder_slot(data)
    if old is not None:
        _detach_recorder(client, old)
        await old.wait_closed()
        _fire_recording_stopped(hass, entry_id, data)

    if video:
        # .mp4: audio and the call video (H.264 copied as is).
        recorder = AvRecorderSink(
            target_file,
            sample_rate=client.codec.sample_rate,
            video=client.config.video,
        )
        client.add_sink(recorder)
        client.add_video_sink(recorder.on_video)
    else:
        recorder = WavRecorderSink(target_file, sample_rate=client.codec.sample_rate)
        client.add_sink(recorder)
    data["recorder"] = recorder
    rec_data = {
        "sip_account": data["config"].username,
        "recording_file": target_file,
    }
    device_id = _sip_device_id(hass, entry_id)
    if device_id:
        rec_data["device_id"] = device_id
    hass.bus.async_fire(EVENT_SIP_RECORDING_STARTED, rec_data)
    async_dispatcher_send(
        hass,
        f"{DOMAIN}_event_{entry_id}",
        EVENT_SIP_RECORDING_STARTED,
        {"recording_file": target_file},
    )
    return True


async def async_stop_recording(
    hass: HomeAssistant, entry_id: str, data: dict[str, Any]
) -> None:
    """Stop the recording of one account, if one is running."""
    recorder = close_recorder_slot(data)
    if recorder is None:
        return
    _detach_recorder(data["client"], recorder)
    await recorder.wait_closed()
    _fire_recording_stopped(hass, entry_id, data)


def _auto_recording_folder(hass: HomeAssistant, entry: ConfigEntry) -> str:
    """Folder of the automatic recordings (relative names go under media)."""
    folder = str(
        entry.options.get(CONF_RECORDING_FOLDER) or DEFAULT_RECORDING_FOLDER
    ).strip() or DEFAULT_RECORDING_FOLDER
    base_dir = default_recording_dir(hass.config.media_dirs, hass.config.path())
    return resolve_recording_path(folder, base_dir)


def _sip_device_id(hass: HomeAssistant, entry_id: str) -> str | None:
    """Return the device registry id for a SIP config entry, if created yet."""
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, entry_id), config_entry_id=entry_id
    )
    return device.id if device else None


PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.MEDIA_PLAYER,
    Platform.SWITCH,
    Platform.EVENT,
    Platform.BUTTON,
]

CONTACT_REFRESH_INTERVAL = datetime.timedelta(seconds=5)
RECORDING_CLEANUP_INTERVAL = datetime.timedelta(hours=6)


def load_contacts(hass: HomeAssistant) -> dict[str, Any] | None:
    """Load contacts from the JSON file.

    Returns ``{}`` when the file does not exist and ``None`` when it exists
    but cannot be read or is not a JSON object (e.g. a half-written save),
    so callers can keep the previous cache instead of wiping it.
    """
    import json
    import os

    config_dir = hass.config.path()
    contacts_file = os.path.join(config_dir, "sip_contacts.json")
    if not os.path.exists(contacts_file):
        return {}
    try:
        with open(contacts_file, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as err:  # noqa: BLE001
        LOGGER.debug("Could not read %s: %s", contacts_file, err)
        return None
    if not isinstance(data, dict):
        LOGGER.debug("%s is not a JSON object", contacts_file)
        return None
    return data


def get_contact_info_from_cache(
    contacts: dict[str, Any], number: str
) -> tuple[str, bool]:
    """Look up friendly name and auto-answer settings from cached contacts."""
    info = contacts.get(str(number))
    if isinstance(info, dict):
        return info.get("name", number), info.get("auto_answer", False)
    elif isinstance(info, str):
        return info, False
    return number, False


async def async_refresh_contacts(
    hass: HomeAssistant, runtime_data: dict[str, Any]
) -> None:
    """Reload contacts outside the event loop and replace the shared cache.

    A file that is momentarily unreadable (an editor mid-save, invalid JSON)
    leaves the last good cache in place; only a deleted file empties it.
    """
    contacts = await hass.async_add_executor_job(load_contacts, hass)
    if contacts is None:
        # Warn once per outage; the periodic refresh would otherwise repeat
        # this every few seconds until the file is fixed.
        if not runtime_data.get("contacts_stale"):
            LOGGER.warning(
                "sip_contacts.json could not be parsed; keeping the previous contacts"
            )
            runtime_data["contacts_stale"] = True
        return
    if runtime_data.pop("contacts_stale", False):
        LOGGER.info("sip_contacts.json loaded again")
    runtime_data["contacts"] = contacts


# Service Schemas
SERVICE_DIAL_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Required("number"): cv.string,
        vol.Optional("ring_timeout"): cv.positive_int,
    }
)

SERVICE_HANGUP_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Optional("sip_code"): cv.positive_int,
    }
)

SERVICE_ANSWER_SCHEMA = cv.make_entity_service_schema({})

SERVICE_SEND_DTMF_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Required("digits"): cv.string,
    }
)

SERVICE_OPEN_DOOR_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Optional("src_addr"): cv.string,
        vol.Optional("dst_addr"): cv.string,
        vol.Optional("target"): cv.string,
    }
)



async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up SIP Client from a config entry."""
    config = entry.data
    LOGGER.info(
        "Setting up SIP account %s@%s:%s",
        config[CONF_USERNAME],
        config[CONF_SERVER],
        config.get(CONF_PORT, 5060),
    )
    sip_config = SipConfig(
        server=config[CONF_SERVER],
        port=config.get(CONF_PORT, 5060),
        username=config[CONF_USERNAME],
        password=config[CONF_PASSWORD],
        auth_username=config.get(CONF_AUTH_USERNAME, ""),
        domain=config.get(CONF_DOMAIN, ""),
        caller_id=config.get(CONF_CALLER_ID, ""),
        outbound_proxy=config.get(CONF_OUTBOUND_PROXY, ""),
        register_expiration=config.get(CONF_REGISTER_EXPIRATION, 300),
        local_rtp_port=config.get(CONF_LOCAL_RTP_PORT, 7078),
        media_timeout=config.get(CONF_MEDIA_TIMEOUT, DEFAULT_MEDIA_TIMEOUT),
        max_call_duration=config.get(CONF_MAX_CALL_DURATION, DEFAULT_MAX_CALL_DURATION),
        codec_preference=entry.options.get(
            CONF_CODEC_PREFERENCE, DEFAULT_CODEC_PREFERENCE
        ),
        use_observed_address=config.get(
            CONF_USE_OBSERVED_ADDRESS, DEFAULT_USE_OBSERVED_ADDRESS
        ),
    )

    # Load contacts asynchronously from file to avoid blocking event loop on startup
    contacts = await hass.async_add_executor_job(load_contacts, hass)
    if contacts is None:
        LOGGER.warning(
            "sip_contacts.json could not be parsed; starting without contacts"
        )
        contacts = {}
    # Older versions created a system user for the phone-line Assist.
    await remove_assist_user(hass, entry)

    entry.runtime_data = {
        "client": None,
        "state": SipState.IDLE,
        "registered": False,
        "last_caller": "",
        "config": sip_config,
        "call_history": [],
        "call_start_time": None,
        "call_connect_time": None,
        "call_direction": None,
        "call_status": "missed",
        "last_register_failed": None,
        "last_registered_at": None,
        "contacts": contacts,
        "call_number": "",
        # "Record calls" switch (restored by the switch entity).
        "record_enabled": False,
    }

    await async_register_webrtc(hass)

    async def refresh_contacts(_now=None) -> None:
        await async_refresh_contacts(hass, entry.runtime_data)

    entry.async_on_unload(
        async_track_time_interval(hass, refresh_contacts, CONTACT_REFRESH_INTERVAL)
    )

    def fire_sip_event(
        event_type: str, extra_data: dict[str, Any] | None = None
    ) -> None:
        data = {
            "sip_account": sip_config.username,
            "server": sip_config.server,
        }
        # Associate the event with the SIP device so it shows in the device logbook.
        device_id = _sip_device_id(hass, entry.entry_id)
        if device_id:
            data["device_id"] = device_id
        if extra_data:
            data.update(extra_data)
        # event_type constants already carry the "sip_" prefix.
        hass.bus.async_fire(event_type, data)
        async_dispatcher_send(
            hass, f"{DOMAIN}_event_{entry.entry_id}", event_type, extra_data
        )

    # Automatic recording of every call ("Record calls" switch, format from the
    # options) and clean-up of the old recordings.
    record_video = (
        entry.options.get(CONF_RECORDING_FORMAT, DEFAULT_RECORDING_FORMAT) != "audio"
    )
    retention_days = int(
        entry.options.get(
            CONF_RECORDING_RETENTION_DAYS, DEFAULT_RECORDING_RETENTION_DAYS
        )
    )

    def auto_record(incoming: bool, number: str) -> None:
        if not entry.runtime_data.get("record_enabled"):
            return
        if entry.runtime_data.get("recorder") is not None:
            return  # this call is already being recorded
        import os

        name = auto_recording_name(
            datetime.datetime.now(), incoming, number, record_video
        )
        target = os.path.join(_auto_recording_folder(hass, entry), name)
        hass.async_create_task(
            async_start_recording(hass, entry.entry_id, entry.runtime_data, target)
        )

    async def clean_old_recordings(_now=None) -> None:
        if retention_days <= 0:
            return
        folder = _auto_recording_folder(hass, entry)
        try:
            # Same rules as a recording: never outside the allowed folders.
            await hass.async_add_executor_job(
                validate_recording_target,
                f"{folder}/check.wav",
                folder,
                hass.config.config_dir,
                _recording_extra_roots(hass),
                list(hass.config.media_dirs.values()),
            )
        except RecordingPathError as err:
            LOGGER.warning("Old recordings not cleaned: %s", err)
            return
        deleted = await hass.async_add_executor_job(
            delete_old_recordings, folder, retention_days
        )
        if deleted:
            LOGGER.info(
                "[%s] Deleted %d recordings older than %d days",
                sip_config.username,
                len(deleted),
                retention_days,
            )

    entry.async_on_unload(
        async_track_time_interval(
            hass, clean_old_recordings, RECORDING_CLEANUP_INTERVAL
        )
    )
    entry.async_create_background_task(
        hass, clean_old_recordings(), f"{DOMAIN} clean old recordings"
    )

    # Callbacks implementation
    @callback
    def on_state_change(state: SipState) -> None:
        LOGGER.info("[%s] SIP Client state: %s", sip_config.username, state)
        entry.runtime_data["state"] = state
        async_dispatcher_send(hass, f"{DOMAIN}_state_update_{entry.entry_id}")
        fire_sip_event(EVENT_SIP_STATE_CHANGED, {"state": str(state)})

    # REGISTER retries every few seconds while the PBX is unreachable or
    # rejects us; warn once per outage and log the repeats at DEBUG.
    register_failure_logged = False

    @callback
    def on_registered() -> None:
        nonlocal register_failure_logged
        if register_failure_logged:
            register_failure_logged = False
            LOGGER.info("[%s] SIP registration recovered", sip_config.username)
        LOGGER.info("[%s] SIP Client successfully registered", sip_config.username)
        entry.runtime_data["registered"] = True
        entry.runtime_data["last_register_failed"] = None
        entry.runtime_data["last_registered_at"] = time.time()
        ir.async_delete_issue(hass, DOMAIN, register_auth_issue_id(entry.entry_id))
        async_dispatcher_send(hass, f"{DOMAIN}_state_update_{entry.entry_id}")
        fire_sip_event(EVENT_SIP_REGISTERED)

    @callback
    def on_register_failed(reason: str) -> None:
        nonlocal register_failure_logged
        if register_failure_logged:
            LOGGER.debug(
                "[%s] SIP registration still failing: %s", sip_config.username, reason
            )
        else:
            register_failure_logged = True
            LOGGER.warning(
                "[%s] SIP registration failed: %s (retrying; further failures "
                "are logged at debug level until it recovers)",
                sip_config.username,
                reason,
            )
        entry.runtime_data["registered"] = False
        entry.runtime_data["last_register_failed"] = reason
        if is_register_auth_failure(reason) and should_open_auth_repair(
            client.register_auth_failures
        ):
            ir.async_create_issue(
                hass,
                DOMAIN,
                register_auth_issue_id(entry.entry_id),
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="register_auth_failed",
                translation_placeholders={
                    "username": sip_config.username,
                    "server": sip_config.server,
                    "reason": reason,
                },
            )
        async_dispatcher_send(hass, f"{DOMAIN}_state_update_{entry.entry_id}")

    @callback
    def on_incoming_call(caller: str) -> None:
        LOGGER.info(
            "[%s] Incoming call from %s", sip_config.username, mask_number(caller)
        )

        caller_name, auto_answer = get_contact_info_from_cache(
            entry.runtime_data.get("contacts", {}), caller
        )
        entry.runtime_data["last_caller"] = caller_name
        entry.runtime_data["call_number"] = caller

        # Track call details
        entry.runtime_data["call_start_time"] = time.time()
        entry.runtime_data["call_connect_time"] = None
        entry.runtime_data["call_direction"] = "incoming"
        if client.dnd:
            entry.runtime_data["call_status"] = "rejected"
        elif auto_answer:
            entry.runtime_data["call_status"] = "answered"
            entry.runtime_data["call_connect_time"] = time.time()
        else:
            entry.runtime_data["call_status"] = "missed"

        async_dispatcher_send(hass, f"{DOMAIN}_state_update_{entry.entry_id}")
        fire_sip_event(
            EVENT_SIP_INCOMING_CALL,
            {
                "caller": caller,
                "caller_name": caller_name,
                "contact_name": caller_name,
                "sip_display_name": client.last_caller_id_name,
            },
        )
        # Alert the phones (not when do-not-disturb is on or it auto-answers).
        if not client.dnd and not auto_answer:
            hass.async_create_task(notifier.async_notify_incoming(caller_name))
        # Record from the first ring (the video preview is included).
        if not client.dnd:
            auto_record(True, caller)

    @callback
    def on_call_connected() -> None:
        LOGGER.info("[%s] Call connected", sip_config.username)
        entry.runtime_data["call_connect_time"] = time.time()
        entry.runtime_data["call_status"] = "answered"
        fire_sip_event(EVENT_SIP_CALL_CONNECTED)
        # Answered (here or elsewhere): remove the notification from the phones.
        hass.async_create_task(notifier.async_clear())
        if entry.runtime_data.get("call_direction") == "outgoing":
            auto_record(False, entry.runtime_data.get("call_number", ""))

    @callback
    def on_call_ended(reason: str = "local") -> None:
        LOGGER.info("[%s] Call ended (%s)", sip_config.username, reason)

        # Save to call history log
        start_time = entry.runtime_data.get("call_start_time")
        connect_time = entry.runtime_data.get("call_connect_time")
        direction = entry.runtime_data.get("call_direction")
        status = entry.runtime_data.get("call_status", "missed")

        if start_time and direction:
            caller_num = entry.runtime_data.get("call_number", "Unknown")
            caller_name, _ = get_contact_info_from_cache(
                entry.runtime_data.get("contacts", {}), caller_num
            )

            duration = 0
            if connect_time:
                duration = int(time.time() - connect_time)
                status = "answered"

            history_entry = {
                "timestamp": datetime.datetime.fromtimestamp(start_time).isoformat(),
                "number": caller_num,
                "name": caller_name,
                "direction": direction,
                "duration": duration,
                "status": status,
                "reason": reason,
            }

            history = entry.runtime_data.setdefault("call_history", [])
            history.insert(0, history_entry)
            if len(history) > 20:
                history.pop()

            # Clean up active tracking variables
            entry.runtime_data["call_start_time"] = None
            entry.runtime_data["call_connect_time"] = None
            entry.runtime_data["call_direction"] = None
            entry.runtime_data["call_status"] = "missed"
            entry.runtime_data["call_number"] = ""

        fire_sip_event(EVENT_SIP_CALL_ENDED, {"reason": reason})
        hass.async_create_task(notifier.async_clear())
        recorder = close_recorder_slot(entry.runtime_data)
        client.clear_sinks()
        if recorder is not None:
            entry_id = entry.entry_id

            async def _finish_recording() -> None:
                await recorder.wait_closed()
                _fire_recording_stopped(hass, entry_id, entry.runtime_data)

            hass.async_create_task(_finish_recording())
        async_dispatcher_send(hass, f"{DOMAIN}_state_update_{entry.entry_id}")

    @callback
    def on_dtmf(digit: str) -> None:
        LOGGER.debug("[%s] DTMF digit received: %s", sip_config.username, digit)
        fire_sip_event(EVENT_SIP_DTMF_DIGIT, {"digit": digit})

    @callback
    def on_playback_done() -> None:
        LOGGER.debug("[%s] Audio playback done", sip_config.username)
        fire_sip_event(EVENT_SIP_PLAYBACK_DONE)

    @callback
    def on_playback_error(reason: str) -> None:
        LOGGER.warning("[%s] Audio playback failed: %s", sip_config.username, reason)
        # Fire playback_done with an ``error`` so automations that wait for it
        # (answer -> speak -> hang up) do not leave the call open.
        fire_sip_event(EVENT_SIP_PLAYBACK_DONE, {"error": reason})

    @callback
    def on_codec_change(codec) -> None:
        recorder = entry.runtime_data.get("recorder")
        if recorder is not None:
            LOGGER.warning(
                "[%s] Codec changed to %s (%s Hz) while recording; "
                "the recording keeps the rate from when it started",
                sip_config.username,
                codec.name,
                codec.sample_rate,
            )

    callbacks = SipCallbacks(
        on_state_change=on_state_change,
        on_registered=on_registered,
        on_register_failed=on_register_failed,
        on_incoming_call=on_incoming_call,
        on_call_connected=on_call_connected,
        on_call_ended=on_call_ended,
        on_dtmf=on_dtmf,
        on_playback_done=on_playback_done,
        on_playback_error=on_playback_error,
        on_codec_change=on_codec_change,
    )

    client = SipClient(sip_config, callbacks)
    entry.runtime_data["client"] = client
    # Phone notifications; "Decline" on the phone hangs up with 603 Decline.
    notifier = CallNotifier(hass, entry, lambda: client.hangup(sip_code=603))
    entry.async_on_unload(notifier.async_start())
    client.auto_answer_checker = lambda num: get_contact_info_from_cache(
        entry.runtime_data.get("contacts", {}), num
    )[1]

    # Start the SIP client in a background task
    async def start_client() -> None:
        try:
            LOGGER.debug("[%s] Starting SIP client", sip_config.username)
            await client.start()
        except Exception:  # noqa: BLE001 - never let startup crash leave a dead task
            LOGGER.exception("SIP client startup failed; will keep retrying via timer")

    # Tracked by the config entry, so HA cancels it if the entry unloads or
    # setup fails before it finishes.
    start_task = entry.async_create_background_task(
        hass, start_client(), f"{DOMAIN} {sip_config.username} start"
    )
    entry.runtime_data["start_task"] = start_task

    # Handle clean shutdown
    async def shutdown(event) -> None:
        recorder = close_recorder_slot(entry.runtime_data)
        client.clear_sinks()
        if recorder is not None:
            await recorder.wait_closed()
        await client.stop()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, shutdown)
    )

    entry_data = entry.runtime_data

    # Set up platforms and services. If this fails the entry ends in
    # SETUP_ERROR and async_unload_entry is never called, so stop the client
    # here: otherwise its UDP transport and REGISTER timer outlive the entry.
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        await async_register_services(hass)
    except BaseException:
        await _async_stop_client(entry_data)
        raise

    LOGGER.info("SIP account %s set up", sip_config.username)
    return True


async def _async_stop_client(entry_data: dict[str, Any]) -> None:
    """Stop the account's SipClient: startup task, recorder, socket, timers."""
    # Cancel startup first so it cannot open the socket after stop() closed it.
    start_task: asyncio.Task | None = entry_data.get("start_task")
    if start_task is not None and not start_task.done():
        start_task.cancel()
        await asyncio.wait({start_task})
    client: SipClient | None = entry_data.get("client")
    recorder = close_recorder_slot(entry_data)
    if client is not None:
        client.clear_sinks()
    if recorder is not None:
        await recorder.wait_closed()
    if client is not None:
        await client.stop()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    entry_data = getattr(entry, "runtime_data", None)
    LOGGER.info("Unloading SIP account %s", entry.data.get(CONF_USERNAME))
    if entry_data:
        await _async_stop_client(entry_data)
        ir.async_delete_issue(hass, DOMAIN, register_auth_issue_id(entry.entry_id))

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    # Clean up services if this was the last loaded entry
    if unload_ok:
        loaded_entries = [
            e
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.entry_id != entry.entry_id and e.state.value == "loaded"
        ]
        if not loaded_entries:
            for service in [
                "dial",
                "hangup",
                "answer",
                "send_dtmf",
                "open_door",
            ]:
                try:
                    hass.services.async_remove(DOMAIN, service)
                except Exception:
                    pass

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the old Assist system user, if this account still has one."""
    LOGGER.info("Removing SIP account %s", entry.data.get(CONF_USERNAME))
    await remove_assist_user(hass, entry)


async def async_register_services(hass: HomeAssistant) -> None:
    """Register services for the SIP integration."""
    if hass.services.has_service(DOMAIN, "dial"):
        return

    async def get_client_entries(call: ServiceCall) -> list[tuple[str, dict[str, Any]]]:
        """Helper to get all matched client and entry data based on targeted entity ID/device ID/area ID."""
        entries = hass.config_entries.async_entries(DOMAIN)
        if not entries:
            LOGGER.error("No active SIP configurations found")
            return []

        # Resolve config entry IDs using Home Assistant's service helper
        try:
            entry_ids = await async_extract_config_entry_ids(call)
        except TypeError:
            entry_ids = await async_extract_config_entry_ids(hass, call)

        matched_entries = []
        if entry_ids:
            for eid in entry_ids:
                entry = hass.config_entries.async_get_entry(eid)
                if entry and entry.domain == DOMAIN and entry.state.value == "loaded":
                    matched_entries.append((entry.entry_id, entry.runtime_data))

        has_explicit_target = any(
            key in call.data
            for key in ("entity_id", "device_id", "area_id", "floor_id", "label_id")
        )
        if not matched_entries and has_explicit_target:
            # Never fall back to another account for a target the caller
            # named; surface it so automations/Developer Tools see a failure.
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="target_not_loaded"
            )

        if not matched_entries:
            # Fallback to the first loaded entry
            loaded_entries = [e for e in entries if e.state.value == "loaded"]
            if loaded_entries:
                if len(loaded_entries) > 1:
                    LOGGER.warning(
                        "SIP service called without a target; defaulting to account '%s'. "
                        "Specify a target entity/device to control a specific account.",
                        loaded_entries[0].runtime_data["config"].username,
                    )
                matched_entries.append(
                    (loaded_entries[0].entry_id, loaded_entries[0].runtime_data)
                )

        # These are domain services, not entity-platform services, so HA does
        # not enforce entity permissions for us. Mirror entity_service_call:
        # a user-initiated call must be allowed to control the account's
        # phone-line media_player. Calls without a user (automations, system)
        # are not checked.
        user_id = call.context.user_id
        if user_id:
            user = await hass.auth.async_get_user(user_id)
            if user is None:
                raise UnknownUser(
                    context=call.context, permission=POLICY_CONTROL, user_id=user_id
                )

            registry = er.async_get(hass)
            for entry_id, _data in matched_entries:
                entity_ids = [
                    entity.entity_id
                    for entity in er.async_entries_for_config_entry(registry, entry_id)
                    if entity.domain == "media_player" and entity.platform == DOMAIN
                ]
                # Admins pass even when no phone-line entity is registered
                # (any([]) would otherwise lock them out); restricted users
                # stay fail-closed.
                if not user.is_admin and not any(
                    user.permissions.check_entity(entity_id, POLICY_CONTROL)
                    for entity_id in entity_ids
                ):
                    raise Unauthorized(
                        context=call.context,
                        permission=POLICY_CONTROL,
                        user_id=user_id,
                        perm_category=CAT_ENTITIES,
                    )

        return matched_entries

    async def handle_dial(call: ServiceCall) -> None:
        number = call.data["number"]
        ring_timeout = call.data.get("ring_timeout")

        targets = await get_client_entries(call)
        if not targets:
            return

        for _entry_id, data in targets:
            client: SipClient = data["client"]

            # Track active call details
            data["call_start_time"] = time.time()
            data["call_connect_time"] = None
            data["call_direction"] = "outgoing"
            data["call_status"] = "canceled"
            data["call_number"] = number

            # Pick up any edits before resolving the callee's name.
            await async_refresh_contacts(hass, data)
            friendly_name, _ = get_contact_info_from_cache(
                data.get("contacts", {}), number
            )
            data["last_caller"] = friendly_name

            client.call(number, ring_timeout=ring_timeout)

    async def handle_hangup(call: ServiceCall) -> None:
        sip_code = call.data.get("sip_code")
        targets = await get_client_entries(call)
        for entry_id, data in targets:
            client: SipClient = data["client"]
            client.hangup(sip_code=sip_code)

    async def handle_answer(call: ServiceCall) -> None:
        targets = await get_client_entries(call)
        for _entry_id, data in targets:
            client: SipClient = data["client"]
            client.answer()

    async def handle_send_dtmf(call: ServiceCall) -> None:
        digits = call.data["digits"]
        targets = await get_client_entries(call)
        for entry_id, data in targets:
            client: SipClient = data["client"]
            client.send_dtmf(digits)

    async def handle_open_door(call: ServiceCall) -> None:
        overrides = {
            k: call.data[k]
            for k in ("src_addr", "dst_addr", "target")
            if k in call.data
        }
        targets = await get_client_entries(call)
        for entry_id, data in targets:
            await async_open_door_full(hass, entry_id, data, overrides)

    # Register all services
    hass.services.async_register(
        DOMAIN, "dial", handle_dial, schema=SERVICE_DIAL_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, "hangup", handle_hangup, schema=SERVICE_HANGUP_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, "answer", handle_answer, schema=SERVICE_ANSWER_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, "send_dtmf", handle_send_dtmf, schema=SERVICE_SEND_DTMF_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, "open_door", handle_open_door, schema=SERVICE_OPEN_DOOR_SCHEMA
    )
