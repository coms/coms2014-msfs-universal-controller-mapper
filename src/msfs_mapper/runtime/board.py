"""Read a MobiFlight board's knobs and buttons directly over USB serial, to test them.

A board with MobiFlight's own firmware lists its inputs by name and then reports every turn and
press by that name (CmdMessenger text: "6,HDG encoder,2;"). Our Mega sketch sends "E,0,1" lines
instead; both are understood. Only one program can hold a serial port, so MobiFlight Connector
must be closed. We only ask questions here: nothing is written to the board's configuration.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from msfs_mapper.models import Board, BoardInput

log = logging.getLogger(__name__)

BAUDRATE = 115200
CONNECT_TIMEOUT = 10.0  # opening the port restarts most boards, which then need ~2 s
ASK_EVERY = 1.0

# CmdMessenger command numbers of the MobiFlight firmware (commandmessenger.h).
ENCODER_CHANGE, BUTTON_CHANGE, GET_INFO, INFO, GET_CONFIG = 6, 7, 9, 10, 12
ANALOG_CHANGE, SHIFTER_CHANGE, MUX_CHANGE = 28, 29, 30
# Device types in a board's configuration (config.h) -> (kind, fields before the name).
INPUT_TYPES = {1: ("button", 1), 2: ("encoder", 2), 8: ("encoder", 3),
               11: ("analog", 2), 18: ("analog", 2), 12: ("other", None), 14: ("other", None)}

# USB ids of the boards MobiFlight Connector supports (its Boards/*.board.json files).
BOARD_USB_IDS = {
    (0x2341, p) for p in (0x0001, 0x0010, 0x0042, 0x0043, 0x0044, 0x0210, 0x0242, 0x0243, 0x8036, 0x8037)
} | {
    (0x2A03, 0x0010), (0x2A03, 0x0042), (0x2A03, 0x0043), (0x1B4F, 0x9206), (0x1A86, 0x7523),
    (0x10C4, 0xEA60), (0x0403, 0x6001), (0x067B, 0x2303), (0x04D9, 0xB534), (0x3343, 0x0042),
    (0x2E8A, 0x000A), (0x2E8A, 0xF00A),
}


class BoardError(RuntimeError):
    pass


@dataclass(frozen=True)
class Turned:
    name: str
    clockwise: bool


@dataclass(frozen=True)
class Pushed:
    name: str
    pressed: bool


@dataclass(frozen=True)
class Moved:
    """An analog input (potentiometer)."""

    name: str
    value: int


BoardEvent = Turned | Pushed | Moved


def list_ports() -> list[tuple[str, str]]:
    """(port, description) of serial ports whose USB id is one MobiFlight supports."""
    from serial.tools import list_ports as ports  # optional dependency: pip install msfs-mapper[sim]

    return [(p.device, p.description or p.device) for p in ports.comports()
            if (p.vid, p.pid) in BOARD_USB_IDS]


def split_fields(command: str) -> list[str]:
    """Split a CmdMessenger command at its commas, honouring backslash escapes."""
    fields = [""]
    escaped = False
    for char in command:
        if escaped:
            fields[-1] += char
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ",":
            fields.append("")
        else:
            fields[-1] += char
    return fields


def parse_config(config: str) -> list[BoardInput]:
    """'8.2.3.1.HDG:1.22.HDG push:' -> the board's inputs. Outputs are left out."""
    inputs = []
    for item in config.split(":"):
        kind_id, _, rest = item.partition(".")
        if not kind_id.isdigit() or int(kind_id) not in INPUT_TYPES:
            continue
        kind, skip = INPUT_TYPES[int(kind_id)]
        parts = rest.split(".", skip) if skip is not None else rest.split(".")
        inputs.append(BoardInput(name=parts[-1], kind=kind))
    return inputs


def _mega_board(buttons: int, encoders: int, push_mask: int = 0) -> Board:
    return Board(name="MobiFlight Mega (mapper firmware)", firmware="msfs-mapper", inputs=[
        *(BoardInput(name=f"Encoder {i + 1}", kind="encoder") for i in range(encoders)),
        *(BoardInput(name=f"Encoder {i + 1} push", kind="button") for i in range(encoders) if push_mask >> i & 1),
        *(BoardInput(name=f"Button {i + 1}", kind="button") for i in range(buttons)),
    ])


class BoardReader:
    def __init__(self, port: str, connection: Any | None = None, clock: Callable[[], float] = time.monotonic):
        if connection is None:
            import serial  # optional dependency: pip install msfs-mapper[sim]

            try:
                connection = serial.Serial(port, baudrate=BAUDRATE, timeout=0.05, write_timeout=2)
            except (serial.SerialException, OSError) as exc:
                raise BoardError(
                    f"could not open {port}: {exc}\n\nClose MobiFlight Connector (and `msfs-mapper run`) "
                    "first: only one program can use the board at a time.") from exc
        self.port = port
        self._serial = connection
        self._clock = clock
        self._buffer = ""

    def connect(self, timeout: float = CONNECT_TIMEOUT) -> Board:
        """Wait until the board has said what it is and which inputs it has."""
        deadline = self._clock() + timeout
        next_ask = 0.0
        info: list[str] | None = None
        while self._clock() < deadline:
            if self._clock() >= next_ask:
                self._write(GET_INFO if info is None else GET_CONFIG)
                next_ask = self._clock() + ASK_EVERY
            for command in self._commands():
                fields = split_fields(command)
                if fields[0] == "READY" and len(fields) in (4, 5) and all(f.isdigit() for f in fields[1:]):
                    return _mega_board(*map(int, fields[2:]))
                if fields[0] != str(INFO):
                    continue
                if len(fields) >= 4:  # type, name, serial, version...
                    if info is None:
                        info = fields
                        next_ask = 0.0
                elif info is not None and (len(fields) == 1 or not fields[1] or re.match(r"\d+\.", fields[1])):
                    config = fields[1] if len(fields) > 1 else ""
                    return Board(name=info[2] or info[1], serial=info[3], inputs=parse_config(config))
        raise BoardError(f"no MobiFlight board answered on {self.port}")

    def events(self) -> Iterator[BoardEvent]:
        """What has been turned or pressed since the last call."""
        for command in self._commands():
            event = parse_event(split_fields(command))
            if event is not None:
                yield event

    def close(self) -> None:
        self._serial.close()

    def _write(self, command: int) -> None:
        self._serial.write(f"{command};".encode("ascii"))

    def _commands(self) -> Iterator[str]:
        try:
            chunk = self._serial.read(max(1, getattr(self._serial, "in_waiting", 0)))
        except OSError as exc:  # pyserial's SerialException is an OSError
            raise BoardError(f"lost the board on {self.port}: {exc}") from exc
        self._buffer += chunk.decode("latin-1")
        # Commands end in an unescaped ";" (MobiFlight) or a newline (our sketch).
        while match := re.match(r"((?:\\.|[^;\n\\])*)[;\n]", self._buffer, re.DOTALL):
            self._buffer = self._buffer[match.end():]
            if command := match.group(1).strip():
                yield command


def parse_event(fields: list[str]) -> BoardEvent | None:
    try:
        match fields:
            case ["E", index, step]:
                return Turned(f"Encoder {int(index) + 1}", int(step) > 0)
            case ["B", index, state]:
                return Pushed(f"Button {int(index) + 1}", state == "1")
            case ["P", index, state]:
                return Pushed(f"Encoder {int(index) + 1} push", state == "1")
            case [command, name, value] if command == str(ENCODER_CHANGE):
                return Turned(name, int(value) >= 2)  # left, left fast, right, right fast
            case [command, name, value] if command == str(BUTTON_CHANGE):
                return Pushed(name, int(value) == 0)  # on press, on release
            case [command, name, value] if command == str(ANALOG_CHANGE):
                return Moved(name, int(value))
            case [command, name, pin, value] if command in (str(SHIFTER_CHANGE), str(MUX_CHANGE)):
                return Pushed(f"{name}:{int(pin)}", int(value) == 0)
    except ValueError:
        log.warning("ignoring malformed board message: %r", fields)
    return None
