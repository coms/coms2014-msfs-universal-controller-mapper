import json
import xml.etree.ElementTree as ET

import pytest

from msfs_mapper.devices.mobiflight import mega_definition, panel_controls
from msfs_mapper.mapping.ai_mapper import ProposedBinding, ProposedMapping
from msfs_mapper.mapping.engine import control_names, functions_for
from msfs_mapper.mapping.knobs import RADIO_FUNCTIONS
from msfs_mapper.mobiflight import MobiFlightError, parse_project
from msfs_mapper.models import (
    AircraftInfo, Board, BoardInput, DetectedDevice, ExternalBinding, KeyboardKnob, MobiFlightImport, Panel,
    PanelControl, SetupDevice)
from msfs_mapper.pipeline import Mapper
from msfs_mapper.profiles.store import Store
from msfs_mapper.runtime.bridge import LogExecutor, Router
from msfs_mapper.runtime.inputs import ButtonChanged
from msfs_mapper.runtime.keyboard import DEC, HOLD, INC, KEYBOARD_INDEX, PRESS, KnobDecoder

from conftest import ALPHA, BRAVO, PEDALS, fake_claude

C172 = AircraftInfo(title="Cessna 172 Skyhawk", engine_type=0)
BRAVO_KEY = "294B:1901"
VOLUME_UP, VOLUME_DOWN, MUTE = 0xAF, 0xAE, 0xAD


def knob(label, encoder, push=None, **extra):
    return PanelControl(label=label, encoder=encoder, push=push, tested_right=True, tested_left=True,
                        no_push=push is None, **extra)


def radio_box(*controls, serial="SN-1", name="Radio box"):
    return Panel(board=Board(name=name, serial=serial), controls=list(controls))


def plan(tmp_path, *panels, devices=(ALPHA, BRAVO, PEDALS), imported=None, keyboard=None, extra=(),
         aircraft=C172):
    mapper = Mapper(Store(tmp_path))
    for panel in panels:
        mapper.store.save_panel(panel)
    if imported:
        mapper.store.save_mobiflight(imported)
    if keyboard:
        mapper.store.save_keyboard(keyboard)
    setup = mapper.setup(list(devices), extra)
    profile = mapper.aircraft_profile(aircraft)
    mapping = mapper.mapping(setup, profile)
    return mapper, setup, profile, mapping, {
        b.function: (b.device, b.control, b.position) for b in mapping.bindings}


# ---------------------------------------------------------------- where the radio goes


def test_mobiflight_gets_the_radio_on_two_different_knobs(tmp_path):
    box = radio_box(knob("COM kHz", "ENC1", push="BTN1"), knob("COM MHz", "ENC2"))
    *_, m = plan(tmp_path, box)
    assert m["com1_mhz"] == ("Radio box", "ENC2", None)  # labels decide, not the order
    assert m["com1_khz"] == ("Radio box", "ENC1", None)
    assert m["com1_swap"] == ("Radio box", "ENC1:push", None)
    # The Bravo selector keeps the autopilot knobs, and its spare positions tune NAV 1.
    assert m["heading_bug"] == (BRAVO_KEY, "ap_knob", "HDG")
    assert m["ap_altitude_select"] == (BRAVO_KEY, "ap_knob", "ALT")
    assert m["ap_vs_select"] == (BRAVO_KEY, "ap_knob", "VS")
    assert m["nav1_mhz"] == (BRAVO_KEY, "ap_knob", "IAS")


def test_one_mobiflight_knob_is_not_enough_so_the_bravo_is_shared(tmp_path):
    *_, m = plan(tmp_path, radio_box(knob("", "ENC1")))
    assert m["com1_mhz"] == (BRAVO_KEY, "ap_knob", "IAS") and m["com1_khz"] == (BRAVO_KEY, "ap_knob", "CRS")
    assert m["com1_swap"] == (BRAVO_KEY, "ap_rev", None)
    assert m["heading_bug"] == ("Radio box", "ENC1", None)  # still used for what the aircraft needs


def test_without_mobiflight_or_bravo_the_keyboard_tunes(tmp_path):
    _, setup, _, mapping, m = plan(tmp_path, devices=(ALPHA, PEDALS))
    assert m["com1_mhz"] == ("Keyboard knob", "knob", "MHz") and m["com1_khz"] == ("Keyboard knob", "knob", "kHz")
    assert m["com1_swap"] == ("Keyboard knob", "knob_hold", None)
    assert m["heading_bug"] == ("Keyboard knob", "knob", "HDG")
    assert "Keyboard" not in setup.fingerprint()  # saved mappings of this hardware stay valid

    *_, mapping, m = plan(tmp_path / "off", devices=(ALPHA, PEDALS), keyboard=KeyboardKnob(radio_fallback=False))
    assert not set(m) & set(RADIO_FUNCTIONS)
    assert {"com1_mhz", "com1_khz", "com1_swap"} <= set(mapping.unassigned_functions)
    assert "nav1_mhz" not in mapping.unassigned_functions


def test_keyboard_set_up_for_something_else_is_left_alone(tmp_path):
    *_, m = plan(tmp_path, devices=(ALPHA, PEDALS), keyboard=KeyboardKnob(enabled=True, knob_role="trim.pitch"))
    assert "com1_mhz" not in m


def test_custom_mega_tunes_with_its_two_encoders(tmp_path):
    mega = SetupDevice(detected=DetectedDevice(index=3, name="Mega"), definition=mega_definition(4, 2))
    *_, m = plan(tmp_path, extra=[mega])
    assert {m["com1_mhz"][:2], m["com1_khz"][:2]} == {("Mega", "encoder_1"), ("Mega", "encoder_2")}
    assert m["com1_swap"][0] == "Mega"


def test_custom_mega_swaps_with_the_push_of_its_khz_knob(tmp_path):
    mega = SetupDevice(detected=DetectedDevice(index=3, name="Mega"),
                       definition=mega_definition(0, 2, pushes=(True, True)))
    *_, m = plan(tmp_path, extra=[mega])
    assert m["com1_swap"][:2] == ("Mega", f"{m['com1_khz'][1]}:push")


# ---------------------------------------------------------------- the rest of the panel


def test_other_knobs_go_to_what_the_checklist_and_labels_ask_for(tmp_path):
    box = radio_box(knob("COM MHz", "E1"), knob("COM kHz", "E2"), knob("ALT", "E3"), knob("", "E4"))
    *_, m = plan(tmp_path, box, devices=(PEDALS,))
    assert m["elevator_trim"][:2] == ("Radio box", "E4")  # the 172 checklist sets the trim
    assert m["ap_altitude_select"][:2] == ("Radio box", "E3")


def test_knobs_marked_not_operable_or_half_tested_are_never_mapped(tmp_path):
    dead = knob("COM MHz", "ENC2", push="BTN2")
    dead.broken = True
    half = PanelControl(label="COM MHz", encoder="ENC3", tested_right=True)
    *_, m = plan(tmp_path, radio_box(knob("COM kHz", "ENC1"), dead, half))
    assert m["com1_mhz"][0] == BRAVO_KEY
    assert not {"ENC2", "ENC2:push", "ENC3"} & {control for _, control, _ in m.values()}


def test_knobs_the_users_project_uses_are_not_taken(tmp_path):
    imported = MobiFlightImport(project="x.mcc", bindings=[
        ExternalBinding(module="Radio box", serial="Radio box/ SN-1", input="ENC1", input_type="Encoder",
                        maintained=False, commands=["(>L:SOMETHING)"]),
        ExternalBinding(module="Other", serial="Other/ SN-2", input="ENC2", commands=["(>L:X)"])])
    *_, m = plan(tmp_path, radio_box(knob("A", "ENC1"), knob("B", "ENC2")), imported=imported)
    assert "ENC1" not in {c for _, c, _ in m.values()} and "ENC2" in {c for _, c, _ in m.values()}


def test_buttons_behind_a_shift_register_are_not_exported():
    panel = radio_box(knob("COM MHz", "ENC1", push="IS1:4"))
    panel.board.inputs = [BoardInput(name="ENC1", kind="encoder"), BoardInput(name="IS1", kind="other")]
    assert [c.id for c in panel_controls(panel)] == ["ENC1"]


def test_newly_tested_panel_replans_a_saved_mapping_but_keeps_the_rest(tmp_path):
    mapper, setup, profile, before, m = plan(tmp_path)
    before.source = "ai"
    lights = next(b for b in before.bindings if b.function == "landing_lights")
    lights.reason = "Claude said so"
    mapper.store.save_mapping(before)
    mapper.store.save_panel(radio_box(knob("COM MHz", "ENC1"), knob("COM kHz", "ENC2")))
    after = mapper.mapping(mapper.setup([ALPHA, BRAVO, PEDALS]), profile)
    assert next(b for b in after.bindings if b.function == "com1_mhz").device == "Radio box"
    assert next(b for b in after.bindings if b.function == "landing_lights").reason == "Claude said so"
    assert after.source == "ai"


def test_saved_mapping_recovers_when_a_control_was_renamed(tmp_path):
    mapper, setup, profile, saved, _ = plan(tmp_path)
    next(b for b in saved.bindings if b.function == "ap_disconnect").control = "yoke_left_red"
    next(b for b in saved.bindings if b.function == "beacon").reason = "kept"
    mapper.store.save_mapping(saved)
    after = {b.function: b for b in mapper.mapping(setup, profile).bindings}
    assert after["ap_disconnect"].control == "yoke_right_red" and after["beacon"].reason == "kept"


def test_claude_cannot_move_the_planned_knobs(tmp_path):
    claude, _ = fake_claude(ProposedMapping(bindings=[
        ProposedBinding(device=BRAVO_KEY, control="ap_knob", function="elevator_trim", reason=""),
        ProposedBinding(device=BRAVO_KEY, control="trim_wheel", function="com1_mhz", reason=""),
        ProposedBinding(device=BRAVO_KEY, control="toggle_1", function="pitot_heat", reason="")]))
    mapper = Mapper(Store(tmp_path))
    setup = mapper.setup([ALPHA, BRAVO, PEDALS])
    profile = mapper.aircraft_profile(C172)
    mapper.claude = claude
    m = {b.function: (b.control, b.position) for b in mapper.mapping(setup, profile).bindings}
    assert m["com1_mhz"] == ("ap_knob", "IAS") and m["heading_bug"] == ("ap_knob", "HDG")
    assert m["elevator_trim"][0] != "ap_knob" and m["pitot_heat"] == ("toggle_1", None)


def test_checklist_names_the_radio_control(tmp_path):
    _, setup, _, mapping, _ = plan(tmp_path)
    assert control_names(setup, mapping)["com1_mhz"].endswith("Autopilot rotary knob, set to IAS")


# ---------------------------------------------------------------- driving the sim


def test_bravo_selector_decides_what_the_knob_does(tmp_path):
    mapper, setup, profile, mapping, _ = plan(tmp_path)
    executor, said = LogExecutor(), []
    router = Router(setup, mapping, functions_for(profile), executor,
                    held=lambda device, button: (device, button) == (1, 18), announce=said.append)

    def turn(button):
        router.handle(ButtonChanged(1, button, True))
        router.handle(ButtonChanged(1, button, False))

    turn(12)  # the switch stood at HDG when we started
    router.handle(ButtonChanged(1, 18, False))
    router.handle(ButtonChanged(1, 16, True))
    turn(12)
    router.handle(ButtonChanged(1, 17, True))
    turn(13)
    router.handle(ButtonChanged(1, 3, True))  # REV
    assert [e for e, _ in executor.sent] == [
        "HEADING_BUG_INC", "COM_RADIO_WHOLE_INC", "COM_RADIO_FRACT_DEC", "COM_STBY_RADIO_SWAP"]
    assert said[0].endswith("COM 1 MHz") and said[1].endswith("COM 1 kHz")
    # MobiFlight can't follow the selector, so `run` keeps the knob even when it exports the Bravo.
    assert {b.function for b in mapper.routed_mapping(setup, profile, mapping).bindings} >= {"com1_mhz"}


def test_keyboard_press_steps_and_holding_swaps(tmp_path):
    _, setup, profile, mapping, _ = plan(tmp_path, devices=(ALPHA, PEDALS))
    executor = LogExecutor()
    router = Router(setup, mapping, functions_for(profile), executor)
    assert all(router.handles(KEYBOARD_INDEX, b) for b in (INC, DEC, PRESS, HOLD))
    now = [0.0]
    decoder = KnobDecoder(KeyboardKnob(), radio=True, clock=lambda: now[0])

    def key(vk, seconds=0.1):
        for pressed in (True, True, False):  # a held key repeats
            if event := decoder.decode(vk, pressed):
                router.handle(event)
            now[0] += seconds / 2
    router.handle(decoder.decode(VOLUME_UP, True))
    key(MUTE)
    router.handle(decoder.decode(VOLUME_DOWN, True))
    key(MUTE)
    router.handle(decoder.decode(VOLUME_UP, True))
    key(MUTE)
    router.handle(decoder.decode(VOLUME_UP, True))
    key(MUTE, seconds=1.0)
    assert [e for e, _ in executor.sent] == [
        "COM_RADIO_WHOLE_INC", "COM_RADIO_FRACT_DEC", "HEADING_BUG_INC", "COM_RADIO_WHOLE_INC",
        "COM_STBY_RADIO_SWAP"]


def test_tested_mega_panel_labels_flips_and_drops_encoders():
    panel = Panel(board=Board(name="Mega", firmware="msfs-mapper"), controls=[
        knob("COM MHz", "Encoder 2", push="Button 1", reversed=True), knob("", "Encoder 1", broken=True)])
    controls = {c.label: c for c in mega_definition(2, 2, panel).controls}
    assert "Encoder 1" not in controls
    assert (controls["COM MHz"].inc_button, controls["COM MHz"].dec_button) == (5, 4)
    assert controls["COM MHz push"].button == 0
    assert [c.label for c in panel_controls(panel)] == ["COM MHz", "COM MHz push"]


# ---------------------------------------------------------------- MobiFlight projects


BOX = radio_box(knob("COM MHz", "ENC1", push="BTN1"), knob("COM kHz", "ENC2", reversed=True))


def test_board_knobs_are_written_into_a_mcc_project(tmp_path):
    mapper, setup, profile, mapping, _ = plan(tmp_path, BOX)
    assert mapper.last_export.path.suffix == ".mcc"
    settings = {c.find("settings").get("name"): c.find("settings")
                for c in ET.parse(mapper.last_export.path).getroot().find("inputs")}
    assert settings["ENC1"].get("serial") == "Radio box/ SN-1" and settings["ENC1"].get("type") == "Encoder"
    # MobiFlight reads these four in exactly this order.
    assert [(t.tag, t.get("command")) for t in settings["ENC1"].find("encoder")] == [
        ("onLeft", "(>K:COM_RADIO_WHOLE_DEC)"), ("onLeftFast", "(>K:COM_RADIO_WHOLE_DEC)"),
        ("onRight", "(>K:COM_RADIO_WHOLE_INC)"), ("onRightFast", "(>K:COM_RADIO_WHOLE_INC)")]
    assert settings["ENC2"].find("encoder").find("onLeft").get("command") == "(>K:COM_RADIO_FRACT_INC)"
    assert settings["BTN1"].find("button").find("onPress").get("command") == "(>K:COM_STBY_RADIO_SWAP)"
    assert all(b.device != "Radio box" for b in mapper.routed_mapping(setup, profile, mapping).bindings)


def mfproj(path):
    action = {"Type": "MSFS2020CustomInputAction", "PresetId": None}
    path.write_text(json.dumps({"_version": "0.10", "Name": "Mine", "Sim": "msfs", "ConfigFiles": [{
        "Label": "Main", "ConfigItems": [
            {"Type": "InputConfigItem", "Active": True, "Name": "Gear", "GUID": "1",
             "Controller": {"Name": "Radio box", "Serial": "SN-1"}, "Device": {"Type": "Button", "Name": "GEAR"},
             "button": {"onPress": {**action, "Command": "(>K:GEAR_DOWN)"},
                        "onRelease": {**action, "Command": "(>K:GEAR_UP)"}, "HoldDelay": 350}},
            {"Type": "InputConfigItem", "Active": False, "Name": "Off", "GUID": "2",
             "Controller": {"Name": "Radio box", "Serial": "SN-1"}, "Device": {"Type": "Encoder", "Name": "ENC9"}},
            {"Type": "InputConfigItem", "Active": True, "Name": "Bravo", "GUID": "3",
             "Controller": {"Name": "Bravo Throttle Quadrant", "Serial": "JS-1"},
             "Device": {"Type": "Button", "Name": "Button 8"},
             "button": {"onPress": {**action, "Command": "(>K:PARKING_BRAKES)"}, "onRelease": None}},
            {"Type": "OutputConfigItem", "Active": True, "Name": "Lamp", "GUID": "4"}]}]}), "utf-8-sig")
    return path


def test_mfproj_projects_are_read_and_written_back(tmp_path):
    source = mfproj(tmp_path / "mine.mfproj")
    original = source.read_bytes()
    gear, brake = parse_project(source)
    assert (gear.serial, gear.input, gear.maintained) == ("Radio box/ SN-1", "GEAR", True)
    assert (brake.serial, brake.maintained) == ("Bravo Throttle Quadrant / JS-1", False)

    mapper = Mapper(Store(tmp_path / "home"))
    mapper.store.save_panel(BOX)
    mapper.import_mobiflight(source, mapper.setup([ALPHA, BRAVO, PEDALS]))
    setup = mapper.setup([ALPHA, BRAVO, PEDALS])
    profile = mapper.aircraft_profile(C172)
    mapper.mapping(setup, profile)
    target = mapper.last_export.path
    assert target.suffix == ".mfproj" and source.read_bytes() == original
    files = json.loads(target.read_text("utf-8"))["ConfigFiles"]
    assert [f["Label"] for f in files] == ["Main", "msfs-mapper"] and len(files[0]["ConfigItems"]) == 4
    items = {i["Device"]["Name"]: i for i in files[1]["ConfigItems"]}
    assert items["ENC1"]["Controller"] == {"Name": "Radio box", "Serial": "SN-1"}
    assert items["ENC1"]["encoder"]["onRight"]["Command"] == "(>K:COM_RADIO_WHOLE_INC)"
    assert items["Axis X"]["Controller"]["Serial"] == "JS-1"
    # Reading our own export back must not make its knobs look taken.
    assert [b.input for b in parse_project(target)] == ["GEAR", "Button 8"]


def test_bad_mfproj_is_refused():
    with pytest.raises(MobiFlightError):
        parse_project('{"Name": "x"}')
    with pytest.raises(MobiFlightError):
        parse_project("{oops")

