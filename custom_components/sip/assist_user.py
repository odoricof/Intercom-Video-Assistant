"""Clean-up of the Assist system user created by older versions.

Earlier releases created a Home Assistant system user for each SIP account to
run the voice assistant on the phone line. That feature is gone: on setup the
user is deleted and its id removed from the config entry.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_ASSIST_USER, LOGGER


async def remove_assist_user(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the old Assist system user of this entry, if there is one."""
    user_id = entry.data.get(CONF_ASSIST_USER)
    if not user_id:
        return
    user = await hass.auth.async_get_user(user_id)
    if user is not None:
        await hass.auth.async_remove_user(user)
        LOGGER.info("Removed the unused Assist user '%s'", user.name)
    data = {k: v for k, v in entry.data.items() if k != CONF_ASSIST_USER}
    hass.config_entries.async_update_entry(entry, data=data)
