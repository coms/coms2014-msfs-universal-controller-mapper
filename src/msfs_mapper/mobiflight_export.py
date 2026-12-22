"""Write the automatic mapping into a MobiFlight Connector project, so MobiFlight runs it.

MobiFlight reads USB game controllers as "joysticks" next to its own boards. Exporting hands
every exportable binding to MobiFlight: `msfs-mapper run` then skips those bindings so nothing
is sent twice.

MobiFlight addresses a joystick by a serial like "Bravo Throttle Quadrant / JS-{instance id}".
That id is not derivable from what SDL reports, so it is learned from the imported project:
a device is exportable once MobiFlight has at least one input configured on it. Generated
configs carry GENERATED_TAG in their description; the importer ignores them and every export
replaces them, so exporting and re-importing never feed back into each other.

A board whose knobs were tested on its panel picture is exportable too: its serial comes from the
board itself. An imported .mfproj project is written back as .mfproj, a .mcc as .mcc.

Input names and both file formats follow MobiFlight Connector's source code; the axis value range is
not yet verified, and no exported project has been loaded into MobiFlight itself yet.
"""

from __future__ import annotations

import json
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from msfs_mapper.devices.mobiflight import is_board
from msfs_mapper.mobiflight import GENERATED_TAG
from msfs_mapper.models import (
    Binding,
    ControlKind,
    ControllerSetup,
    MappingProfile,
    MobiFlightImport,
    PhysicalControl,
    SetupDevice,
    SimAction,
    SimFunction,
)
from msfs_mapper.runtime.bridge import AXIS_PLACEHOLDER

MSDATA = "urn:schemas-microsoft-com:xml-msdata"
INSTANCE_TYPE = "MobiFlight.InputConfigItem, MFConnector"
ACTION_TYPE = "MSFS2020CustomInputAction"
# SDL axis index -> MobiFlight/DirectInput axis name (usual HID order: X, Y, Z, Rx, Ry, Rz, sliders).
AXIS_NAMES = ["X", "Y", "Z", "RotationX", "RotationY", "RotationZ", "Slider1", "Slider2"]
# MobiFlight joystick axes report 0..65535; SimConnect axis events take -16384..16383.
AXIS_SCALE = "@ 32768 - 2 /"
AXIS_SCALE_INVERTED = "32768 @ - 2 /"

ET.register_namespace("msdata", MSDATA)


@dataclass
class ExportResult:
    path: Path | None = None
    exported: list[Binding] = field(default_factory=list)
    # Devices MobiFlight has no input on yet, so their joystick id is unknown.
    needs_device_id: list[str] = field(default_factory=list)
    # Bindings MobiFlight can't take (keyboard knob, hats): msfs-mapper run keeps driving them.
    kept: list[Binding] = field(default_factory=list)


def joystick_serials(imported: MobiFlightImport | None) -> dict[str, str]:
    """Device name (lower case) -> MobiFlight joystick serial, learned from the import."""
    serials: dict[str, str] = {}
    for b in imported.bindings if imported else []:
        if "JS-" in b.serial:
            serials.setdefault(b.module.lower(), b.serial)
    return serials


def split(
    setup: ControllerSetup,
    mapping: MappingProfile,
    functions: dict[str, SimFunction],
    imported: MobiFlightImport | None,
) -> ExportResult:
    """Decide which bindings MobiFlight will run. Same answer for exporting and for `run`."""
    serials = joystick_serials(imported)
    devices = {d.key: d for d in setup.devices}
    result = ExportResult()
    missing: set[str] = set()
    for binding in mapping.bindings:
        device = devices.get(binding.device)
        control = _control(device, binding.control)
        function = functions.get(binding.function)
        if (
            device is None or control is None or function is None
            or (device.detected.index < 0 and not is_board(device))  # keyboard: MobiFlight can't see it
            or binding.position is not None  # a shared knob needs us to follow its selector
            or not _inputs(control, function, binding.invert)  # hats
        ):
            result.kept.append(binding)
        elif _serial(device, serials):
            result.exported.append(binding)
        else:
            result.kept.append(binding)
            missing.add(device.detected.name)
    result.needs_device_id = sorted(missing)
    return result


def export_project(
    setup: ControllerSetup,
    mapping: MappingProfile,
    functions: dict[str, SimFunction],
    imported: MobiFlightImport | None,
    target: Path,
) -> ExportResult:
    result = split(setup, mapping, functions, imported)
    if not result.exported:
        return result
    serials = joystick_serials(imported)
    devices = {d.key: d for d in setup.devices}
    configs = []
    for binding in result.exported:
        device = devices[binding.device]
        function = functions[binding.function]
        serial = _serial(device, serials)
        for name, input_type, triggers in _inputs(_control(device, binding.control), function, binding.invert):
            guid = str(uuid.uuid5(
                uuid.NAMESPACE_URL, f"msfs-mapper:{mapping.aircraft_key}:{binding.device}:{input_type}:{name}"))
            configs.append(Config(guid, f"{GENERATED_TAG} {function.name}", serial, name, input_type, triggers))

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    if target.suffix == ".mfproj":
        tmp.write_text(json.dumps(_json_project(imported, target.stem, configs), indent=2), "utf-8")
    else:
        _xml_project(imported, configs).write(tmp, encoding="utf-8", xml_declaration=True)
    tmp.replace(target)
    result.path = target
    return result


def export_path(folder: Path, imported: MobiFlightImport | None, aircraft_title: str) -> Path:
    base = Path(imported.project).stem if imported else "msfs-mapper"
    safe = "".join(c if c.isalnum() or c in " -_" else "_" for c in aircraft_title).strip()
    suffix = ".mfproj" if imported and Path(imported.project).suffix.lower() == ".mfproj" else ".mcc"
    return folder / f"{base} - {safe}{suffix}"


# --------------------------------------------------------------------------- helpers

Trigger = tuple[str, str]  # (element name, command)
GROUPS = {"AnalogInput": "analog", "Encoder": "encoder", "Button": "button"}


@dataclass
class Config:
    """One MobiFlight input configuration, before it is written as XML or JSON."""

    guid: str
    description: str
    serial: str
    name: str
    input_type: str
    triggers: list[Trigger]


def _serial(device: SetupDevice, joysticks: dict[str, str]) -> str | None:
    return device.detected.guid if is_board(device) else joysticks.get(device.detected.name.lower())


def _control(device: SetupDevice | None, control_id: str) -> PhysicalControl | None:
    return next((c for c in device.controls if c.id == control_id), None) if device else None


def _base_project(imported: MobiFlightImport | None) -> ET.Element:
    """The user's project (untouched apart from our configs), or an empty one."""
    if imported and Path(imported.project).is_file():
        try:
            root = ET.parse(imported.project).getroot()
            if root.find("inputs") is None:
                ET.SubElement(root, "inputs")
            return root
        except ET.ParseError:
            pass
    root = ET.Element("MobiflightConnector")
    ET.SubElement(root, "outputs")
    ET.SubElement(root, "inputs")
    return root


def _xml_project(imported: MobiFlightImport | None, configs: list[Config]) -> ET.ElementTree:
    root = _base_project(imported)
    inputs = next(e for e in root if e.tag == "inputs")
    for old in [c for c in inputs if GENERATED_TAG in (c.findtext("description") or "")]:
        inputs.remove(old)
    inputs.extend(_xml_config(c) for c in configs)
    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    return tree


def _json_project(imported: MobiFlightImport | None, name: str, configs: list[Config]) -> dict:
    """The user's .mfproj with our inputs in a config file (a tab in MobiFlight) of their own."""
    project: dict = {"_version": "0.10", "Sim": "msfs", "ConfigFiles": []}
    if imported and Path(imported.project).is_file():
        project = json.loads(Path(imported.project).read_text("utf-8-sig"))
    files = []
    for file in project.get("ConfigFiles") or []:
        items = file.get("ConfigItems") or []
        kept = [i for i in items if GENERATED_TAG not in (i.get("Name") or "")]
        if kept or not items:
            files.append({**file, "ConfigItems": kept})
    files.append({"Label": "msfs-mapper", "ReferenceOnly": False, "EmbedContent": True,
                  "ConfigItems": [_json_config(c) for c in configs]})
    return {**project, "Name": name, "ConfigFiles": files}


def _json_config(config: Config) -> dict:
    name, _, serial = config.serial.rpartition("/ ")
    group: dict = {trigger: {"Command": command, "PresetId": None, "Type": ACTION_TYPE}
                   for trigger, command in config.triggers}
    return {
        GROUPS[config.input_type]: group,
        "Device": {"Type": config.input_type, "Name": config.name},
        "GUID": config.guid, "Active": True, "Name": config.description, "Type": "InputConfigItem",
        "Controller": {"Name": name.strip(), "Serial": serial.strip()},
    }


def _command(action: SimAction) -> str:
    return action.value if action.type == "calculator" else f"(>K:{action.value})"


def _button(index: int) -> str:
    return f"Button {index + 1}"  # MobiFlight numbers joystick buttons from 1


def _inputs(
    control: PhysicalControl, function: SimFunction, invert: bool
) -> list[tuple[str, str, list[Trigger]]]:
    """MobiFlight inputs for one control: (input name, input type, [(trigger, command)])."""
    a = function.actions
    match control.kind:
        case ControlKind.AXIS:
            if a.axis is None:
                return []
            scale = AXIS_SCALE_INVERTED if invert else AXIS_SCALE
            if a.axis.type == "event":
                command = f"{scale} (>K:{a.axis.value})"
            else:  # our "@" is the scaled -16383..16383 value; MobiFlight's is the raw 0..65535
                command = a.axis.value.replace(AXIS_PLACEHOLDER, scale)
            name = AXIS_NAMES[control.axis] if control.axis < len(AXIS_NAMES) else str(control.axis)
            return [(f"Axis {name}", "AnalogInput", [("onChange", command)])]
        case ControlKind.BUTTON:
            name = control.mobiflight_input or _button(control.button)
            return [(name, "Button", [("onPress", _command(a.press))])]
        case ControlKind.ENCODER:
            if control.mobiflight_input:  # a real encoder on a board; the order is MobiFlight's own
                left, right = (a.inc, a.dec) if control.reversed else (a.dec, a.inc)
                return [(control.mobiflight_input, "Encoder", [
                    ("onLeft", _command(left)), ("onLeftFast", _command(left)),
                    ("onRight", _command(right)), ("onRightFast", _command(right))])]
            return [
                (_button(control.inc_button), "Button", [("onPress", _command(a.inc))]),
                (_button(control.dec_button), "Button", [("onPress", _command(a.dec))]),
            ]
        case ControlKind.SWITCH:
            on, off = _command(a.on or a.press), _command(a.off or a.press)
            if control.off_button is None:  # single contact: release means OFF
                return [(_button(control.on_button), "Button", [("onPress", on), ("onRelease", off)])]
            return [
                (_button(control.on_button), "Button", [("onPress", on)]),
                (_button(control.off_button), "Button", [("onPress", off)]),
            ]
    return []


def _xml_config(c: Config) -> ET.Element:
    config = ET.Element("config", guid=c.guid)
    ET.SubElement(config, "active").text = "true"
    ET.SubElement(config, "description").text = c.description
    settings = ET.SubElement(config, "settings", {
        f"{{{MSDATA}}}InstanceType": INSTANCE_TYPE, "serial": c.serial, "name": c.name, "type": c.input_type,
    })
    group = ET.SubElement(settings, GROUPS[c.input_type])
    for trigger, command in c.triggers:
        ET.SubElement(group, trigger, type=ACTION_TYPE, command=command, presetId="")
    ET.SubElement(settings, "preconditions")
    ET.SubElement(settings, "configrefs")
    return config
