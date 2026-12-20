"""Repair flows for Extron DMP."""

from typing import Any

from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant

from .const import CONF_METERS


class MetersInactiveRepairFlow(RepairsFlow):
    """Turn the signal meters off for a unit that does not report levels."""

    def __init__(self, entry_id: str) -> None:
        """Initialize."""
        self._entry_id = entry_id

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Start the flow."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Confirm and switch the meters off."""
        if user_input is not None:
            if entry := self.hass.config_entries.async_get_entry(self._entry_id):
                self.hass.config_entries.async_update_entry(
                    entry, options={**entry.options, CONF_METERS: False}
                )
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_create_entry(data={})
        return self.async_show_form(step_id="confirm")


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create the fix flow for an issue."""
    return MetersInactiveRepairFlow(str((data or {})["entry_id"]))
