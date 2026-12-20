"""Constants for the Extron DMP integration."""

DOMAIN = "extron_dmp"
MANUFACTURER = "Extron"

DEFAULT_PORT = 23
DEFAULT_SCAN_INTERVAL = 30
DEFAULT_PRESET_COUNT = 16
MAX_PRESETS = 32
METER_INTERVAL = 2.0
PROBE_TIMEOUT = (
    0.5  # a DMP 64 answers within ~20 ms; only unsupported commands time out
)
PREFETCH_TIMEOUT = 2.0
KEEPALIVE_CHECK = 60  # s
KEEPALIVE_IDLE = 120  # s without traffic before a keepalive is sent
VERIFY_DELAY = 60  # s after a cached start before the unit is re-explored
STORAGE_VERSION = 1
STATUS_INTERVAL = 300  # s; supply voltages and temperature change slowly
METER_REPAIR_AFTER = (
    600  # s of identical meter readings before suggesting to turn them off
)

# Media player volume: 0..1 maps linearly to VOLUME_FLOOR_DB..0 dB; volume 0 is
# the bottom of the range (-100 dB, i.e. silent). 0.05 per step = 3 dB.
VOLUME_FLOOR_DB = -60.0
VOLUME_STEP = 0.05

# Reconnecting. Always-on units: 5 s doubling up to 60 s, with a warning.
# Units that are switched off: a few quick tries (quiet), then a calm check
# every SLEEP_INTERVAL; a DHCP request of the unit (it booted) wakes us at once.
RECONNECT_MAX_DELAY = 60
QUICK_RETRIES = (5, 10, 20, 30, 60)
SLEEP_INTERVAL = 60

CONF_SCAN_INTERVAL = "scan_interval"
CONF_PRESET_COUNT = "preset_count"
CONF_METERS = "meters"
CONF_ALLOW_CONTROL = "allow_control"
CONF_INPUTS = "inputs"
CONF_OUTPUTS = "outputs"
CONF_NUMBER_MODE = "number_mode"
CONF_STEREO_LINK = "stereo_link"
CONF_MEDIA_PLAYERS = "media_players"
CONF_POWER_OFF = (
    "power_off"  # the DMP is switched off now and then (e.g. with the audio)
)
# "both" = a slider plus a separate dB entry field for every gain
DEFAULT_NUMBER_MODE = "both"
NUMBER_MODES = ["both", "slider", "box", "auto"]
BOX_SUFFIX = "_box"  # unique-id / translation-key suffix of the dB entry field

# DMP 64 layout: 6 mic/line inputs, 4 outputs. Virtual returns are probed
# as well so DMP 64 Plus units get them automatically when present.
NUM_INPUTS = 6
NUM_OUTPUTS = 4
NUM_VIRTUAL_RETURNS = 8
NUM_GROUPS = 32

CAT_INPUT = "input"
CAT_PREMIX = "premix"
CAT_VIRTUAL_RETURN = "virtual_return"
CAT_OUTPUT = "output"
CAT_MIX = "mix"

# Object ID bases (Extron SIS)
OID_INPUT = 40000
OID_PREMIX = 40100
OID_VIRTUAL_RETURN = 40200
OID_OUTPUT = 60000
OID_MIX = 20000  # 2xxyy: xx = input (0-based), yy = output (0-based)

# Slider ranges in dB. The unit clamps or rejects (E13) values outside its
# real range; adjust here if your firmware differs.
GAIN_RANGES: dict[str, tuple[float, float]] = {
    CAT_INPUT: (-18.0, 24.0),
    CAT_PREMIX: (-100.0, 12.0),
    CAT_VIRTUAL_RETURN: (-100.0, 12.0),
    CAT_OUTPUT: (-100.0, 0.0),
    CAT_MIX: (-100.0, 12.0),
}
GROUP_GAIN_RANGE = (-100.0, 24.0)

# Entities enabled by default; the rest can be enabled in the entity list.
ENABLED_BY_DEFAULT = {CAT_INPUT, CAT_OUTPUT, CAT_VIRTUAL_RETURN}

GROUP_TYPE_GAIN = 6
GROUP_TYPE_MUTE = 12


def candidate_gain_oids(
    inputs: set[int] | None = None, outputs: set[int] | None = None
) -> list[int]:
    """Return the OIDs worth probing for the used inputs/outputs (1-based)."""
    ins = [i for i in range(NUM_INPUTS) if inputs is None or i + 1 in inputs]
    outs = [o for o in range(NUM_OUTPUTS) if outputs is None or o + 1 in outputs]
    oids: list[int] = []
    oids += [OID_INPUT + i for i in ins]
    oids += [OID_PREMIX + i for i in ins]
    oids += [OID_VIRTUAL_RETURN + i for i in range(NUM_VIRTUAL_RETURNS)]
    oids += [OID_OUTPUT + o for o in outs]
    oids += [OID_MIX + i * 100 + o for i in ins for o in outs]
    return oids


def describe_oid(oid: int) -> tuple[str, dict[str, str]]:
    """Return category and name placeholders for an OID."""
    if OID_MIX <= oid < OID_MIX + 10000:
        rel = oid - OID_MIX
        return CAT_MIX, {"input": str(rel // 100 + 1), "output": str(rel % 100 + 1)}
    for base, cat in (
        (OID_INPUT, CAT_INPUT),
        (OID_PREMIX, CAT_PREMIX),
        (OID_VIRTUAL_RETURN, CAT_VIRTUAL_RETURN),
        (OID_OUTPUT, CAT_OUTPUT),
    ):
        if base <= oid < base + 100:
            return cat, {"channel": str(oid - base + 1)}
    raise ValueError(f"Unknown OID {oid}")
