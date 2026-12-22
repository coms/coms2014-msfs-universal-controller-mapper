"""Route controller input through a MappingProfile to simulator actions."""

from __future__ import annotations

import ctypes
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from msfs_mapper.models import (
    ControlKind,
    ControllerSetup,
    FunctionActions,
    MappingProfile,
    PhysicalControl,
    SimAction,
    SimFunction,
)
from msfs_mapper.runtime.inputs import AxisMoved, ButtonChanged, HatMoved, InputEvent

log = logging.getLogger(__name__)

SIM_AXIS_MAX = 16383  # SimConnect AXIS_*_SET events take -16383..16383
AXIS_DEADBAND = 0.002
# In calculator code for an axis, this placeholder is replaced by the axis value (-16383..16383).
AXIS_PLACEHOLDER = "@"


class Executor(Protocol):
    def send(self, action: SimAction, value: int = 0) -> None: ...


class LogExecutor:
    """Dry run: records what would be sent."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, int]] = []

    def send(self, action: SimAction, value: int = 0) -> None:
        text = calculator_code(action, value) if action.type == "calculator" else action.value
        self.sent.append((text, value))
        log.info("would send %s %s", text, value)


def calculator_code(action: SimAction, value: int) -> str:
    return action.value.replace(AXIS_PLACEHOLDER, str(value))


class MobiFlightWasm:
    """Runs RPN calculator code (add-on L:vars, H:events) through the MobiFlight WASM module.

    Plain SimConnect can't execute calculator code. The MobiFlight WASM module, installed into
    the MSFS Community folder with MobiFlight Connector, can: it executes every
    "MF.SimVars.Set.<code>" string written to its "MobiFlight.Command" client data area.
    Writing is fire-and-forget, so without the module installed nothing happens in the sim.
    """

    COMMAND_AREA = "MobiFlight.Command"
    MESSAGE_SIZE = 1024  # the module's fixed command string size
    # Our own ids for this SimConnect connection; any values unused elsewhere on it.
    AREA_ID = 0x4D46
    DEFINITION_ID = 0x4D46

    def __init__(self, sim: Any):
        self._handle = sim.hSimConnect
        dll = sim.dll
        # The library declares these with enum-typed ids we don't use; plain DWORDs are the C ABI.
        dword = ctypes.c_ulong
        dll.MapClientDataNameToID.argtypes = [ctypes.c_void_p, ctypes.c_char_p, dword]
        dll.CreateClientData.argtypes = [ctypes.c_void_p, dword, dword, dword]
        dll.AddToClientDataDefinition.argtypes = [ctypes.c_void_p, dword, dword, dword, ctypes.c_float, dword]
        dll.SetClientData.argtypes = [ctypes.c_void_p, dword, dword, dword, dword, dword, ctypes.c_void_p]
        self._set = dll.SetClientData
        dll.MapClientDataNameToID(self._handle, self.COMMAND_AREA.encode("ascii"), self.AREA_ID)
        # Fails harmlessly when the module already created the area.
        dll.CreateClientData(self._handle, self.AREA_ID, self.MESSAGE_SIZE, 0)
        dll.AddToClientDataDefinition(self._handle, self.DEFINITION_ID, 0, self.MESSAGE_SIZE, 0.0, 0xFFFFFFFF)

    def run(self, code: str) -> None:
        message = f"MF.SimVars.Set.{code}".encode("ascii", "replace")
        if len(message) >= self.MESSAGE_SIZE:
            log.error("calculator code too long (%d bytes), skipped: %s", len(message), code)
            return
        buffer = ctypes.create_string_buffer(message, self.MESSAGE_SIZE)
        self._set(self._handle, self.AREA_ID, self.DEFINITION_ID, 0, 0, self.MESSAGE_SIZE, buffer)


class SimConnectExecutor:
    def __init__(self, sim: Any | None = None, wasm: MobiFlightWasm | None = None):
        if sim is None:
            from SimConnect import SimConnect  # optional dependency

            sim = SimConnect()
        from SimConnect import AircraftEvents

        self._sim = sim
        self._wasm = wasm
        self._events = AircraftEvents(sim)
        self._cache: dict[str, Any] = {}

    def send(self, action: SimAction, value: int = 0) -> None:
        if action.type == "calculator":
            if self._wasm is None:
                log.info("add-on controls go through the MobiFlight WASM module; it must be in "
                         "the MSFS Community folder (installed with MobiFlight Connector)")
                self._wasm = MobiFlightWasm(self._sim)
            self._wasm.run(calculator_code(action, value))
            return
        event = self._cache.get(action.value)
        if event is None:
            event = self._events.find(action.value)
            if event is None:
                log.error("unknown SimConnect event %s", action.value)
                return
            self._cache[action.value] = event
        event(value)


@dataclass
class SharedKnob:
    """A knob whose job depends on a selector switch, or on how often its mode button was pressed."""

    name: str
    control: PhysicalControl
    jobs: dict[str, tuple[str, FunctionActions]] = field(default_factory=dict)  # position -> (function, actions)
    position: str | None = None

    def step(self) -> None:
        order = [p.label for p in self.control.positions if p.label in self.jobs]
        self.position = order[(order.index(self.position) + 1) % len(order)] if self.position in order else order[0]


class Router:
    """Precomputes lookup tables so each input event is a dict hit."""

    def __init__(
        self,
        setup: ControllerSetup,
        mapping: MappingProfile,
        functions: dict[str, SimFunction],
        executor: Executor,
        held: Callable[[int, int], bool] | None = None,
        announce: Callable[[str], None] = log.info,
    ):
        """`held(device, button)` tells where a selector switch already stands; `announce` is told
        what a shared knob does whenever that changes."""
        self.executor = executor
        self._held = held
        self._announce = announce
        self._shared: dict[tuple[int, str], SharedKnob] = {}
        self._turns: dict[tuple[int, int], tuple[SharedKnob, bool]] = {}
        self._selectors: dict[tuple[int, int], tuple[SharedKnob, str]] = {}
        self._cycles: dict[tuple[int, int], SharedKnob] = {}
        self._axes: dict[tuple[int, int], tuple[SimAction, bool]] = {}
        self._buttons: dict[tuple[int, int, bool], SimAction] = {}
        self._hats: dict[tuple[int, int], tuple[SimAction, SimAction]] = {}
        self._last_axis: dict[tuple[int, int], float] = {}

        devices = {d.key: d for d in setup.devices}
        for binding in mapping.bindings:
            device = devices.get(binding.device)
            function = functions.get(binding.function)
            control = next((c for c in device.controls if c.id == binding.control), None) if device else None
            if device is None or function is None or control is None:
                log.warning("skipping stale binding %s/%s", binding.device, binding.control)
                continue
            if device.detected.index < -1:
                continue  # a stock MobiFlight board: only MobiFlight Connector can read it
            if binding.position is not None:
                self._share(device.detected.index, device.detected.name, control, binding.position, function)
            else:
                self._register(device.detected.index, control, function.actions, binding.invert)

    def _share(
        self, index: int, device: str, control: PhysicalControl, position: str, function: SimFunction
    ) -> None:
        knob = self._shared.get((index, control.id))
        if knob is None:
            knob = self._shared[(index, control.id)] = SharedKnob(f"{device} {control.label or control.id}", control)
            self._turns[(index, control.inc_button)] = (knob, True)
            self._turns[(index, control.dec_button)] = (knob, False)
            for p in control.positions:
                if p.button is not None:
                    self._selectors[(index, p.button)] = (knob, p.label)
            if control.cycle_button is not None:
                self._cycles[(index, control.cycle_button)] = knob
        knob.jobs[position] = (function.name, function.actions)

    def _turn(self, device: int, knob: SharedKnob, clockwise: bool) -> None:
        if knob.position is None:  # not moved since we started
            if knob.control.cycle_button is not None:
                knob.step()
            elif self._held:
                knob.position = next((p.label for p in knob.control.positions
                                      if p.button is not None and self._held(device, p.button)), None)
        if knob.position not in knob.jobs:
            return
        actions = knob.jobs[knob.position][1]
        self.executor.send(actions.inc if clockwise else actions.dec)

    def _set_position(self, knob: SharedKnob, position: str | None) -> None:
        if position is None:
            if knob.position is None:
                knob.step()  # where it stood until now
            knob.step()
        else:
            knob.position = position
        job = knob.jobs.get(knob.position)
        self._announce(f"{knob.name}: {job[0] if job else 'nothing on ' + str(knob.position)}")

    def _register(
        self, index: int, control: PhysicalControl, actions: FunctionActions, invert: bool
    ) -> None:
        match control.kind:
            case ControlKind.AXIS:
                self._axes[(index, control.axis)] = (actions.axis, invert)
            case ControlKind.BUTTON:
                self._buttons[(index, control.button, True)] = actions.press
            case ControlKind.SWITCH:
                on = actions.on or actions.press
                off = actions.off or actions.press
                self._buttons[(index, control.on_button, True)] = on
                if control.off_button is not None:
                    self._buttons[(index, control.off_button, True)] = off
                else:  # single-contact switch: releasing the ON contact means OFF
                    self._buttons[(index, control.on_button, False)] = off
            case ControlKind.ENCODER:
                self._buttons[(index, control.inc_button, True)] = actions.inc
                self._buttons[(index, control.dec_button, True)] = actions.dec
            case ControlKind.HAT:
                self._hats[(index, control.hat)] = (actions.inc, actions.dec)

    def handles(self, device: int, button: int) -> bool:
        return (
            (device, button, True) in self._buttons or (device, button, False) in self._buttons
            or (device, button) in self._turns or (device, button) in self._cycles
        )

    def handle(self, event: InputEvent) -> None:
        if isinstance(event, AxisMoved):
            key = (event.device, event.axis)
            target = self._axes.get(key)
            if target is None or abs(event.value - self._last_axis.get(key, 9.0)) < AXIS_DEADBAND:
                return
            self._last_axis[key] = event.value
            action, invert = target
            value = -event.value if invert else event.value
            self.executor.send(action, int(round(value * SIM_AXIS_MAX)))
        elif isinstance(event, ButtonChanged):
            key = (event.device, event.button)
            if event.pressed:
                if key in self._turns:
                    self._turn(event.device, *self._turns[key])
                elif key in self._selectors:
                    self._set_position(*self._selectors[key])
                elif key in self._cycles:
                    self._set_position(self._cycles[key], None)
            action = self._buttons.get((event.device, event.button, event.pressed))
            if action is not None:
                self.executor.send(action)
        elif isinstance(event, HatMoved):
            target = self._hats.get((event.device, event.hat))
            if target is not None and event.y:
                self.executor.send(target[0] if event.y > 0 else target[1])

    def run(self, events: Iterable[InputEvent]) -> None:
        for event in events:
            self.handle(event)
