"""Device definition for the companion MobiFlight Mega serial firmware."""

from __future__ import annotations

import re

from msfs_mapper.models import (
    ControlKind,
    DetectedDevice,
    DeviceDefinition,
    MobiFlightImport,
    Panel,
    PanelControl,
    PhysicalControl,
    SetupDevice,
)
from msfs_mapper.runtime.inputs import push_button

PANEL_INDEX = -10  # virtual device indices from here down are MobiFlight boards; SDL starts at 0
# A knob whose purpose nobody wrote down can do any knob job.
ANY_KNOB = ["encoder", "trim", "radio.mhz", "radio.khz"]
# Words on a panel -> what the knob, and the button, next to them is for.
LABEL_ROLES: list[tuple[str, list[str], list[str]]] = [
    (r"com|nav\s*[12]|radio|mhz|khz|freq|stby|standby|swap|xfer|flip|tfr", ["radio.mhz", "radio.khz"], ["radio.swap"]),
    (r"hdg|heading", ["encoder.hdg"], ["autopilot.hdg"]),
    (r"alt|altitude", ["encoder.alt"], ["autopilot.alt"]),
    (r"v/?s|vert\w*", ["encoder.vs"], ["autopilot.vs"]),
    (r"trim", ["trim.pitch"], []),
    (r"flaps?", ["flaps"], []),
    (r"nav", ["radio.mhz", "radio.khz"], ["autopilot.nav"]),
    (r"apr|app|approach", [], ["autopilot.apr"]),
    (r"ap|autopilot|a/p", [], ["autopilot.master"]),
    (r"land\w*", [], ["lights.landing"]),
    (r"taxi", [], ["lights.taxi"]),
    (r"strobe", [], ["lights.strobe"]),
    (r"bcn|beacon", [], ["lights.beacon"]),
    (r"park\w*|p-?brk", [], ["parking_brake"]),
]


def label_roles(label: str, turns: bool) -> list[str] | None:
    """What a printed label says the control is for; None when it says nothing we know."""
    text = label.lower().replace("_", " ")
    for words, knob, button in LABEL_ROLES:
        if re.search(rf"(?<![a-z])(?:{words})(?![a-z])", text):
            return list(knob if turns else button)
    return None


def panel_controls(panel: Panel, taken: set[str] = frozenset()) -> list[PhysicalControl]:
    """The panel's controls a test has confirmed, minus board inputs already in use.

    Buttons behind a shift register or multiplexer can be tested, but our export can't address them.
    """
    chips = tuple(f"{i.name}:" for i in panel.board.inputs if i.kind == "other")
    controls = []
    for c in panel.controls:
        if c.broken:
            continue
        label = c.label or c.encoder or c.push or ""
        if c.kind == "knob" and c.turns and c.encoder not in taken:
            roles = label_roles(f"{c.label} {c.encoder}", turns=True)
            controls.append(PhysicalControl(
                id=c.encoder, kind=ControlKind.ENCODER, label=label, mobiflight_input=c.encoder,
                roles=ANY_KNOB if roles is None else roles, reversed=c.reversed, verified=True))
        if c.push and c.push not in taken and not c.push.startswith(chips):
            controls.append(_push(c, label))
    return controls


def is_knob_push(control: PhysicalControl) -> bool:
    """Pressing a knob: part of the knob, not a button of its own."""
    return control.id.endswith(":push")


def knob_push(knob_id: str, label: str, **fields) -> PhysicalControl:
    # Which knob it belongs to is in the id: a radio knob's push swaps frequencies.
    return PhysicalControl(id=f"{knob_id}:push", kind=ControlKind.BUTTON, label=f"{label} push",
                           roles=["autopilot", "radio.swap"], **fields)


def _push(c: PanelControl, label: str) -> PhysicalControl:
    if c.kind == "knob":
        return knob_push(c.encoder, label, mobiflight_input=c.push, verified=True)
    roles = label_roles(f"{c.label} {c.push}", turns=False)
    return PhysicalControl(id=c.push, kind=ControlKind.BUTTON, label=label, mobiflight_input=c.push,
                           roles=roles or [], verified=True)


def panel_devices(panels: list[Panel], imported: MobiFlightImport | None) -> list[SetupDevice]:
    """MobiFlight boards as devices, offering the knobs and buttons nothing uses yet.

    An input with an action in the user's own project belongs to that project.
    """
    devices = []
    names: set[str] = set()
    for i, panel in enumerate(p for p in panels if p.board.firmware == "mobiflight"):
        board = panel.board
        taken = {b.input for b in (imported.bindings if imported else [])
                 if board.serial and b.serial.endswith(board.serial) and (b.commands or b.function)}
        controls = panel_controls(panel, taken)
        if not controls:
            continue
        name = board.name if board.name not in names else f"{board.name} {board.serial}"
        names.add(name)
        devices.append(SetupDevice(
            # `guid` carries what MobiFlight calls the board in its projects.
            detected=DetectedDevice(index=PANEL_INDEX - i, name=name, guid=f"{board.name}/ {board.serial}"),
            definition=DeviceDefinition(name=name, manufacturer="MobiFlight", vendor_id=0, product_id=0,
                                        controls=controls),
            automatic=True,
        ))
    return devices


def is_board(device: SetupDevice) -> bool:
    return device.detected.index <= PANEL_INDEX


def mega_definition(
    buttons: int = 8, encoders: int = 2, panel: Panel | None = None, pushes: tuple[bool, ...] = (),
) -> DeviceDefinition:
    """`panel` is the tested picture of this Mega, if there is one: it adds labels and drops dead knobs.

    `pushes` says which encoders can be pressed; pressing one is part of that knob.
    """
    if not 0 <= buttons <= 32 or not 0 <= encoders <= 3:
        raise ValueError("MobiFlight Mega supports 0-32 buttons and 0-3 encoders")

    controls = [
        PhysicalControl(
            id=f"button_{index + 1}",
            kind=ControlKind.BUTTON,
            label=f"Button {index + 1}",
            button=index,
        )
        for index in range(buttons)
    ]
    controls.extend(
        PhysicalControl(
            id=f"encoder_{index + 1}",
            kind=ControlKind.ENCODER,
            label=f"Encoder {index + 1}",
            roles=list(ANY_KNOB),
            inc_button=buttons + index * 2,
            dec_button=buttons + index * 2 + 1,
        )
        for index in range(encoders)
    )
    controls.extend(
        knob_push(f"encoder_{index + 1}", f"Encoder {index + 1}", button=push_button(buttons, encoders, index))
        for index, pushed in enumerate(pushes[:encoders]) if pushed
    )
    if panel is not None:
        controls = _with_panel(controls, panel)
    return DeviceDefinition(
        name="MobiFlight Mega (custom serial firmware)",
        manufacturer="MobiFlight",
        vendor_id=0xFFFF,
        product_id=0x0001,
        controls=controls,
    )


def _with_panel(controls: list[PhysicalControl], panel: Panel) -> list[PhysicalControl]:
    """Take ids, labels and purposes from the tested panel; keep our own button numbers."""
    dead = {name for c in panel.controls if c.broken for name in (c.encoder, c.push) if name}
    known = {c.mobiflight_input: c for c in panel_controls(panel)}
    result = []
    for control in controls:
        name = control.label  # "Encoder 1", "Encoder 1 push", "Button 3": the board reader's names
        if name in dead:
            continue
        if tested := known.get(name):
            inc, dec = control.inc_button, control.dec_button
            control = tested.model_copy(update={
                "button": control.button,
                "inc_button": dec if tested.reversed else inc,
                "dec_button": inc if tested.reversed else dec,
            })
        result.append(control)
    return result
