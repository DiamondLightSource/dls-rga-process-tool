"""MKS RGA ASCII protocol: framing, tokenizing and reply parsing.

Commands go out as one ASCII line ending CR LF. Every message from the sensor
(command replies and asynchronous notifications alike) ends with CR CR and is
made up of CR LF separated lines.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

TERMINATOR = b"\r\r"
CLIENT_PROTOCOL = (1, 8)  # revision this client was written against

_TOKEN = re.compile(r'"([^"]*)"|(\S+)')


def tokenize(line: str) -> list[str]:
    """Split on whitespace, keeping double-quoted items (without quotes) whole."""
    return [m[1] if m[1] is not None else m[2] for m in _TOKEN.finditer(line)]


def quote(item: str) -> str:
    """Quote a command parameter if it contains whitespace."""
    return f'"{item}"' if not item or any(c.isspace() for c in item) else item


def encode_command(*items: str | int | float) -> bytes:
    return (" ".join(quote(str(i)) for i in items) + "\r\n").encode("ascii")


class FrameDecoder:
    """Accumulate bytes across reads and yield complete CR CR frames."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        self._buf += data
        frames: list[bytes] = []
        while (end := self._buf.find(TERMINATOR)) >= 0:
            frames.append(bytes(self._buf[:end]))
            del self._buf[: end + len(TERMINATOR)]
        return frames

    @property
    def residual(self) -> bytes:
        """Bytes received after the last complete frame (a partial message)."""
        return bytes(self._buf)


@dataclass
class Message:
    """One decoded frame.

    ``name`` is the first token. For command replies ``status`` is ``OK`` or
    ``ERROR``; for notifications it is ``None`` and ``args`` holds the rest of
    the first line. ``body`` holds the tokenized non-blank following lines.
    """

    name: str
    status: str | None
    args: list[str]
    body: list[list[str]]
    raw: bytes = field(repr=False)

    @property
    def ok(self) -> bool:
        return self.status == "OK"

    def fields(self) -> dict[str, str]:
        """Body lines as ``key -> first value`` (``Info``, ``SensorState``...)."""
        return {row[0]: (row[1] if len(row) > 1 else "") for row in self.body if row}

    def fields_full(self) -> dict[str, list[str]]:
        return {row[0]: row[1:] for row in self.body if row}

    @property
    def error(self) -> str:
        """Human readable error text for an ERROR reply (preserved verbatim)."""
        f = self.fields()
        extra = [
            " ".join(r)
            for r in self.body
            if r and r[0] not in ("Number", "Description")
        ]
        text = f"{self.name} ERROR {f.get('Number', '?')}: {f.get('Description', '')}"
        return text + ("".join(f"; {e}" for e in extra))


def parse_frame(frame: bytes) -> Message:
    text = frame.decode("ascii", errors="replace")
    rows = [r for ln in re.split(r"\r\n|\r|\n", text) if (r := tokenize(ln))]
    if not rows:
        return Message("", None, [], [], frame)
    first, body = rows[0], rows[1:]
    name, rest = first[0], first[1:]
    status = rest[0] if rest and rest[0] in ("OK", "ERROR") else None
    args = rest[1:] if status else rest
    return Message(name, status, args, body, frame)


def is_reply(msg: Message, command: str) -> bool:
    return msg.status is not None and msg.name == command


# ------------------------------------------------------------- reply parsing


@dataclass
class Greeting:
    kind: str
    revision: tuple[int, ...]
    min_compat: tuple[int, ...]

    @property
    def compatible(self) -> bool:
        return self.min_compat <= CLIENT_PROTOCOL


def _ver(s: str) -> tuple[int, ...]:
    return tuple(int(x) for x in s.split(".") if x.isdigit())


def parse_greeting(msg: Message) -> Greeting:
    if msg.name != "MKSRGA":
        raise ValueError(f"not an MKS RGA greeting: {msg.raw[:60]!r}")
    f = msg.fields()
    return Greeting(
        msg.args[0] if msg.args else "?",
        _ver(f.get("Protocol_Revision", "0")),
        _ver(f.get("Min_Compatibility", "0")),
    )


@dataclass
class SensorEntry:
    state: str
    serial: str
    name: str


def parse_sensors(msg: Message) -> list[SensorEntry]:
    out: list[SensorEntry] = []
    for row in msg.body:
        if row[:2] == ["State", "SerialNumber"]:
            continue
        if len(row) >= 2:
            out.append(SensorEntry(row[0], row[1], row[2] if len(row) > 2 else ""))
    return out


@dataclass
class DetectorProfile:
    name: str
    factor: float
    voltage: float


def parse_detector_info(msg: Message) -> list[DetectorProfile]:
    """Rows of DetectorInfo; the in-use calibration is Factor1/Voltage1."""
    out: list[DetectorProfile] = []
    for row in msg.body:
        if row[0] in ("SourceIndex", "Name") or len(row) < 5:
            continue
        try:
            out.append(DetectorProfile(row[0], float(row[3]), float(row[4])))
        except ValueError:
            continue
    return out


def parse_filament(msg: Message) -> dict[str, str]:
    """Normalise FilamentInfo replies and FilamentStatus notifications."""
    f = msg.fields()
    if msg.name == "FilamentStatus":
        f["ActiveFilament"] = msg.args[0] if msg.args else "?"
        f["SummaryState"] = msg.args[1] if len(msg.args) > 1 else "?"
    return f


def parse_multiplier(msg: Message) -> dict[str, str]:
    """Normalise MultiplierInfo replies and MultiplierStatus notifications.

    The manual spells the notification ``MutliplierStatus``; accept both.
    """
    f = msg.fields()
    if msg.name in ("MultiplierStatus", "MutliplierStatus") and msg.args:
        f["MultiplierOn"] = "Yes" if msg.args[0].lower() == "on" else "No"
    return f
