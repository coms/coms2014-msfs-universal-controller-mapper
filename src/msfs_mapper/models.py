"""Core data model shared by every stage of the pipeline.

The pipeline is:

    USB devices + setup photo  ->  ControllerSetup   (what hardware is where)
    loaded aircraft            ->  AircraftProfile   (what the checklists need)
    both                       ->  MappingProfile    (which control drives which function)
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Annotated, Any, Literal, get_args

from pydantic import BaseModel, BeforeValidator, Field, field_validator
from pydantic.json_schema import SkipJsonSchema


class ControlKind(str, Enum):
    """How a physical control behaves electrically, which decides what it can drive."""

    AXIS = "axis"          # continuous lever / yoke / pedal
    BUTTON = "button"      # momentary push button
    SWITCH = "switch"      # maintained two-position toggle (on button, optional off button)
    ENCODER = "encoder"    # rotary knob reported as an inc and a dec button
    HAT = "hat"            # 8-way POV hat


class KnobPosition(BaseModel):
    """One of several jobs a shared knob can have, chosen by a selector switch or a mode button."""

    label: str
    roles: list[str] = Field(default_factory=list)
    # Button held down while the selector is in this position; None when `cycle_button` steps through.
    button: int | None = None


class PhysicalControl(BaseModel):
    """One control on a device, addressed by its HID indices."""

    id: str = Field(description="Stable id within the device, e.g. 'gear_lever'")
    kind: ControlKind
    label: str = Field(default="", description="Text printed on or next to the control")
    # Semantic hints the mapper matches against SimFunction.roles, e.g. "gear", "lights.landing".
    roles: list[str] = Field(default_factory=list)
    axis: int | None = None
    button: int | None = None
    on_button: int | None = None
    off_button: int | None = None
    inc_button: int | None = None
    dec_button: int | None = None
    hat: int | None = None
    verified: bool = Field(default=False, description="Indices confirmed with `msfs-mapper learn`")
    # Hidden from the schema Claude fills in: these come from the catalog and from tested panels.
    positions: SkipJsonSchema[list[KnobPosition]] = Field(default_factory=list)
    cycle_button: SkipJsonSchema[int | None] = None
    mobiflight_input: SkipJsonSchema[str] = ""  # input name on a MobiFlight board
    reversed: SkipJsonSchema[bool] = False  # MobiFlight knob wired the other way round


class DeviceDefinition(BaseModel):
    """Catalog entry describing a controller model."""

    name: str
    manufacturer: str = ""
    vendor_id: int
    product_id: int
    # Where this kind of device usually sits; a setup photo can override it.
    default_position: str = "center"
    controls: list[PhysicalControl] = Field(default_factory=list)

    @property
    def usb_id(self) -> str:
        return f"{self.vendor_id:04X}:{self.product_id:04X}"


class DetectedDevice(BaseModel):
    """A game controller found on USB right now."""

    index: int = Field(description="SDL joystick index used to open the device")
    name: str
    vendor_id: int | None = None
    product_id: int | None = None
    num_axes: int = 0
    num_buttons: int = 0
    num_hats: int = 0
    guid: str = ""

    @property
    def usb_id(self) -> str | None:
        if self.vendor_id is None or self.product_id is None:
            return None
        return f"{self.vendor_id:04X}:{self.product_id:04X}"


class SetupDevice(BaseModel):
    """A detected device joined with its catalog definition and physical placement."""

    detected: DetectedDevice
    definition: DeviceDefinition | None = None
    position: str = "center"
    # Added by the app rather than found on USB (tested panels, the keyboard as a radio knob).
    # Left out of the fingerprint, so such a device never orphans a saved mapping.
    automatic: bool = False

    @property
    def key(self) -> str:
        return self.detected.usb_id or self.detected.name

    @property
    def controls(self) -> list[PhysicalControl]:
        return self.definition.controls if self.definition else []


class ControllerSetup(BaseModel):
    devices: list[SetupDevice] = Field(default_factory=list)

    def fingerprint(self) -> str:
        """Identifies a hardware combination so mappings can be reused across sessions."""
        return "+".join(sorted(d.key for d in self.devices if not d.automatic))


# ---------------------------------------------------------------------------
# Simulator side
# ---------------------------------------------------------------------------


class SimAction(BaseModel):
    """Something the bridge sends to the sim."""

    type: Literal["event", "calculator"] = "event"
    # For type=event: a SimConnect key event name, e.g. "GEAR_UP".
    # For type=calculator: RPN calculator code, e.g. "(>H:A320_Neo_MFD_BTN_CSTR_1)"; on an axis,
    # "@" stands for the axis value -16383..16383. Runs through the MobiFlight WASM module.
    value: str


class FunctionActions(BaseModel):
    """How a function is driven from each kind of physical control. Unset = not supported."""

    axis: SimAction | None = None
    press: SimAction | None = None       # button / switch toggling
    on: SimAction | None = None          # switch to ON position
    off: SimAction | None = None         # switch to OFF position
    inc: SimAction | None = None         # encoder clockwise / hat up
    dec: SimAction | None = None         # encoder counter-clockwise / hat down

    def supports(self, kind: ControlKind) -> bool:
        match kind:
            case ControlKind.AXIS:
                return self.axis is not None
            case ControlKind.SWITCH:
                return (self.on is not None and self.off is not None) or self.press is not None
            case ControlKind.BUTTON:
                return self.press is not None
            case ControlKind.ENCODER | ControlKind.HAT:
                return self.inc is not None and self.dec is not None
        return False


def _bands(value: Any) -> Any:
    """Allow a single number where a [lowest, highest] pair is meant."""
    if not isinstance(value, dict):
        return value
    return {k: (v, v) if isinstance(v, (int, float)) else v for k, v in value.items()}


def _on_off(value: Any) -> Any:
    """YAML 1.1 reads bare on / off as booleans."""
    return {True: "on", False: "off"}[value] if isinstance(value, bool) else value


# SimConnect variable -> [lowest, highest] value; all must hold.
Conditions = Annotated[dict[str, tuple[float, float]], BeforeValidator(_bands)]
StepState = Annotated[
    Literal["on", "off", "up", "down", "full", "idle", "lean", "takeoff", "airborne"],
    BeforeValidator(_on_off),
]


class SimFunction(BaseModel):
    """An aircraft function a pilot needs a control for (gear, landing lights, throttle 1...)."""

    id: str
    name: str
    roles: list[str] = Field(default_factory=list)
    # Preferred control kinds, best first. A maintained switch is the natural fit for lights.
    preferred_kinds: list[ControlKind] = Field(default_factory=list)
    actions: FunctionActions
    # How the sim shows each state a checklist can ask for; a ":n" suffix means every engine.
    # Not in the schema Claude fills in, so it can't invent variables.
    states: SkipJsonSchema[dict[StepState, Conditions]] = Field(default_factory=dict)


class ChecklistItem(BaseModel):
    challenge: str
    response: str = ""
    function: str | None = Field(default=None, description="SimFunction id this step operates")
    state: StepState | None = Field(default=None, description=(
        "State `function` is in once this step is done, from the states the catalog lists for it. "
        "Null for checks, 'as required' and anything else that state alone does not prove done"))
    # When the step counts as done, if `state` can't say it. Also not in the schema Claude fills in.
    when: SkipJsonSchema[Conditions] = Field(default_factory=dict)
    # Tick from the sim only after the previous step for the same function or variable is ticked
    # (pump ON, then pump OFF).
    after_previous: SkipJsonSchema[bool] = False


Phase = Literal[
    "before_start", "engine_start", "after_start", "taxi", "run_up", "before_takeoff", "takeoff",
    "climb", "cruise", "descent", "approach", "landing", "after_landing", "shutdown",
]
PHASES: tuple[str, ...] = get_args(Phase)  # in flight order


class Checklist(BaseModel):
    phase: Phase
    items: list[ChecklistItem]


class AircraftInfo(BaseModel):
    """What the sim tells us about the loaded aircraft."""

    title: str
    atc_model: str = ""
    atc_type: str = ""
    category: str = ""  # SimConnect CATEGORY: Airplane / Helicopter / Glider
    engine_type: int | None = None  # 0 piston, 1 jet, 2 none, 3 helo turbine, 5 turboprop
    engine_count: int = 1
    retractable_gear: bool = False
    flaps_positions: int = 0

    @property
    def key(self) -> str:
        return "".join(c.lower() if c.isalnum() else "-" for c in self.title).strip("-")


class AircraftMatch(BaseModel):
    """Which loaded aircraft a plane file is for. Unset fields match anything."""

    title: str = Field(description="Regular expression searched in the title and ATC model, ignoring case")
    engine_type: int | None = None
    engine_count: int | None = None
    retractable_gear: bool | None = None

    @field_validator("title")
    @classmethod
    def _valid_regex(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"not a valid regular expression: {exc}") from exc
        return value

    def matches(self, aircraft: AircraftInfo) -> bool:
        return (
            self.engine_type in (None, aircraft.engine_type)
            and self.engine_count in (None, aircraft.engine_count)
            and self.retractable_gear in (None, aircraft.retractable_gear)
            and re.search(self.title, f"{aircraft.title} {aircraft.atc_model}", re.IGNORECASE) is not None
        )


class AircraftModel(BaseModel):
    """A plane model's file in the aircraft library: its own checklists on top of a template."""

    id: str = Field(pattern=r"^[a-z0-9_]+$")
    name: str
    template: str = Field(description="Checklist template for the phases this file does not have")
    match: AircraftMatch
    replace_functions: dict[str, str] = Field(default_factory=dict)
    sources: list[str] = Field(default_factory=list)
    checklists: list[Checklist] = Field(default_factory=list)


class AircraftProfile(BaseModel):
    """Which functions matter for this aircraft and in what priority order."""

    aircraft: AircraftInfo
    template: str = Field(description="Checklist template id the profile was built from")
    # Function ids, highest priority first. Axis functions in cockpit order (left to right).
    functions: list[str]
    checklists: list[Checklist] = Field(default_factory=list)
    # Aircraft-specific functions (e.g. add-on L:var/H:event controls) not in the base catalog.
    custom_functions: list[SimFunction] = Field(default_factory=list)
    notes: str = ""


class Binding(BaseModel):
    device: str = Field(description="SetupDevice.key")
    control: str = Field(description="PhysicalControl.id")
    function: str = Field(description="SimFunction id")
    invert: bool = False
    locked: bool = Field(default=False, description="User-pinned; never changed by re-mapping")
    reason: str = ""
    position: str | None = Field(default=None, description="KnobPosition.label, on a shared knob")


class ExternalBinding(BaseModel):
    """An input another tool (MobiFlight) already drives. We leave its function alone."""

    source: Literal["mobiflight"] = "mobiflight"
    module: str = Field(description="MobiFlight module or joystick name")
    serial: str = ""
    input: str = Field(description="Input name inside the module, e.g. 'Gear switch'")
    input_type: str = ""
    description: str = ""
    commands: list[str] = Field(default_factory=list, description="Raw MobiFlight action code")
    function: str | None = Field(default=None, description="Recognised SimFunction id")
    # Holds a position (toggle switch with an on-release action, analog lever). Such inputs can
    # fight a second control for the same function. Unknown counts as maintained, to be safe.
    maintained: bool = True
    # Set when the input is a button on a joystick we also read, so we don't bind it twice.
    usb_device: str | None = None
    button: int | None = None


class MobiFlightImport(BaseModel):
    project: str = Field(description="Path of the imported .mcc or .mfproj file")
    bindings: list[ExternalBinding] = Field(default_factory=list)
    # Also map functions of momentary MobiFlight inputs (buttons, knobs) to our own momentary
    # controls. Functions of maintained inputs (switches, levers) are never doubled.
    allow_shared: bool = False

    def handled_functions(self) -> set[str]:
        return {b.function for b in self.bindings if b.function}

    def exclusive_functions(self) -> set[str]:
        """Functions only MobiFlight may drive."""
        return {
            b.function for b in self.bindings
            if b.function and (b.maintained or not self.allow_shared)
        }

    def shared_functions(self) -> set[str]:
        """Functions we may also map, but only to buttons, knobs and hats."""
        return self.handled_functions() - self.exclusive_functions()


class KeyboardKnob(BaseModel):
    """A rotary knob on the keyboard that sends key presses (usually Volume Up / Down / Mute)."""

    enabled: bool = False
    name: str = "Keyboard knob"
    keys: str = Field(default="volume", description="Key preset id, see runtime.keyboard.KEY_PRESETS")
    # What the knob should drive: a role from the function catalog, or "encoder" to let the mapper pick.
    knob_role: str = "encoder"
    # Role for pressing the knob, or None to leave the press key alone (e.g. keep Mute working).
    press_role: str | None = None
    # Tune the radio with these keys when no MobiFlight panel or selector knob can.
    radio_fallback: bool = True
    # Swallow the keys while they drive the sim, so Windows volume doesn't change as you turn.
    suppress: bool = True


class Settings(BaseModel):
    # Write each automatic mapping into a MobiFlight project so MobiFlight runs it.
    export_mobiflight: bool = True
    export_folder: str | None = Field(default=None, description="Default: <home>/mobiflight")


class MappingProfile(BaseModel):
    aircraft_key: str
    setup_fingerprint: str
    bindings: list[Binding] = Field(default_factory=list)
    unassigned_functions: list[str] = Field(default_factory=list)
    # Functions MobiFlight handles; shown alongside our own bindings, never routed by us.
    external: list[ExternalBinding] = Field(default_factory=list)
    external_shared: bool = Field(default=False, description="MobiFlightImport.allow_shared when built")
    source: Literal["heuristic", "ai", "user"] = "heuristic"
    # The knobs available when this was built; a change (a panel tested, a knob marked broken)
    # re-plans them without starting the whole mapping over.
    knobs: str = ""


# ---------------------------------------------------------------------------
# Tested MobiFlight panels
# ---------------------------------------------------------------------------


class BoardInput(BaseModel):
    """An input a MobiFlight board says it has."""

    name: str
    kind: Literal["encoder", "button", "analog", "other"]


class Board(BaseModel):
    name: str
    serial: str = ""
    firmware: Literal["mobiflight", "msfs-mapper"] = "mobiflight"
    inputs: list[BoardInput] = Field(default_factory=list)


class PanelControl(BaseModel):
    """A knob or button on the picture of a panel, and which board input it turned out to be."""

    label: str = ""
    kind: Literal["knob", "button"] = "knob"
    # Centre and radius as fractions of the picture's width (x, radius) and height (y).
    x: float = 0.5
    y: float = 0.5
    radius: float = 0.03
    expects: str = Field(default="", description="The input this must be, when there is no picture")
    encoder: str | None = None
    reversed: bool = False
    push: str | None = Field(default=None, description="Button input: the knob's push, or the button")
    tested_right: bool = False
    tested_left: bool = False
    no_push: bool = False
    skipped: bool = False
    broken: bool = Field(default=False, description="Marked not operable; never mapped")

    @property
    def turns(self) -> bool:
        return self.encoder is not None and self.tested_right and self.tested_left


class Panel(BaseModel):
    board: Board
    photo: str = Field(default="", description="File name of the picture, next to the panel file")
    controls: list[PanelControl] = Field(default_factory=list)

    @property
    def id(self) -> str:
        raw = self.board.serial or self.board.name
        return "".join(c.lower() if c.isalnum() else "-" for c in raw).strip("-") or "panel"
