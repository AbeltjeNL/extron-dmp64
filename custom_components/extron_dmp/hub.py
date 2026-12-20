"""Connection hub: discovery, polling, push updates and reconnects."""

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import asdict, dataclass, field
import logging
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.device_registry import (
    CONNECTION_NETWORK_MAC,
    DeviceInfo,
    format_mac,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import slugify

from .client import (
    SUPPLY_RAILS,
    CannotConnect,
    CommandError,
    CommandNotAllowed,
    CommandTimeout,
    DMPError,
    DMPInfo,
    ExtronDMPClient,
    InvalidAuth,
)
from .const import (
    BOX_SUFFIX,
    CAT_INPUT,
    CAT_MIX,
    CAT_OUTPUT,
    CAT_VIRTUAL_RETURN,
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
    ENABLED_BY_DEFAULT,
    GAIN_RANGES,
    GROUP_TYPE_MUTE,
    KEEPALIVE_CHECK,
    KEEPALIVE_IDLE,
    MANUFACTURER,
    MAX_PRESETS,
    METER_INTERVAL,
    METER_REPAIR_AFTER,
    NUM_GROUPS,
    NUM_INPUTS,
    NUM_OUTPUTS,
    OID_INPUT,
    OID_OUTPUT,
    PREFETCH_TIMEOUT,
    PROBE_TIMEOUT,
    QUICK_RETRIES,
    RECONNECT_MAX_DELAY,
    SLEEP_INTERVAL,
    STATUS_INTERVAL,
    STORAGE_VERSION,
    VERIFY_DELAY,
    candidate_gain_oids,
    describe_oid,
)
from .pairing import StereoPair, find_pairs

_LOGGER = logging.getLogger(__name__)

# entity ids created by 0.5.0 from unparsed names, e.g. number.x_nmi01_airport_l_gain
GARBLED_ENTITY_ID_RE = re.compile(r"_nm[io]\d+_")

ALL = "*"
PAIR_ID_RE = re.compile(r"^pair_(input|output)_(\d+)_(\d+)_(gain|mute)$")
ZONE_ID_RE = re.compile(r"^zone_(\d+)(?:_(\d+))?$")
VALUE_KEY_RE = re.compile(r"^([GMV])(\d+)$")
STATUS_KEYS = frozenset({"temperature", *(key for key, _, _ in SUPPLY_RAILS)})


def default_channels(custom_names: dict[int, str], count: int) -> set[int]:
    """Channels used by default: those with a custom name, else all."""
    return set(custom_names) or set(range(1, count + 1))


type ExtronDMPConfigEntry = ConfigEntry[ExtronDMPHub]


@dataclass
class Discovery:
    """What the connected unit turned out to support (cached between starts)."""

    gains: list[int] = field(default_factory=list)
    mutes: list[int] = field(default_factory=list)
    meters: list[int] = field(default_factory=list)
    meters_probed: bool = False
    groups: dict[int, str] = field(default_factory=dict)  # group -> gain|mute
    preset_names: dict[int, str] = field(default_factory=dict)
    status: bool = False  # supply voltages + temperature via "S"
    input_names: dict[int, str] = field(default_factory=dict)  # custom names only
    output_names: dict[int, str] = field(default_factory=dict)
    input_labels: dict[int, str] = field(default_factory=dict)  # incl. defaults
    output_labels: dict[int, str] = field(default_factory=dict)
    au_syntax_ok: bool = False
    au_suffix: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Discovery:
        """Rebuild from JSON (whose object keys are strings)."""

        def numbered(key: str) -> dict[int, str]:
            return {int(k): v for k, v in data.get(key, {}).items()}

        return cls(
            gains=[int(x) for x in data["gains"]],
            mutes=[int(x) for x in data["mutes"]],
            meters=[int(x) for x in data.get("meters", [])],
            meters_probed=bool(data.get("meters_probed", False)),
            groups=numbered("groups"),
            preset_names=numbered("preset_names"),
            status=bool(data.get("status", False)),
            input_names=numbered("input_names"),
            output_names=numbered("output_names"),
            input_labels=numbered("input_labels"),
            output_labels=numbered("output_labels"),
            au_syntax_ok=bool(data["au_syntax_ok"]),
            au_suffix=str(data["au_suffix"]),
        )


class InvalidCache(DMPError):
    """The cached discovery does not match the unit."""


class ExtronDMPHub:
    """Owns the client and keeps entity state up to date."""

    reconnect_delay = 5

    def __init__(self, hass: HomeAssistant, entry: ExtronDMPConfigEntry) -> None:
        """Initialize the hub."""
        self.hass = hass
        self.entry = entry
        self.client = ExtronDMPClient(
            entry.data[CONF_HOST],
            entry.data.get(CONF_PORT, DEFAULT_PORT),
            entry.data.get(CONF_PASSWORD),
        )
        self.client.set_callbacks(self._handle_update, self._handle_disconnect)
        self.scan_interval: int = entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        )
        self.preset_count: int = entry.options.get(
            CONF_PRESET_COUNT, DEFAULT_PRESET_COUNT
        )
        self.meters_enabled: bool = entry.options.get(CONF_METERS, False)
        self.allow_control: bool = entry.options.get(CONF_ALLOW_CONTROL, True)
        # Used channels; resolved after discovery when not set in the options
        # (then: channels with a custom name in the DMP, or all).
        self.inputs: set[int] = set()
        self.outputs: set[int] = set()
        self.number_mode: str = entry.options.get(CONF_NUMBER_MODE, DEFAULT_NUMBER_MODE)
        self.stereo_link: bool = entry.options.get(CONF_STEREO_LINK, True)
        self.media_players: bool = entry.options.get(CONF_MEDIA_PLAYERS, True)
        self.pairs: list[StereoPair] = []  # linked L/R channels (used + named)
        self.entity_unique_ids: set[str] = set()
        self.discovery = Discovery()
        self.setup_traffic: list[str] = []
        self._listeners: dict[str, list[Callable[[], None]]] = defaultdict(list)
        self._tasks: list[asyncio.Task[Any]] = []
        self._reconnect_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self._probe_timeouts = 0
        self._last_status_read = 0.0
        self._meter_baseline: dict[str, Any] | None = None
        self._meter_since = 0.0
        self._meter_issue = False
        self.started_from_cache = False
        self.power_off_mode: bool = entry.options.get(CONF_POWER_OFF, False)
        self.started_offline = False  # set up from the cache while the unit was off
        self.standby = False  # unit seems switched off; checking quietly
        self._wake = asyncio.Event()
        self._offline_fingerprint: dict[str, str | None] = {}

    # ------------------------------------------------------------ properties
    @property
    def unique_id(self) -> str:
        """Return a stable id for this unit."""
        return self.entry.unique_id or self.entry.entry_id

    @property
    def available(self) -> bool:
        """Return True when connected."""
        return self.client.connected

    @property
    def device_info(self) -> DeviceInfo:
        """Return device registry info."""
        info = self.client.info
        return DeviceInfo(
            identifiers={(DOMAIN, self.unique_id)},
            connections=(
                {(CONNECTION_NETWORK_MAC, format_mac(info.mac))} if info.mac else set()
            ),
            manufacturer=MANUFACTURER,
            model=info.model or "DMP 64",
            model_id=info.part_number,
            name=self.entry.title,
            sw_version=info.firmware,
            configuration_url=f"http://{self.client.host}",
        )

    # ------------------------------------------------------------- lifecycle
    async def async_setup(self) -> None:
        """Connect, discover (or load the cached discovery) and read values.

        Setup is strictly read-only: control is only unlocked afterwards, and
        only when the user allows it in the options.
        """
        client = self.client
        client.allow_control = False
        client.capture_raw = True
        try:
            try:
                await client.connect()
            except CannotConnect:
                if not (self.power_off_mode and await self._async_start_offline()):
                    raise
                return
            await client.query_info()
            if not await self._async_start_from_cache():
                disc = await self._async_explore(detect_au=True)
                self._apply_discovery(disc)
                await self._async_save_cache()
        finally:
            client.capture_raw = False
            self.setup_traffic = list(client.traffic)
        client.allow_control = self.allow_control

    @callback
    def async_start_background_tasks(self) -> None:
        """Start polling, meters, keepalive and (after a cached start) verification."""
        if not self.meters_enabled:
            ir.async_delete_issue(self.hass, DOMAIN, self.meters_issue_id)
        self._start_loops()
        if self.started_offline:
            self._start_reconnect()

    @callback
    def _start_loops(self) -> None:
        """Create the background tasks."""
        loops = [(self._poll_loop(), "poll"), (self._keepalive_loop(), "keepalive")]
        if self.meters_enabled and self.discovery.meters:
            loops.append((self._meter_loop(), "meters"))
        if self.started_from_cache:
            loops.append((self._verify_loop(), "verify"))
        for coro, name in loops:
            self._tasks.append(
                self.entry.async_create_background_task(
                    self.hass, coro, f"{DOMAIN} {name} {self.client.host}"
                )
            )

    async def async_shutdown(self) -> None:
        """Stop loops and close the connection."""
        self._stopping = True
        tasks = [*self._tasks, self._reconnect_task]
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()
        self._tasks.clear()
        await self.client.disconnect()

    # ----------------------------------------------------------------- cache
    def _cache_fingerprint(self) -> dict[str, str | None]:
        info = self.client.info
        return {
            "model": info.model,
            "firmware": info.firmware,
            "part_number": info.part_number,
        }

    async def _async_start_offline(self) -> bool:
        """Set up from the cache while the unit is switched off.

        Entities are created (unavailable) and the hub waits quietly for the unit.
        Needs a cache, i.e. the unit must have been explored once.
        """
        if not (data := await self._store.async_load()):
            return False
        try:
            disc = Discovery.from_dict(data["discovery"])
            self.client.info = DMPInfo(**data["info"])
        except KeyError, TypeError, ValueError:
            return False
        self._offline_fingerprint = self._cache_fingerprint()
        self.client.au_suffix = disc.au_suffix
        self._apply_discovery(disc)
        self.started_offline = True
        self.standby = True
        _LOGGER.info(
            "%s is not reachable (switched off?); starting from the saved "
            "configuration and connecting as soon as it is switched on",
            self.client.host,
        )
        return True

    async def async_clear_cache(self) -> None:
        """Forget the exploration so the next start explores the unit again."""
        await self._store.async_remove()

    async def _async_save_cache(self) -> None:
        info = asdict(self.client.info)
        info.pop("banner", None)
        await self._store.async_save(
            {
                **self._cache_fingerprint(),
                "info": info,
                "discovery": asdict(self.discovery),
            }
        )

    async def _async_start_from_cache(self) -> bool:
        """Use the cached discovery if it still fits the unit; read the values.

        Returns False (and leaves nothing half-applied that matters) when a full
        exploration is needed instead.
        """
        data = await self._store.async_load()
        if not data or any(
            data.get(k) != v for k, v in self._cache_fingerprint().items()
        ):
            return False
        try:
            disc = Discovery.from_dict(data["discovery"])
        except KeyError, TypeError, ValueError:
            return False
        self.client.au_suffix = disc.au_suffix
        self._apply_discovery(disc)
        try:
            if self.meters_enabled and not disc.meters_probed:
                await self._async_probe_meters(disc)
                await self._async_save_cache()
            await self._async_read_keys(self._initial_keys(), PREFETCH_TIMEOUT)
        except (CommandError, CommandTimeout, InvalidCache) as err:
            _LOGGER.info(
                "Cached discovery of %s is outdated (%s)", self.client.host, err
            )
            await self.client.flush()
            self.discovery = Discovery()
            return False
        self.started_from_cache = True
        return True

    async def _verify_loop(self) -> None:
        """Re-explore once in the background; reload if the DMP changed."""
        await asyncio.sleep(VERIFY_DELAY)
        if not self.client.connected:
            return
        try:
            disc = await self._async_explore(detect_au=False)
        except DMPError as err:
            _LOGGER.debug("Background verification failed: %s", err)
            return
        if self._probe_timeouts:
            _LOGGER.debug("Background verification had timeouts; keeping cache")
            return
        if not self.meters_enabled:
            disc.meters, disc.meters_probed = (
                self.discovery.meters,
                self.discovery.meters_probed,
            )
        if disc == self.discovery:
            return
        _LOGGER.info("DMP configuration of %s changed; reloading", self.client.host)
        self.discovery = disc
        await self._async_save_cache()
        self.hass.config_entries.async_schedule_reload(self.entry.entry_id)

    # ------------------------------------------------------------- discovery
    async def _probe(
        self,
        func: Callable[..., Awaitable[Any]],
        *args: Any,
        critical: bool = False,
    ) -> bool:
        try:
            await func(*args, timeout=PROBE_TIMEOUT)
        except CommandError:
            return False
        except CommandTimeout:
            _LOGGER.debug("Probe %s%s timed out", func.__name__, args)
            if critical:
                self._probe_timeouts += 1
            return False
        return True

    async def _async_explore(self, *, detect_au: bool) -> Discovery:
        """Find out what the unit supports. Only read commands are sent."""
        client = self.client
        self._probe_timeouts = 0
        disc = Discovery()
        if detect_au:
            disc.au_syntax_ok = await client.detect_au_syntax(OID_INPUT, PROBE_TIMEOUT)
        else:
            disc.au_syntax_ok = self.discovery.au_syntax_ok
        disc.au_suffix = client.au_suffix
        have_in = have_out = False
        for oid in candidate_gain_oids() if disc.au_syntax_ok else []:
            cat, _ = describe_oid(oid)
            if cat == CAT_MIX and not (have_in and have_out):
                continue
            if await self._probe(client.get_gain, oid, critical=True):
                disc.gains.append(oid)
                have_in |= cat == CAT_INPUT
                have_out |= cat == CAT_OUTPUT
        for oid in disc.gains:
            if await self._probe(client.get_mute, oid, critical=True):
                disc.mutes.append(oid)

        # The group type alone tells whether a group is defined (00 = unused),
        # so the level is only read for groups that exist: 1 command per unused group.
        for group in range(1, NUM_GROUPS + 1):
            try:
                gtype = await client.get_group_type(group, timeout=PROBE_TIMEOUT)
            except CommandError:
                continue
            except CommandTimeout:
                self._probe_timeouts += 1
                continue
            if gtype == 0 or not await self._probe(
                client.get_group, group, critical=True
            ):
                continue
            disc.groups[group] = "mute" if gtype == GROUP_TYPE_MUTE else "gain"

        for preset in range(1, MAX_PRESETS + 1):
            try:
                name = await client.get_preset_name(preset, timeout=PROBE_TIMEOUT)
            except CommandError, CommandTimeout:
                break  # unsupported (or past the last preset)
            if name:
                disc.preset_names[preset] = name

        disc.status = await self._probe(client.get_status)
        if disc.status:
            self._last_status_read = asyncio.get_running_loop().time()

        for kind, count, names, labels in (
            ("I", NUM_INPUTS, disc.input_names, disc.input_labels),
            ("O", NUM_OUTPUTS, disc.output_names, disc.output_labels),
        ):
            for number, (name, custom) in (
                await client.read_channel_names(kind, count, PROBE_TIMEOUT)
            ).items():
                labels[number] = name
                if custom:
                    names[number] = name

        if self.meters_enabled:
            await self._async_probe_meters(disc)
        return disc

    async def _async_probe_meters(self, disc: Discovery) -> None:
        disc.meters = [
            oid
            for oid in disc.gains
            if describe_oid(oid)[0] in (CAT_INPUT, CAT_OUTPUT, CAT_VIRTUAL_RETURN)
            and await self._probe(self.client.get_meter, oid)
        ]
        disc.meters_probed = True

    def _apply_discovery(self, disc: Discovery) -> None:
        """Make disc current and resolve which channels are in use."""
        self.discovery = disc
        opts = self.entry.options
        self.inputs = (
            {int(n) for n in opts[CONF_INPUTS]}
            if CONF_INPUTS in opts
            else default_channels(disc.input_names, NUM_INPUTS)
        )
        self.outputs = (
            {int(n) for n in opts[CONF_OUTPUTS]}
            if CONF_OUTPUTS in opts
            else default_channels(disc.output_names, NUM_OUTPUTS)
        )
        self.pairs = (
            find_pairs("input", disc.input_names, self.inputs)
            + find_pairs("output", disc.output_names, self.outputs)
            if self.stereo_link
            else []
        )
        self.pairs = [p for p in self.pairs if all(oid in disc.gains for oid in p.oids)]
        _LOGGER.debug(
            "Extron %s at %s: %d gains, %d mutes, %d groups, %d meters, status=%s",
            self.client.info.model,
            self.client.host,
            len(disc.gains),
            len(disc.mutes),
            len(disc.groups),
            len(disc.meters),
            disc.status,
        )
        if not disc.gains:
            _LOGGER.warning(
                "No gain controls found on %s. Download the diagnostics of this "
                "device (it contains the raw DMP replies) so the commands can be checked",
                self.client.host,
            )

    # ---------------------------------------------------------------- naming
    def naming(self, oid: int, kind: str) -> tuple[str, dict[str, str]]:
        """Return translation key and placeholders for an OID entity.

        kind is "gain", "mute" or "meter". Names set in the DMP are used when
        the unit reports them; otherwise the channel number is shown.
        """
        category, placeholders = describe_oid(oid)
        disc = self.discovery
        if category == CAT_MIX:
            i, o = int(placeholders["input"]), int(placeholders["output"])
            if i in disc.input_names or o in disc.output_names:
                return f"mix_{kind}_named", {
                    "input": disc.input_names.get(i, str(i)),
                    "output": disc.output_names.get(o, str(o)),
                }
            return f"mix_{kind}", placeholders
        number = int(placeholders["channel"])
        names = disc.output_names if category == CAT_OUTPUT else disc.input_names
        if category != CAT_VIRTUAL_RETURN and number in names:
            return f"{category}_{kind}_named", {"name": names[number]}
        return f"{category}_{kind}", placeholders

    async def async_fix_garbled_entity_ids(self) -> None:
        """Rename entity ids that 0.5.0 built from unparsed DMP names.

        Renaming keeps history, customisations and disabled state. The new id
        is what Home Assistant would generate from the corrected name.
        """
        ent_reg = er.async_get(self.hass)
        entries = [
            reg_entry
            for reg_entry in er.async_entries_for_config_entry(
                ent_reg, self.entry.entry_id
            )
            if GARBLED_ENTITY_ID_RE.search(reg_entry.entity_id)
        ]
        if not entries:
            return
        translations = await async_get_translations(
            self.hass, self.hass.config.language, "entity", {DOMAIN}
        )
        dev_reg = dr.async_get(self.hass)
        for reg_entry in entries:
            suffix = reg_entry.unique_id.removeprefix(
                f"{self.unique_id}_"
            ).removesuffix(BOX_SUFFIX)
            kind, _, oid = suffix.partition("_")
            if kind not in ("gain", "mute", "meter") or not oid.isdigit():
                continue
            key, placeholders = self.naming(int(oid), kind)
            template = translations.get(
                f"component.{DOMAIN}.entity.{reg_entry.domain}.{key}.name"
            )
            if not template:
                continue
            device = (
                dev_reg.async_get(reg_entry.device_id) if reg_entry.device_id else None
            )
            device_name = (
                (device.name_by_user or device.name) if device else None
            ) or self.entry.title
            name = template.format(**placeholders)
            new_id = f"{reg_entry.domain}.{slugify(f'{device_name} {name}')}"
            if new_id == reg_entry.entity_id or ent_reg.async_is_registered(new_id):
                continue
            _LOGGER.info("Renaming %s to %s", reg_entry.entity_id, new_id)
            ent_reg.async_update_entity(reg_entry.entity_id, new_entity_id=new_id)

    def output_zones(self) -> list[tuple[str, str | None, tuple[int, ...]]]:
        """Listening zones for media players: (id, name, output OIDs).

        A stereo pair is one zone; every other used output is a zone of its own.
        The name is None when the output has no custom name.
        """
        disc = self.discovery
        zones: list[tuple[str, str | None, tuple[int, ...]]] = []
        paired: set[int] = set()
        for pair in self.pairs:
            if pair.kind == "output":
                zones.append((f"zone_{pair.left}_{pair.right}", pair.name, pair.oids))
                paired.update(pair.channels)
        for number in sorted(self.outputs - paired):
            oid = OID_OUTPUT + number - 1
            if oid in disc.gains:
                zones.append((f"zone_{number}", disc.output_names.get(number), (oid,)))
        return zones

    async def async_set_linked_gain(self, oids: tuple[int, ...], target: float) -> None:
        """Move several gains together, keeping their differences (balance).

        The average of the current values becomes target; each value is clamped
        to its own range.
        """
        values = self.client.values
        current = [values.get(f"G{oid}", target) for oid in oids]
        delta = target - sum(current) / len(current)
        for oid, value in zip(oids, current, strict=True):
            low, high = GAIN_RANGES[describe_oid(oid)[0]]
            await self.async_call(
                self.client.set_gain, oid, round(min(high, max(low, value + delta)), 1)
            )

    async def async_set_linked_mute(self, oids: tuple[int, ...], mute: bool) -> None:
        """Mute or unmute several channels together."""
        for oid in oids:
            await self.async_call(self.client.set_mute, oid, mute)

    def channel_used(self, oid: int) -> bool:
        """Return True if the OID belongs to a used input/output (or both, for mixes)."""
        category, placeholders = describe_oid(oid)
        if category == CAT_MIX:
            return (
                int(placeholders["input"]) in self.inputs
                and int(placeholders["output"]) in self.outputs
            )
        if category == CAT_VIRTUAL_RETURN:
            return True
        channels = self.outputs if category == CAT_OUTPUT else self.inputs
        return int(placeholders["channel"]) in channels

    @callback
    def async_sync_channel_entities(self) -> None:
        """Disable entities of unused channels; re-enable them when used again.

        Only entities this integration disabled are re-enabled; anything the
        user disabled or enabled by hand is left alone.
        """
        ent_reg = er.async_get(self.hass)
        integration = er.RegistryEntryDisabler.INTEGRATION
        for reg_entry in er.async_entries_for_config_entry(
            ent_reg, self.entry.entry_id
        ):
            suffix = reg_entry.unique_id.removeprefix(
                f"{self.unique_id}_"
            ).removesuffix(BOX_SUFFIX)
            kind, _, oid = suffix.partition("_")
            if kind not in ("gain", "mute", "meter") or not oid.isdigit():
                continue
            if not self.channel_used(int(oid)):
                if reg_entry.disabled_by is None:
                    ent_reg.async_update_entity(
                        reg_entry.entity_id, disabled_by=integration
                    )
            elif reg_entry.disabled_by is integration and (
                kind == "meter" or describe_oid(int(oid))[0] in ENABLED_BY_DEFAULT
            ):
                ent_reg.async_update_entity(reg_entry.entity_id, disabled_by=None)

    @callback
    def async_remove_stale_entities(self) -> None:
        """Remove registry entries this unit/configuration no longer provides.

        For example channels deselected in the options, meters switched off or
        groups that turned out to be unused.
        """
        ent_reg = er.async_get(self.hass)
        for reg_entry in er.async_entries_for_config_entry(
            ent_reg, self.entry.entry_id
        ):
            if reg_entry.unique_id not in self.entity_unique_ids:
                _LOGGER.debug("Removing stale entity %s", reg_entry.entity_id)
                ent_reg.async_remove(reg_entry.entity_id)

    # ---------------------------------------------------------------- polling
    def _keys_for_unique_id(self, unique_id: str) -> set[str]:
        """Value keys an entity with this unique id needs (for prefetching)."""
        suffix = unique_id.removeprefix(f"{self.unique_id}_").removesuffix(BOX_SUFFIX)
        mutes = self.discovery.mutes
        if match := PAIR_ID_RE.match(suffix):
            base = OID_INPUT if match.group(1) == "input" else OID_OUTPUT
            oids = [base + int(match.group(n)) - 1 for n in (2, 3)]
            if match.group(4) == "gain":
                return {f"G{oid}" for oid in oids}
            return {f"M{oid}" for oid in oids if oid in mutes}
        if match := ZONE_ID_RE.match(suffix):
            oids = [OID_OUTPUT + int(n) - 1 for n in match.groups() if n is not None]
            return {f"G{oid}" for oid in oids} | {
                f"M{oid}" for oid in oids if oid in mutes
            }
        key = self._key_for_unique_id(unique_id)
        return {key} if key else set()

    def _key_for_unique_id(self, unique_id: str) -> str | None:
        suffix = unique_id.removeprefix(f"{self.unique_id}_").removesuffix(BOX_SUFFIX)
        kind, _, number = suffix.partition("_")
        if number.isdigit():
            prefix = {"gain": "G", "mute": "M", "meter": "V", "group": "GRP"}.get(kind)
            return f"{prefix}{number}" if prefix else None
        return suffix if suffix in STATUS_KEYS else None

    def _initial_keys(self) -> set[str]:
        """Keys of entities that will be enabled: read them before they are added."""
        disc = self.discovery
        keys: set[str] = set()
        ent_reg = er.async_get(self.hass)
        for reg_entry in er.async_entries_for_config_entry(
            ent_reg, self.entry.entry_id
        ):
            if reg_entry.disabled_by is None:
                keys |= self._keys_for_unique_id(reg_entry.unique_id)
        for oid in disc.gains:  # entities that are not registered yet
            if describe_oid(oid)[0] in ENABLED_BY_DEFAULT and self.channel_used(oid):
                keys.add(f"G{oid}")
                if oid in disc.mutes:
                    keys.add(f"M{oid}")
        if disc.status:
            keys.add("temperature")
        if not self.meters_enabled:
            keys = {k for k in keys if not k.startswith("V")}
        return keys

    def _active_keys(self) -> set[str]:
        """Keys that at least one added (so: enabled) entity listens to."""
        return {
            key
            for key, listeners in self._listeners.items()
            if listeners and key != ALL
        }

    async def _async_read_keys(
        self, keys: set[str], timeout: float | None = None
    ) -> None:
        """Read the given value keys from the unit (one status read covers all)."""
        client = self.client
        disc = self.discovery
        status = False
        for key in sorted(keys):
            if key in STATUS_KEYS:
                status = True
                continue
            if key.startswith("GRP"):
                group = int(key[3:])
                if group not in disc.groups:
                    raise InvalidCache(f"group {group} unknown")
                await client.get_group(group, timeout)
                continue
            if (match := VALUE_KEY_RE.match(key)) is None:
                continue  # e.g. "preset": nothing to read
            kind, oid = match.group(1), int(match.group(2))
            if kind == "G":
                if oid not in disc.gains:
                    raise InvalidCache(f"gain {oid} unknown")
                await client.get_gain(oid, timeout)
            elif kind == "M":
                if oid not in disc.mutes:
                    raise InvalidCache(f"mute {oid} unknown")
                await client.get_mute(oid, timeout)
            elif kind == "V" and oid in disc.meters:
                await client.get_meter(oid, timeout)
        if status and disc.status:
            await client.get_status(timeout)
            self._last_status_read = asyncio.get_running_loop().time()

    async def async_refresh_all(self) -> None:
        """Read the values of all enabled entities (safety net next to push)."""
        keys = {
            k for k in self._active_keys() if not k.startswith("V")
        }  # meters: own loop
        if asyncio.get_running_loop().time() - self._last_status_read < STATUS_INTERVAL:
            keys -= STATUS_KEYS
        try:
            await self._async_read_keys(keys)
        except (CommandError, InvalidCache) as err:
            _LOGGER.debug("Refresh skipped a value: %s", err)

    async def async_refresh_missing(self) -> None:
        """Read values that enabled entities need but are not known yet."""
        missing = {
            k
            for k in self._active_keys()
            if k not in self.client.values and k != "preset"
        }
        if missing:
            with contextlib.suppress(CommandError, InvalidCache):
                await self._async_read_keys(missing)

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self.scan_interval)
            if not self.client.connected:
                continue
            try:
                await self.async_refresh_all()
            except DMPError as err:
                _LOGGER.log(
                    logging.DEBUG if self.power_off_mode else logging.WARNING,
                    "Polling %s failed (%s), reconnecting",
                    self.client.host,
                    err,
                )
                self.client.abort()

    async def _meter_loop(self) -> None:
        while True:
            await asyncio.sleep(METER_INTERVAL)
            if not self.client.connected:
                continue
            meters = sorted(
                int(m.group(2))
                for k in self._active_keys()
                if (m := VALUE_KEY_RE.match(k)) and m.group(1) == "V"
            )
            try:
                for oid in meters:
                    await self.client.get_meter(oid)
            except CommandError:
                pass
            except DMPError as err:
                _LOGGER.debug("Meter polling failed: %s", err)
            else:
                self._check_meters(meters)

    @property
    def meters_issue_id(self) -> str:
        """Repair issue id for meters that never change."""
        return f"meters_inactive_{self.entry.entry_id}"

    @callback
    def _check_meters(self, oids: list[int]) -> None:
        """Suggest turning meters off when they report the same thing for ages.

        DMP 64 firmware 1.x answers meter requests but never reports levels.
        Any change clears the suggestion again.
        """
        values = {f"V{oid}": self.client.values.get(f"V{oid}") for oid in oids}
        now = asyncio.get_running_loop().time()
        if self._meter_baseline is None or values != self._meter_baseline:
            self._meter_baseline, self._meter_since = values, now
            if self._meter_issue:
                ir.async_delete_issue(self.hass, DOMAIN, self.meters_issue_id)
                self._meter_issue = False
            return
        if (
            values
            and not self._meter_issue
            and now - self._meter_since >= METER_REPAIR_AFTER
        ):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self.meters_issue_id,
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key="meters_inactive",
                translation_placeholders={"name": self.entry.title},
                data={"entry_id": self.entry.entry_id},
            )
            self._meter_issue = True

    async def _keepalive_loop(self) -> None:
        """Keep the Telnet session open when nothing else talks to the unit."""
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(KEEPALIVE_CHECK)
            client = self.client
            if (
                not client.connected
                or loop.time() - client.last_activity < KEEPALIVE_IDLE
            ):
                continue
            try:
                await client.keepalive()
            except DMPError as err:
                _LOGGER.log(
                    logging.DEBUG if self.power_off_mode else logging.WARNING,
                    "Keepalive to %s failed (%s), reconnecting",
                    client.host,
                    err,
                )
                client.abort()

    # -------------------------------------------------------- reconnecting
    @callback
    def _handle_disconnect(self) -> None:
        self._notify_all()
        if self._stopping:
            return
        if self.power_off_mode:
            _LOGGER.info(
                "Connection to %s lost (switched off?); reconnecting quietly",
                self.client.host,
            )
        else:
            _LOGGER.warning("Lost connection to %s", self.client.host)
        self._start_reconnect()

    @callback
    def _start_reconnect(self) -> None:
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = self.entry.async_create_background_task(
                self.hass,
                self._reconnect_loop(),
                f"{DOMAIN} reconnect {self.client.host}",
            )

    @callback
    def async_wake(self) -> None:
        """The unit was seen on the network (DHCP): try to connect right away."""
        if not self.client.connected:
            _LOGGER.debug("%s announced itself; connecting now", self.client.host)
            self._wake.set()

    def _retry_delay(self, attempt: int) -> float:
        """Seconds to wait before reconnect attempt number attempt (0-based)."""
        if self.power_off_mode:
            if attempt < len(QUICK_RETRIES):
                return QUICK_RETRIES[attempt]
            return SLEEP_INTERVAL
        return float(min(self.reconnect_delay * (1 << attempt), RECONNECT_MAX_DELAY))

    async def _reconnect_loop(self) -> None:
        """Reconnect until it works (async_shutdown cancels this task)."""
        attempt = 0
        while True:
            if (
                self.power_off_mode
                and attempt == len(QUICK_RETRIES)
                and not self.standby
            ):
                self.standby = True
                _LOGGER.info(
                    "%s does not respond; probably switched off. Checking quietly "
                    "every %d s and connecting as soon as it is back",
                    self.client.host,
                    SLEEP_INTERVAL,
                )
                self._notify_all()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._retry_delay(attempt))
            self._wake.clear()
            try:
                await self.client.connect()  # login + session verbose mode only
                await self.async_refresh_all()  # reads only
                await self.async_refresh_missing()
            except InvalidAuth:
                _LOGGER.error("Password rejected by %s", self.client.host)
                self.entry.async_start_reauth(self.hass)
                return
            except DMPError as err:
                _LOGGER.debug("Reconnect to %s failed: %s", self.client.host, err)
                attempt += 1
                continue
            _LOGGER.info("Reconnected to %s", self.client.host)
            self.standby = False
            self._notify_all()
            if self.started_offline:
                self._after_offline_start()
            return

    @callback
    def _after_offline_start(self) -> None:
        """First connection after an offline start: check the cache still fits.

        Another unit or new firmware means a full exploration (reload); otherwise
        the usual background verification runs.
        """
        self.started_offline = False
        if self._cache_fingerprint() != self._offline_fingerprint:
            _LOGGER.info("%s changed while it was off; reloading", self.client.host)
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)
            return
        self._tasks.append(
            self.entry.async_create_background_task(
                self.hass, self._verify_loop(), f"{DOMAIN} verify {self.client.host}"
            )
        )

    # ------------------------------------------------------------ listeners
    @callback
    def async_add_listener(self, key: str, update: Callable[[], None]) -> CALLBACK_TYPE:
        """Listen for changes of one value key (or ALL for availability only)."""
        self._listeners[key].append(update)

        @callback
        def remove() -> None:
            self._listeners[key].remove(update)

        return remove

    @callback
    def _handle_update(self, key: str) -> None:
        for update in list(self._listeners.get(key, ())):
            update()

    @callback
    def _notify_all(self) -> None:
        """Tell every entity once (entities may listen to several keys)."""
        for update in dict.fromkeys(
            u for updates in list(self._listeners.values()) for u in updates
        ):
            update()

    async def async_call(self, func: Callable[..., Awaitable[Any]], *args: Any) -> Any:
        """Run a client call and translate errors for the UI."""
        try:
            return await func(*args)
        except CommandNotAllowed as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="control_disabled"
            ) from err
        except DMPError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
