"""Async client for the Extron SIS protocol (DMP 64 family) over Telnet.

This module has no Home Assistant dependencies so it can be tested and reused
on its own.

Protocol notes (Extron SIS):
* On connect the unit sends a copyright banner, e.g.
  ``(c) Copyright 2011, Extron Electronics, DMP 64, V1.05, 60-1167-01``
  followed by the date/time. When a password is set, ``Password:`` follows.
* ``Esc 3CV CR`` selects verbose mode 3: responses are tagged and changes made
  elsewhere (front panel, web UI, DSP Configurator, presets) are pushed.
* Gain/mute use object IDs (OIDs): ``Esc G<oid>*<value>AU`` and
  ``Esc M<oid>*<0|1>AU``. Gain values are tenths of a dB offset by 2048
  (2048 = 0.0 dB).
"""

import asyncio
from collections import deque
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import logging
import re
from typing import Any

_LOGGER = logging.getLogger(__name__)

ESC = "\x1b"
CR = "\r"
GAIN_OFFSET = 2048

ERROR_RE = re.compile(r"^E(\d{2})$")
INT_RE = re.compile(r"^[+-]?\d+$")
DS_RE = re.compile(r"^Ds([GMV])(\d+)\*([+-]?\d+)$")
# DMP 64 firmware 1.x meters reply with two fields: DsV40000*0*0000
DSV_RE = re.compile(r"^DsV(\d+)\*([+-]?\d+)\*([+-]?\d+)$")
GRPM_RE = re.compile(r"^GrpmD(\d+)\*([+-]?\d+)$")
RPR_RE = re.compile(r"^Rpr0*(\d+)$")
BANNER_RE = re.compile(
    r"Extron Electronics,\s*([^,\r\n]+?)\s*,\s*V?([\w.\-]+)\s*,\s*(60-\d+-\d+)",
    re.IGNORECASE,
)
NUMBER_AT_END_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*$")
INFO_PREFIX_RE = re.compile(
    r"^(?:Ver\d*\*|Pno|Ipn|Iph|Ipm|Ipa|Inf\d*\*|Pnam\d*\*)\s*", re.IGNORECASE
)
UNSOLICITED_PREFIXES = ("Ds", "Grpm", "Rpr", "Vrb")

# --------------------------------------------------------------------------
# Command allow-list. Every byte sent to the DMP passes through
# ExtronDMPClient.command(), which refuses anything not matching these
# patterns. Configuration commands (saving presets, renaming, network, DSP
# block settings, resets, file operations, ...) can therefore never be sent.
# --------------------------------------------------------------------------
READ_COMMANDS = tuple(
    re.compile(p)
    for p in (
        r"\x1b[0-3]CV\r",  # verbose mode of *this* Telnet session (not stored)
        r"[QqNnIiSs]",  # firmware, part number, information, status (voltages/temp)
        r"\x1b(?:CN|CH|CI|CS)\r",  # read unit name, MAC, IP, subnet
        r"\x1b20STAT\r",  # read internal temperature
        r"\x1b[GMV]\d{5}AU\r?",  # read gain, mute, meter
        r"\r",  # bare CR: ends a command the DMP is still buffering
        r"\x1b[DP]\d{1,2}GRPM\r",  # read group level / group type
        r"\x1b\d{1,2}PNAM\r",  # read preset name
        r"\x1b\d{1,2}N[IO]\r",  # read input/output name
    )
)
CONTROL_COMMANDS = tuple(
    re.compile(p)
    for p in (
        r"\x1bG\d{5}\*\d{1,4}AU\r?",  # set gain
        r"\x1bM\d{5}\*[01]AU\r?",  # set mute
        r"\x1bD\d{1,2}\*[+-]?\d{1,5}GRPM\r",  # set group master level/mute
        r"\d{1,2}\.",  # recall preset
    )
)


def is_read_command(cmd: str) -> bool:
    """Return True if cmd only reads from the DMP."""
    return any(p.fullmatch(cmd) for p in READ_COMMANDS)


def is_allowed_command(cmd: str, allow_control: bool) -> bool:
    """Return True if cmd may be sent (reads always; control if allowed)."""
    return is_read_command(cmd) or (
        allow_control and any(p.fullmatch(cmd) for p in CONTROL_COMMANDS)
    )


DEFAULT_NAME_RE = re.compile(
    r"^(?:input|output|in|out|ingang|uitgang|mic|line)\s*#?\s*\d+$", re.IGNORECASE
)

# Supply rails reported by "S": value key and plausible range in volts.
SUPPLY_RAILS = (
    ("supply_3v3", 2.5, 4.0),
    ("supply_5v", 4.0, 6.0),
    ("supply_neg_5v", -6.0, -4.0),
    ("supply_12v", 9.0, 15.0),
    ("supply_neg_12v", -15.0, -9.0),
)

ERROR_CODES = {
    "E01": "invalid input number",
    "E10": "invalid command",
    "E11": "invalid preset number",
    "E12": "invalid port/output number",
    "E13": "invalid parameter (out of range)",
    "E14": "not valid for this configuration",
    "E17": "system timed out",
    "E22": "busy",
    "E24": "privilege violation",
    "E25": "device not present",
    "E26": "maximum number of connections exceeded",
    "E28": "bad file name or file not found",
}


class DMPError(Exception):
    """Base error for the DMP client."""


class CannotConnect(DMPError):
    """The device could not be reached."""


class InvalidAuth(DMPError):
    """The password was missing or rejected."""


class ConnectionLost(DMPError):
    """The connection dropped while a command was in flight."""


class CommandTimeout(DMPError):
    """The device did not answer in time."""


class CommandNotAllowed(DMPError):
    """The command is not on the allow-list and was not sent."""


class CommandError(DMPError):
    """The device answered with an E-code."""

    def __init__(self, code: str) -> None:
        """Initialize with the E-code."""
        self.code = code
        super().__init__(f"{code}: {ERROR_CODES.get(code, 'unknown error')}")


def raw_to_db(raw: int) -> float:
    """Convert an SIS gain value to dB."""
    return round((raw - GAIN_OFFSET) / 10, 1)


def db_to_raw(db: float) -> int:
    """Convert dB to an SIS gain value."""
    return round(db * 10) + GAIN_OFFSET


def strip_telnet(data: bytes) -> bytes:
    """Remove telnet IAC negotiation sequences."""
    if b"\xff" not in data:
        return data
    out = bytearray()
    i = 0
    while i < len(data):
        byte = data[i]
        if byte == 0xFF and i + 1 < len(data):
            cmd = data[i + 1]
            if cmd == 0xFF:
                out.append(0xFF)
                i += 2
            elif cmd in (0xFB, 0xFC, 0xFD, 0xFE):
                i += 3
            else:
                i += 2
            continue
        out.append(byte)
        i += 1
    return bytes(out)


def visible(text: str) -> str:
    """Show control characters readably (for logs and diagnostics)."""
    return text.replace("\x1b", "<Esc>").replace("\r", "<CR>").replace("\n", "<LF>")


def _any_line(line: str) -> bool:
    return True


def _info_line(line: str) -> bool:
    return not line.startswith(UNSOLICITED_PREFIXES)


def _tag_or_int(tag: str, number: int) -> Callable[[str], bool]:
    """Match a tagged reply (number may be zero-padded, e.g. GrpmD02*) or a bare int."""
    pattern = re.compile(rf"^{tag}0*{number}\*")
    return lambda line: (
        pattern.match(line) is not None or INT_RE.match(line) is not None
    )


def _value_after_star(line: str) -> int:
    return int(line.rsplit("*", 1)[-1])


@dataclass
class DMPInfo:
    """Static information about the unit."""

    model: str | None = None
    firmware: str | None = None
    part_number: str | None = None
    name: str | None = None
    mac: str | None = None
    banner: str = ""


async def read_banner(host: str, port: int = 23, timeout: float = 5.0) -> DMPInfo:
    """Read only the copyright banner (model, firmware); no login, nothing sent."""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout
        )
    except (OSError, TimeoutError) as err:
        raise CannotConnect(f"Cannot connect to {host}:{port}: {err}") from err
    text = ""
    try:
        async with asyncio.timeout(timeout):
            while "password:" not in text.lower() and not BANNER_RE.search(text):
                chunk = await reader.read(1024)
                if not chunk:
                    break
                text += strip_telnet(chunk).decode("latin-1")
    except TimeoutError:
        pass
    finally:
        writer.close()
    info = DMPInfo(banner=text.strip())
    if match := BANNER_RE.search(text):
        info.model, info.firmware, info.part_number = (
            match.group(1).strip() or None,
            match.group(2),
            match.group(3),
        )
    return info


class ExtronDMPClient:
    """Connection to one Extron DMP over Telnet."""

    def __init__(
        self,
        host: str,
        port: int = 23,
        password: str | None = None,
        *,
        timeout: float = 5.0,
        allow_control: bool = False,
    ) -> None:
        """Initialize the client (read-only unless allow_control is True)."""
        self.allow_control = allow_control
        self.host = host
        self.port = port
        self.password = password or None
        self.timeout = timeout
        self.info = DMPInfo()
        self.values: dict[str, Any] = {}
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._pending: tuple[Callable[[str], bool], asyncio.Future[str]] | None = None
        self._closing = False
        self._leftover = b""
        self._on_update: Callable[[str], None] | None = None
        self._on_disconnect: Callable[[], None] | None = None
        # Recent traffic for diagnostics. The password is never recorded: the
        # login exchange does not pass through command() or the read loop.
        self.traffic: deque[str] = deque(maxlen=1000)
        self.capture_raw = False
        self.last_activity = 0.0  # loop time of the last byte sent or received
        self.push_count = 0  # unsolicited change notifications received
        # DMP 64 firmware 1.x only executes "...AU" commands after a CR;
        # newer firmware executes them on "AU". Detected by detect_au_syntax().
        self.au_suffix = ""
        self._t0 = 0.0

    # ------------------------------------------------------------------ setup
    def set_callbacks(
        self,
        on_update: Callable[[str], None] | None,
        on_disconnect: Callable[[], None] | None,
    ) -> None:
        """Register callbacks for value changes and connection loss."""
        self._on_update = on_update
        self._on_disconnect = on_disconnect

    @property
    def connected(self) -> bool:
        """Return True when a logged-in session is active."""
        return (
            self._writer is not None
            and self._read_task is not None
            and not self._read_task.done()
        )

    async def connect(self) -> None:
        """Open the Telnet session, log in and enable verbose mode 3."""
        await self.disconnect()
        self._closing = False
        self._t0 = asyncio.get_running_loop().time()
        self.traffic.append(f"--- connect {self.host}:{self.port}")
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), self.timeout
            )
        except (OSError, TimeoutError) as err:
            raise CannotConnect(
                f"Cannot connect to {self.host}:{self.port}: {err}"
            ) from err

        try:
            await self._login()
        except BaseException:
            self._closing = True
            self._close_transport()
            raise

        self._read_task = asyncio.create_task(
            self._read_loop(), name=f"extron_dmp reader {self.host}"
        )
        try:
            await self.command(f"{ESC}3CV{CR}", lambda line: line.startswith("Vrb"))
        except CommandError as err:
            _LOGGER.warning(
                "Device refused verbose mode 3 (%s); push updates disabled", err
            )
        except DMPError as err:
            await self.disconnect()
            raise CannotConnect(f"No response after login: {err}") from err

    async def _login(self) -> None:
        assert self._reader is not None and self._writer is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        text = ""
        while "password:" not in text.lower():
            remaining = max(deadline - loop.time(), 0)
            # once the banner has started, 1.5 s of silence means: no password
            wait = min(remaining, 1.5) if text.strip() else remaining
            try:
                chunk = await asyncio.wait_for(self._reader.read(1024), wait)
            except TimeoutError:
                if text.strip():
                    break  # banner complete and no password prompt
                raise CannotConnect("No banner received from device") from None
            if not chunk:
                raise CannotConnect("Connection closed by device")
            text += strip_telnet(chunk).decode("latin-1")

        self.info.banner = text.strip()
        if match := BANNER_RE.search(text):
            self.info.model = match.group(1).strip() or None
            self.info.firmware = match.group(2)
            self.info.part_number = match.group(3)

        if "password:" not in text.lower():
            return
        if not self.password:
            raise InvalidAuth("Device asks for a password but none is configured")

        self._writer.write(f"{self.password}{CR}".encode("latin-1"))
        await self._writer.drain()
        reply = b""
        try:
            async with asyncio.timeout(self.timeout):
                while True:
                    chunk = await self._reader.read(1024)
                    if not chunk:
                        raise InvalidAuth("Connection closed after sending password")
                    reply += strip_telnet(chunk)
                    low = reply.decode("latin-1").lower()
                    if (match := re.search(r"login[^\n]*\n", low)) is not None:
                        self._leftover = reply[match.end() :]
                        _LOGGER.debug("Logged in: %r", reply[: match.end()].strip())
                        return
                    if "password:" in low:
                        raise InvalidAuth("Password rejected by device")
        except TimeoutError:
            raise CannotConnect("No reply to password") from None

    async def disconnect(self) -> None:
        """Close the connection without triggering the disconnect callback."""
        self._closing = True
        task, self._read_task = self._read_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._close_transport()

    def abort(self) -> None:
        """Drop the connection; the disconnect callback will fire."""
        if self._writer is not None:
            self._writer.close()

    def _close_transport(self) -> None:
        writer, self._writer = self._writer, None
        self._reader = None
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
        if self._pending is not None and not self._pending[1].done():
            self._pending[1].set_exception(ConnectionLost("Connection closed"))

    # --------------------------------------------------------------- reading
    async def _read_loop(self) -> None:
        assert self._reader is not None
        reader = self._reader
        buf, self._leftover = self._leftover, b""
        try:
            while True:
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    if line := raw.decode("latin-1").strip():
                        self._handle_line(line)
                data = await reader.read(4096)
                if not data:
                    _LOGGER.debug("Connection closed by %s", self.host)
                    break
                self.last_activity = asyncio.get_running_loop().time()
                if self.capture_raw:
                    self._trace("raw", data.decode("latin-1"))
                buf += strip_telnet(data)
        except OSError as err:
            _LOGGER.debug("Read error from %s: %s", self.host, err)
        finally:
            self._close_transport()
            if not self._closing and self._on_disconnect is not None:
                self._on_disconnect()

    def _trace(self, direction: str, text: str) -> None:
        elapsed = asyncio.get_running_loop().time() - self._t0
        self.traffic.append(f"{elapsed:8.3f} {direction} {visible(text)}")

    def _handle_line(self, line: str) -> None:
        _LOGGER.debug("<< %r", line)
        self._parse_notification(line)
        note = "   [unsolicited]"
        pushed = True
        if self._pending is not None:
            predicate, future = self._pending
            if not future.done() and (ERROR_RE.match(line) or predicate(line)):
                future.set_result(line)
                note = ""
                pushed = False
            elif not future.done():
                note = "   [not matched]"
        if pushed and line.startswith(("Ds", "Grpm", "Rpr")):
            self.push_count += 1
        self._trace("<<", line + note)

    def _parse_notification(self, line: str) -> None:
        if match := DSV_RE.match(line):
            oid = int(match.group(1))
            self._store(f"V{oid}", (int(match.group(2)), int(match.group(3))))
        elif match := DS_RE.match(line):
            kind, oid, raw = match.group(1), int(match.group(2)), int(match.group(3))
            if kind == "G":
                self._store(f"G{oid}", raw_to_db(raw))
            elif kind == "M":
                self._store(f"M{oid}", raw != 0)
            else:
                self._store(f"V{oid}", (0, raw))
        elif match := GRPM_RE.match(line):
            self._store(f"GRP{int(match.group(1))}", int(match.group(2)))
        elif match := RPR_RE.match(line):
            self._store("preset", int(match.group(1)))

    def _store(self, key: str, value: Any) -> None:
        if key in self.values and self.values[key] == value:
            return
        self.values[key] = value
        if self._on_update is not None:
            self._on_update(key)

    # -------------------------------------------------------------- commands
    async def command(
        self,
        cmd: str,
        expect: Callable[[str], bool] | None = None,
        timeout: float | None = None,
        *,
        raise_on_error: bool = True,
    ) -> str:
        """Send a command and return the first matching response line."""
        if not is_allowed_command(cmd, self.allow_control):
            _LOGGER.warning("Refused to send non-allowed command %r", cmd)
            raise CommandNotAllowed(
                "Only read and operating commands (gain, mute, group level, "
                "preset recall) are allowed"
                if self.allow_control
                else "Control is disabled; only read commands are allowed"
            )
        if not self.connected or self._writer is None:
            raise ConnectionLost("Not connected")
        async with self._lock:
            if self._writer is None:
                raise ConnectionLost("Not connected")
            future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
            self._pending = (expect or _any_line, future)
            try:
                _LOGGER.debug(">> %r", cmd)
                self._trace(">>", cmd)
                self.last_activity = asyncio.get_running_loop().time()
                self._writer.write(cmd.encode("latin-1"))
                await self._writer.drain()
                async with asyncio.timeout(timeout or self.timeout):
                    line = await future
            except TimeoutError:
                self._trace("!!", "timeout, no matching reply")
                raise CommandTimeout(f"No response to {cmd!r}") from None
            except OSError as err:
                raise ConnectionLost(str(err)) from err
            finally:
                self._pending = None
        if raise_on_error and ERROR_RE.match(line):
            raise CommandError(line)
        return line

    async def send_raw(self, cmd: str, timeout: float = 3.0) -> str | None:
        """Send a raw SIS command; return the reply (or None on no reply)."""
        try:
            return await self.command(cmd, _any_line, timeout, raise_on_error=False)
        except CommandTimeout:
            return None

    async def keepalive(self) -> None:
        """Cheapest harmless read, to keep an idle Telnet session open."""
        await self.command("Q", _info_line, 3.0)

    async def flush(self) -> None:
        """Send a bare CR so the DMP drops/ends anything it is still buffering."""
        with contextlib.suppress(CommandTimeout):
            await self.command(CR, _any_line, 1.0, raise_on_error=False)

    async def detect_au_syntax(self, oid: int, timeout: float = 0.5) -> bool:
        """Find out whether AU commands need a trailing CR on this unit.

        Only read commands are sent. Returns False if neither form is answered.
        """
        for suffix in ("", CR):
            self.au_suffix = suffix
            try:
                await self.get_gain(oid, timeout=timeout)
            except CommandTimeout:
                await self.flush()  # end whatever the DMP buffered
                continue
            except CommandError as err:
                if err.code == "E10":  # invalid command: syntax not understood
                    continue
            _LOGGER.debug("AU commands use suffix %r", suffix)
            return True
        self.au_suffix = ""
        return False

    # gain ---------------------------------------------------------------
    async def get_gain(self, oid: int, timeout: float | None = None) -> float:
        """Read a gain/attenuation in dB."""
        line = await self.command(
            f"{ESC}G{oid}AU{self.au_suffix}", _tag_or_int("DsG", oid), timeout
        )
        value = raw_to_db(_value_after_star(line))
        self._store(f"G{oid}", value)
        return value

    async def set_gain(self, oid: int, db: float) -> float:
        """Set a gain/attenuation in dB."""
        line = await self.command(
            f"{ESC}G{oid}*{db_to_raw(db)}AU{self.au_suffix}", _tag_or_int("DsG", oid)
        )
        value = raw_to_db(_value_after_star(line))
        self._store(f"G{oid}", value)
        return value

    # mute ---------------------------------------------------------------
    async def get_mute(self, oid: int, timeout: float | None = None) -> bool:
        """Read a mute state."""
        line = await self.command(
            f"{ESC}M{oid}AU{self.au_suffix}", _tag_or_int("DsM", oid), timeout
        )
        value = _value_after_star(line) != 0
        self._store(f"M{oid}", value)
        return value

    async def set_mute(self, oid: int, mute: bool) -> bool:
        """Set a mute state."""
        line = await self.command(
            f"{ESC}M{oid}*{int(mute)}AU{self.au_suffix}", _tag_or_int("DsM", oid)
        )
        value = _value_after_star(line) != 0
        self._store(f"M{oid}", value)
        return value

    # meters (experimental) ---------------------------------------------
    async def get_meter(
        self, oid: int, timeout: float | None = None
    ) -> tuple[int, int]:
        """Read a signal meter: (first field, last field) as the unit returns them.

        Single-field replies are returned as (0, value).
        """
        line = await self.command(
            f"{ESC}V{oid}AU{self.au_suffix}", _tag_or_int("DsV", oid), timeout
        )
        if match := DSV_RE.match(line):
            value = (int(match.group(2)), int(match.group(3)))
        else:
            value = (0, _value_after_star(line))
        self._store(f"V{oid}", value)
        return value

    # groups -------------------------------------------------------------
    async def get_group(self, group: int, timeout: float | None = None) -> int:
        """Read a group master (tenths of dB for gain groups, 0/1 for mute)."""
        line = await self.command(
            f"{ESC}D{group}GRPM{CR}", _tag_or_int("GrpmD", group), timeout
        )
        value = _value_after_star(line)
        self._store(f"GRP{group}", value)
        return value

    async def set_group(self, group: int, value: int) -> int:
        """Set a group master."""
        line = await self.command(
            f"{ESC}D{group}*{value}GRPM{CR}", _tag_or_int("GrpmD", group)
        )
        result = _value_after_star(line)
        self._store(f"GRP{group}", result)
        return result

    async def get_group_type(self, group: int, timeout: float | None = None) -> int:
        """Read the type of a group (6 = gain, 12 = mute)."""
        line = await self.command(
            f"{ESC}P{group}GRPM{CR}", _tag_or_int("GrpmP", group), timeout
        )
        return _value_after_star(line)

    # presets ------------------------------------------------------------
    async def recall_preset(self, preset: int) -> None:
        """Recall a preset."""
        await self.command(f"{preset}.", lambda line: line.startswith("Rpr"))
        self._store("preset", preset)

    async def get_preset_name(self, preset: int, timeout: float | None = None) -> str:
        """Read the name of a preset."""
        line = await self.command(f"{ESC}{preset}PNAM{CR}", _info_line, timeout)
        return INFO_PREFIX_RE.sub("", line).strip()

    async def read_channel_names(
        self, kind: str, count: int, timeout: float = 1.0
    ) -> dict[int, tuple[str, bool]]:
        """Read all names of inputs ("I") or outputs ("O").

        Returns {number: (name, is_custom)}. Empty if the unit has no names.
        """
        names: dict[int, tuple[str, bool]] = {}
        for number in range(1, count + 1):
            try:
                name = await self.get_channel_name(kind, number, timeout=timeout)
            except CommandError, CommandTimeout:
                if number == 1:
                    break  # names not supported: don't wait for every channel
                continue
            if name:
                names[number] = (name, not DEFAULT_NAME_RE.match(name))
        return names

    async def get_channel_name(
        self, kind: str, number: int, timeout: float | None = None
    ) -> str | None:
        """Read the name of input ("I") or output ("O") number (1-based).

        Returns None for an empty name. Factory defaults ("Input #03") are
        returned as they are; read_channel_names() tells them apart.
        """
        line = await self.command(f"{ESC}{number}N{kind}{CR}", _info_line, timeout)
        # firmware 1.x: "Nmi01,AirPort-L"; other units may use "Nmi1*Name"
        name = re.sub(r"^Nm[io]\d*[*,]", "", line, flags=re.IGNORECASE).strip()
        return name or None

    # info ---------------------------------------------------------------
    async def get_status(self, timeout: float | None = None) -> dict[str, float]:
        """Read supply voltages and internal temperature (°F) with "S".

        Expected reply: +3.3 V, +5 V, -5 V, +12 V, -12 V rails and the
        temperature in °F (the web interface shows the same six values).
        Anything that does not look like that is rejected.
        """
        line = await self.command("S", _info_line, timeout)
        body = re.sub(r"^[A-Za-z]+\d*\*", "", line)
        numbers = [float(n) for n in re.findall(r"[+-]?\d+(?:\.\d+)?", body)]
        if len(numbers) != len(SUPPLY_RAILS) + 1:
            raise CommandError("E13")
        values = dict(zip((key for key, _, _ in SUPPLY_RAILS), numbers, strict=False))
        if not all(lo <= values[key] <= hi for key, lo, hi in SUPPLY_RAILS):
            raise CommandError("E13")
        if not 0 <= numbers[-1] <= 250:
            raise CommandError("E13")
        values["temperature"] = numbers[-1]
        for key, value in values.items():
            self._store(key, value)
        return values

    async def query_info(self) -> DMPInfo:
        """Read firmware, part number, unit name and MAC address."""
        for attr, cmd in (
            ("firmware", "Q"),
            ("part_number", "N"),
            ("name", f"{ESC}CN{CR}"),
            ("mac", f"{ESC}CH{CR}"),
        ):
            try:
                line = await self.command(cmd, _info_line, 3)
            except (CommandError, CommandTimeout) as err:
                _LOGGER.debug("Info query %r failed: %s", cmd, err)
                continue
            if value := INFO_PREFIX_RE.sub("", line).strip():
                setattr(self.info, attr, value)
        if self.info.mac:
            self.info.mac = self.info.mac.replace("-", ":").lower()
        return self.info
