"""Stereo pair and zone detection from the channel names set in the DMP."""

from dataclasses import dataclass
import re

from .const import OID_INPUT, OID_OUTPUT

# "VersterkerL", "AirPort-L", "Sub R", "Main_Left", "Zaal links". A single L/R
# must be upper case so that e.g. "Subwoofer" is not read as "Subwoofe" + "r".
_SIDE_RE = re.compile(
    r"^(?P<base>.+?)[\s_\-]*(?:(?P<letter>[LR])|(?P<word>(?i:left|right|links|rechts)))$"
)
_LEFT = {"l", "left", "links"}


@dataclass(frozen=True, slots=True)
class StereoPair:
    """Two channels of the same kind that belong together."""

    kind: str  # "input" or "output"
    name: str
    left: int
    right: int

    @property
    def channels(self) -> tuple[int, int]:
        """Left and right channel numbers."""
        return (self.left, self.right)

    @property
    def oids(self) -> tuple[int, int]:
        """Gain/mute object IDs of left and right."""
        base = OID_INPUT if self.kind == "input" else OID_OUTPUT
        return (base + self.left - 1, base + self.right - 1)

    @property
    def unique_suffix(self) -> str:
        """Stable id part, e.g. "output_1_2"."""
        return f"{self.kind}_{self.left}_{self.right}"


def split_side(name: str) -> tuple[str, str] | None:
    """Return (base name, "L"/"R") if the name ends in a left/right marker."""
    if (match := _SIDE_RE.match(name.strip())) is None:
        return None
    side = (match.group("letter") or match.group("word")).casefold()
    base = match.group("base").strip(" -_")
    return (base, "L" if side in _LEFT else "R") if base else None


def find_pairs(kind: str, names: dict[int, str], used: set[int]) -> list[StereoPair]:
    """Pair used, named channels whose names differ only in a left/right marker."""
    sides: dict[str, dict[str, tuple[int, str]]] = {}
    for number in sorted(used):
        if number not in names or (split := split_side(names[number])) is None:
            continue
        base, side = split
        sides.setdefault(base.casefold(), {}).setdefault(side, (number, base))
    return [
        StereoPair(kind, found["L"][1], found["L"][0], found["R"][0])
        for found in sides.values()
        if "L" in found and "R" in found
    ]
