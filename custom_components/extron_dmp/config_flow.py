"""Config flow for Extron DMP."""

from collections.abc import Mapping
import logging
from typing import Any

import probatio

from homeassistant.config_entries import (
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .client import DMPError, DMPInfo, ExtronDMPClient, InvalidAuth, read_banner
from .const import (
    CONF_ALLOW_CONTROL,
    CONF_INPUTS,
    CONF_MEDIA_PLAYERS,
    CONF_METERS,
    CONF_NUMBER_MODE,
    CONF_OUTPUTS,
    CONF_POWER_OFF,
    CONF_PRESET_COUNT,
    CONF_SCAN_INTERVAL,
    CONF_STEREO_LINK,
    DEFAULT_NUMBER_MODE,
    DEFAULT_PORT,
    DEFAULT_PRESET_COUNT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_PRESETS,
    NUM_INPUTS,
    NUM_OUTPUTS,
    NUMBER_MODES,
)
from .hub import ExtronDMPConfigEntry

_LOGGER = logging.getLogger(__name__)

PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

USER_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_HOST): str,
        probatio.Required(CONF_PORT, default=DEFAULT_PORT): probatio.Port(),
        probatio.Optional(probatio.Secret(CONF_PASSWORD)): PASSWORD_SELECTOR,
    }
)
REAUTH_SCHEMA = probatio.Schema(
    {probatio.Optional(probatio.Secret(CONF_PASSWORD)): PASSWORD_SELECTOR}
)


type ChannelNames = dict[int, tuple[str, bool]]


async def _validate(
    data: Mapping[str, Any], *, with_names: bool = False
) -> tuple[DMPInfo, ChannelNames, ChannelNames]:
    """Connect once, log in and read identity (and channel names). Read-only."""
    client = ExtronDMPClient(
        data[CONF_HOST],
        data.get(CONF_PORT, DEFAULT_PORT),
        data.get(CONF_PASSWORD),
        allow_control=False,
    )
    try:
        await client.connect()
        info = await client.query_info()
        if not with_names:
            return info, {}, {}
        inputs = await client.read_channel_names("I", NUM_INPUTS)
        outputs = await client.read_channel_names("O", NUM_OUTPUTS)
        return info, inputs, outputs
    finally:
        await client.disconnect()


def _channel_selector(count: int, labels: Mapping[int, str]) -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(
                    value=str(n), label=f"{n} · {labels[n]}" if n in labels else str(n)
                )
                for n in range(1, count + 1)
            ],
            multiple=True,
            mode=SelectSelectorMode.LIST,
        )
    )


def _default_selection(names: ChannelNames, count: int) -> list[str]:
    """Channels with a custom name in the DMP; all channels if none has one."""
    custom = [str(n) for n, (_, is_custom) in sorted(names.items()) if is_custom]
    return custom or [str(n) for n in range(1, count + 1)]


def _unique_id(info: DMPInfo, host: str) -> str:
    return format_mac(info.mac) if info.mac else host


def _title(info: DMPInfo) -> str:
    return info.name or (f"Extron {info.model}" if info.model else "Extron DMP")


class ExtronDMPConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Extron DMP."""

    VERSION = 1
    MINOR_VERSION = 3

    def __init__(self) -> None:
        """Initialize the flow."""
        self._data: dict[str, Any] = {}
        self._title = ""
        self._input_names: ChannelNames = {}
        self._output_names: ChannelNames = {}
        self._discovered: dict[str, Any] = {}
        self._discovered_model = ""

    async def _async_try(
        self,
        data: Mapping[str, Any],
        errors: dict[str, str],
        *,
        with_names: bool = False,
    ) -> DMPInfo | None:
        try:
            info, self._input_names, self._output_names = await _validate(
                data, with_names=with_names
            )
        except InvalidAuth:
            errors["base"] = "invalid_auth"
        except DMPError:
            errors["base"] = "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error talking to Extron DMP")
            errors["base"] = "unknown"
        else:
            return info
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            info = await self._async_try(user_input, errors, with_names=True)
            if info is not None:
                await self.async_set_unique_id(_unique_id(info, user_input[CONF_HOST]))
                self._abort_if_unique_id_configured(
                    updates={
                        CONF_HOST: user_input[CONF_HOST],
                        CONF_PORT: user_input[CONF_PORT],
                    }
                )
                self._data = user_input
                self._title = _title(info)
                return await self.async_step_channels()
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """Handle an Extron device seen on the network (MAC prefix 00:05:A6).

        A known DMP gets its new IP address; an unknown one is only offered
        when its banner says it is a DMP. Nothing is sent to the device.
        """
        await self.async_set_unique_id(format_mac(discovery_info.macaddress))
        for entry in self._async_current_entries(include_ignore=False):
            if (
                entry.unique_id == self.unique_id
                and entry.state is ConfigEntryState.LOADED
            ):
                entry.runtime_data.async_wake()  # it (re)booted: connect right away
        self._abort_if_unique_id_configured(updates={CONF_HOST: discovery_info.ip})
        try:
            info = await read_banner(discovery_info.ip, DEFAULT_PORT)
        except DMPError:
            return self.async_abort(reason="cannot_connect")
        if not (info.model or "").upper().startswith("DMP"):
            return self.async_abort(reason="not_supported")
        self._discovered = {CONF_HOST: discovery_info.ip, CONF_PORT: DEFAULT_PORT}
        self._discovered_model = info.model or "DMP"
        self.context["title_placeholders"] = {
            "name": f"Extron {self._discovered_model}"
        }
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password of a discovered DMP."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**self._discovered, **user_input}
            info = await self._async_try(data, errors, with_names=True)
            if info is not None:
                await self.async_set_unique_id(_unique_id(info, data[CONF_HOST]))
                self._abort_if_unique_id_configured(
                    updates={CONF_HOST: data[CONF_HOST]}
                )
                self._data = data
                self._title = _title(info)
                return await self.async_step_channels()
        return self.async_show_form(
            step_id="discovery_confirm",
            data_schema=REAUTH_SCHEMA,
            description_placeholders={
                "model": self._discovered_model,
                "host": self._discovered[CONF_HOST],
            },
            errors=errors,
        )

    async def async_step_channels(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the inputs and outputs that are in use."""
        if user_input is not None:
            return self.async_create_entry(
                title=self._title, data=self._data, options=user_input
            )
        in_labels = {n: name for n, (name, _) in self._input_names.items()}
        out_labels = {n: name for n, (name, _) in self._output_names.items()}
        schema = probatio.Schema(
            {
                probatio.Required(
                    CONF_INPUTS,
                    default=_default_selection(self._input_names, NUM_INPUTS),
                ): _channel_selector(NUM_INPUTS, in_labels),
                probatio.Required(
                    CONF_OUTPUTS,
                    default=_default_selection(self._output_names, NUM_OUTPUTS),
                ): _channel_selector(NUM_OUTPUTS, out_labels),
                probatio.Required(CONF_POWER_OFF, default=False): bool,
            }
        )
        return self.async_show_form(step_id="channels", data_schema=schema)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauthentication."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new password."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            data = {**entry.data, CONF_PASSWORD: user_input.get(CONF_PASSWORD, "")}
            if (info := await self._async_try(data, errors)) is not None:
                await self.async_set_unique_id(_unique_id(info, data[CONF_HOST]))
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=REAUTH_SCHEMA,
            description_placeholders={"host": entry.data[CONF_HOST]},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change host, port or password."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            if (info := await self._async_try(user_input, errors)) is not None:
                await self.async_set_unique_id(_unique_id(info, user_input[CONF_HOST]))
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(entry, data=user_input)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                USER_SCHEMA, user_input or dict(entry.data)
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ExtronDMPConfigEntry,
    ) -> ExtronDMPOptionsFlow:
        """Return the options flow."""
        return ExtronDMPOptionsFlow()


class ExtronDMPOptionsFlow(OptionsFlowWithReload):
    """Options: refresh interval, presets, meters, control (reloads on save)."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        in_labels: dict[int, str] = {}
        out_labels: dict[int, str] = {}
        used_in = set(range(1, NUM_INPUTS + 1))
        used_out = set(range(1, NUM_OUTPUTS + 1))
        if (hub := getattr(self.config_entry, "runtime_data", None)) is not None:
            in_labels, out_labels = (
                hub.discovery.input_labels,
                hub.discovery.output_labels,
            )
            used_in, used_out = hub.inputs, hub.outputs
        schema = probatio.Schema(
            {
                probatio.Required(
                    CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL
                ): probatio.All(
                    NumberSelector(
                        NumberSelectorConfig(
                            min=5,
                            max=3600,
                            step=1,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Coerce(int),
                ),
                probatio.Required(
                    CONF_PRESET_COUNT, default=DEFAULT_PRESET_COUNT
                ): probatio.All(
                    NumberSelector(
                        NumberSelectorConfig(
                            min=0, max=MAX_PRESETS, step=1, mode=NumberSelectorMode.BOX
                        )
                    ),
                    probatio.Coerce(int),
                ),
                probatio.Required(
                    CONF_INPUTS, default=[str(n) for n in sorted(used_in)]
                ): _channel_selector(NUM_INPUTS, in_labels),
                probatio.Required(
                    CONF_OUTPUTS, default=[str(n) for n in sorted(used_out)]
                ): _channel_selector(NUM_OUTPUTS, out_labels),
                probatio.Required(
                    CONF_NUMBER_MODE, default=DEFAULT_NUMBER_MODE
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=NUMBER_MODES,
                        translation_key=CONF_NUMBER_MODE,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                probatio.Required(CONF_POWER_OFF, default=False): bool,
                probatio.Required(CONF_STEREO_LINK, default=True): bool,
                probatio.Required(CONF_MEDIA_PLAYERS, default=True): bool,
                probatio.Required(CONF_METERS, default=False): bool,
                probatio.Required(CONF_ALLOW_CONTROL, default=True): bool,
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                schema, self.config_entry.options
            ),
        )
