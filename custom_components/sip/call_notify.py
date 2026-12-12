"""Push notifications for incoming SIP calls (Home Assistant Companion app).

When the intercom rings, every phone with the Companion app (Android and
iPhone) receives a high priority notification with "Answer" and "Decline"
buttons. Android phones also get their screen switched on and the intercom page
opened in the app, so it is ready as soon as the phone is unlocked. The
notification is removed again when the call is answered or ends.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import slugify

from .const import LOGGER

MOBILE_APP_DOMAIN = "mobile_app"
EVENT_MOBILE_APP_ACTION = "mobile_app_notification_action"

# Options read from the config entry (all optional, safe defaults).
CONF_NOTIFY_ENABLED = "notify_enabled"
CONF_NOTIFY_PATH = "notify_path"
CONF_NOTIFY_EXCLUDE = "notify_exclude"

DEFAULT_NOTIFY_ENABLED = True
# Page opened when "Answer" is tapped; set it to the dashboard with the card.
DEFAULT_NOTIFY_PATH = "/"

NOTIFY_CHANNEL = "sip_incoming_call"
NOTIFY_TIMEOUT = 45
NOTIFY_TITLE = "Videocitofono"
ANSWER_LABEL = "Rispondi"
REJECT_LABEL = "Rifiuta"
REJECT_ACTION_PREFIX = "SIP_REJECT_"


def list_phones(hass: HomeAssistant) -> list[tuple[str, str, bool]]:
    """Return (notify service, device name, is_android) for each phone."""
    found: list[tuple[str, str, bool]] = []
    seen: set[str] = set()
    for app in hass.config_entries.async_entries(MOBILE_APP_DOMAIN):
        device_name = app.data.get("device_name")
        if not device_name:
            continue
        service = f"mobile_app_{slugify(device_name)}"
        if service in seen:
            continue
        seen.add(service)
        is_android = str(app.data.get("os_name", "")).lower() == "android"
        found.append((service, str(device_name), is_android))
    return found


class CallNotifier:
    """Sends and clears the incoming call notification for one SIP account."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        hangup_fn: Callable[[], Any],
    ) -> None:
        self.hass = hass
        self._entry = entry
        self._hangup = hangup_fn
        self._active = False

    @property
    def tag(self) -> str:
        """Same tag for send and clear, so the right notification is removed."""
        return f"sip_call_{self._entry.entry_id}"

    @property
    def reject_action(self) -> str:
        return f"{REJECT_ACTION_PREFIX}{self._entry.entry_id}"

    @callback
    def async_start(self) -> Callable[[], None]:
        """Listen for the "Decline" button; returns the function to stop it."""
        return self.hass.bus.async_listen(EVENT_MOBILE_APP_ACTION, self._handle_action)

    @callback
    def _handle_action(self, event: Event) -> None:
        if event.data.get("action") != self.reject_action:
            return
        LOGGER.info("Incoming call declined from the phone notification")
        try:
            self._hangup()
        except Exception:  # noqa: BLE001 - never break the event loop
            LOGGER.exception("Could not decline the call")
        self.hass.async_create_task(self.async_clear())

    def _targets(self) -> list[tuple[str, bool]]:
        """Return (notify service, is_android) for every phone with the app."""
        exclude = {str(item) for item in self._entry.options.get(CONF_NOTIFY_EXCLUDE, [])}
        return [
            (service, is_android)
            for service, _name, is_android in list_phones(self.hass)
            if service not in exclude
            and self.hass.services.has_service("notify", service)
        ]

    def _path(self) -> str:
        """Page that shows the intercom card."""
        return (
            self._entry.options.get(CONF_NOTIFY_PATH, DEFAULT_NOTIFY_PATH)
            or DEFAULT_NOTIFY_PATH
        )

    def _open_app_command(self) -> dict[str, Any]:
        """Ask the Android app to open the intercom page right away.

        The page is then already loaded behind the lock screen: the user
        only has to unlock the phone. Needs "Display over other apps".
        """
        return {
            "message": "command_activity",
            "data": {
                "intent_action": "android.intent.action.VIEW",
                "intent_uri": f"homeassistant://navigate/{self._path().lstrip('/')}",
            },
        }

    def _payload(self, caller_name: str) -> dict[str, Any]:
        path = self._path()
        # Keys for Android and iPhone live together: each app ignores the
        # ones that are not meant for it.
        return {
            "title": NOTIFY_TITLE,
            "message": caller_name,
            "data": {
                "tag": self.tag,
                "group": "sip_incoming_call",
                "channel": NOTIFY_CHANNEL,
                "importance": "high",
                "priority": "high",
                "ttl": 0,
                "visibility": "public",
                "sticky": "true",
                "timeout": NOTIFY_TIMEOUT,
                "notification_icon": "mdi:doorbell-video",
                "clickAction": path,
                "url": path,
                "push": {"interruption-level": "time-sensitive"},
                "actions": [
                    {"action": "URI", "title": ANSWER_LABEL, "uri": path},
                    {"action": self.reject_action, "title": REJECT_LABEL},
                ],
            },
        }

    async def _call(self, service: str, data: dict[str, Any]) -> None:
        try:
            await self.hass.services.async_call(
                "notify", service, data, blocking=False
            )
        except HomeAssistantError as err:
            LOGGER.debug("Notification to %s not sent: %s", service, err)

    async def async_notify_incoming(self, caller_name: str) -> None:
        """Alert every phone that someone is calling."""
        if not self._entry.options.get(CONF_NOTIFY_ENABLED, DEFAULT_NOTIFY_ENABLED):
            return
        targets = self._targets()
        if not targets:
            return
        self._active = True
        payload = self._payload(caller_name)
        for service, is_android in targets:
            if is_android:
                # Wake the screen first, like a normal incoming call.
                await self._call(service, {"message": "command_screen_on"})
                # Open the intercom page so it is ready when the phone is unlocked.
                await self._call(service, self._open_app_command())
            await self._call(service, payload)

    async def async_clear(self) -> None:
        """Remove the notification (call answered anywhere, or call ended)."""
        if not self._active:
            return
        self._active = False
        for service, _is_android in self._targets():
            await self._call(
                service,
                {"message": "clear_notification", "data": {"tag": self.tag}},
            )
