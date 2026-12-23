from msfs_mapper.aircraft.templates import profile_from_template
from msfs_mapper.mapping.engine import functions_for, heuristic_map
from msfs_mapper.models import (
    AircraftInfo,
    Binding,
    ControlKind,
    ControllerSetup,
    DetectedDevice,
    MappingProfile,
    SetupDevice,
)
from msfs_mapper.pipeline import Mapper
from msfs_mapper.profiles.store import Store
from msfs_mapper.runtime.bridge import LogExecutor, Router
from msfs_mapper.runtime.inputs import (
    AxisMoved,
    ButtonChanged,
    MobiFlightSerialInputSource,
    parse_mobiflight_line,
)
from msfs_mapper.runtime.learn import learn_device
from msfs_mapper.devices.mobiflight import mega_definition

from conftest import ALPHA, BRAVO, PEDALS

A320 = AircraftInfo(title="Airbus A320neo", engine_type=1, engine_count=2, retractable_gear=True)


def router_for(setup):
    profile = profile_from_template(A320)
    executor = LogExecutor()
    return Router(setup, heuristic_map(setup, profile), functions_for(profile), executor), executor


def test_router_sends_axis_switch_and_encoder_events(setup):
    router, executor = router_for(setup)
    router.run([
        AxisMoved(device=1, axis=0, value=1.0),          # Bravo lever 1 -> throttle 1
        AxisMoved(device=1, axis=0, value=1.0001),       # inside deadband: ignored
        ButtonChanged(device=1, button=31, pressed=True),  # gear lever down
        ButtonChanged(device=1, button=30, pressed=True),  # gear lever up
        ButtonChanged(device=1, button=14, pressed=True),  # flaps lever down a notch
        ButtonChanged(device=0, button=22, pressed=True),  # Alpha LAND up
        ButtonChanged(device=0, button=22, pressed=False), # leaving "up" is not "off" yet
        ButtonChanged(device=0, button=23, pressed=True),  # Alpha LAND down
        ButtonChanged(device=1, button=31, pressed=False), # releases are ignored for two-contact switches
    ])
    assert executor.sent == [
        ("AXIS_THROTTLE1_SET", 16383),
        ("GEAR_DOWN", 0),
        ("GEAR_UP", 0),
        ("FLAPS_INCR", 0),
        ("LANDING_LIGHTS_ON", 0),
        ("LANDING_LIGHTS_OFF", 0),
    ]


def test_single_contact_switch_turns_off_on_release(setup):
    setup = setup.model_copy(deep=True)
    land = next(c for c in setup.devices[0].controls if c.id == "light_land")
    land.off_button = None
    router, executor = router_for(setup)
    router.run([ButtonChanged(0, 22, True), ButtonChanged(0, 22, False)])
    assert [event for event, _ in executor.sent] == ["LANDING_LIGHTS_ON", "LANDING_LIGHTS_OFF"]


def test_mapping_is_cached_per_aircraft_and_setup(tmp_path):
    mapper = Mapper(Store(tmp_path))
    setup = mapper.setup([ALPHA, BRAVO, PEDALS])
    profile = mapper.aircraft_profile(A320)
    first = mapper.mapping(setup, profile)
    first.bindings[0].locked = True
    mapper.store.save_mapping(first)
    again = mapper.mapping(setup, mapper.aircraft_profile(A320))
    assert again.bindings[0].locked
    # A different hardware set gets its own mapping.
    other = mapper.mapping(mapper.setup([PEDALS]), profile)
    assert other.setup_fingerprint != first.setup_fingerprint


def test_learn_updates_indices_and_marks_verified(setup):
    pedals = setup.devices[2].definition
    scripted = iter([
        [AxisMoved(2, 5, 0.0), AxisMoved(2, 5, 0.9)],    # left toe brake is really axis 5
        [],                                             # right toe brake: user skipped
        [ButtonChanged(2, 1, True), AxisMoved(2, 2, -1.0), AxisMoved(2, 2, 0.0), AxisMoved(2, 2, 1.0)],
    ])
    learned = learn_device(pedals, 2, lambda timeout: iter(next(scripted)), prompt=lambda _: None)
    by_id = {c.id: c for c in learned.controls}
    assert by_id["toe_left"].axis == 5 and by_id["toe_left"].verified
    assert by_id["toe_right"].axis == 1 and not by_id["toe_right"].verified
    assert by_id["rudder"].axis == 2 and by_id["rudder"].kind is ControlKind.AXIS


def test_mobiflight_serial_events_route_buttons_and_encoder_directions():
    detected = DetectedDevice(index=4, name="MobiFlight Mega (2B/1E)")
    device = SetupDevice(detected=detected, definition=mega_definition(2, 1))
    setup = ControllerSetup(devices=[device])
    mapping = MappingProfile(
        aircraft_key="cessna",
        setup_fingerprint=setup.fingerprint(),
        bindings=[
            Binding(device=device.key, control="encoder_1", function="elevator_trim")
        ],
    )
    executor = LogExecutor()
    router = Router(setup, mapping, functions_for(profile_from_template(A320)), executor)
    assert parse_mobiflight_line("B,1,1", 4, 2, 1) == ButtonChanged(4, 1, True)
    assert parse_mobiflight_line("E,0,1", 4, 2, 1) == ButtonChanged(4, 2, True)
    assert parse_mobiflight_line("E,0,-1", 4, 2, 1) == ButtonChanged(4, 3, True)
    assert parse_mobiflight_line("E,1,1", 4, 2, 1) is None
    router.handle(parse_mobiflight_line("E,0,1", 4, 2, 1))
    router.handle(parse_mobiflight_line("E,0,-1", 4, 2, 1))
    assert executor.sent == [("ELEV_TRIM_UP", 0), ("ELEV_TRIM_DN", 0)]


def test_mobiflight_serial_source_handles_partial_lines_and_ready_handshake():
    class FakeSerial:
        def __init__(self):
            self.chunks = iter([b"READY,1,2,1\nB,0,", b"1\nE,0,1\n", b""])
            self.closed = False

        def read(self, _size):
            return next(self.chunks)

        def close(self):
            self.closed = True

    serial = FakeSerial()
    source = MobiFlightSerialInputSource(
        "COM5", device=3, button_count=2, encoder_count=1, serial_connection=serial
    )
    assert list(source.events(timeout=0.1)) == [
        ButtonChanged(3, 0, True),
        ButtonChanged(3, 2, True),
    ]
    source.close()
    assert serial.closed


def test_mobiflight_serial_source_rejects_mismatched_firmware_counts():
    class FakeSerial:
        def read(self, _size):
            return b"READY,1,8,2\n"

    source = MobiFlightSerialInputSource(
        "COM5", device=3, button_count=2, encoder_count=1, serial_connection=FakeSerial()
    )
    import pytest

    with pytest.raises(ValueError, match="firmware mismatch"):
        list(source.events(timeout=0.1))


def test_pressing_a_mega_encoder_is_that_knobs_push():
    class FakeSerial:
        chunks = iter([b"READY,2,1,2,1\nP,0,1\nP,0,0\nP,1,1\n", b""])

        def read(self, _size):
            return next(self.chunks)

    source = MobiFlightSerialInputSource(
        "COM5", device=3, button_count=1, encoder_count=2, serial_connection=FakeSerial(), pushes=(True, False))
    # After button 0 and both encoders' inc/dec (1-4); encoder 2 has no push.
    assert list(source.events(timeout=0.1)) == [ButtonChanged(3, 5, True), ButtonChanged(3, 5, False)]
    controls = {c.id: c for c in mega_definition(1, 2, pushes=(True, False)).controls}
    assert controls["encoder_1:push"].button == 5 and "encoder_2:push" not in controls
    assert [c.id for c in controls.values() if c.kind == "button"] == ["button_1", "encoder_1:push"]


def test_calculator_code_axis_gets_value_and_runs_through_mobiflight_wasm():
    import ctypes

    from msfs_mapper.models import SimAction
    from msfs_mapper.runtime.bridge import MobiFlightWasm, SimConnectExecutor

    class FakeDll:
        def __init__(self):
            self.calls = []
            for name in ("MapClientDataNameToID", "CreateClientData", "AddToClientDataDefinition"):
                setattr(self, name, self._record(name))

            def set_client_data(handle, area, definition, flags, reserved, size, buffer):
                self.calls.append(("SetClientData", (area, size, ctypes.string_at(buffer, size))))
            self.SetClientData = set_client_data

        def _record(self, name):
            def call(*args):
                self.calls.append((name, args[1:]))
            return call

    class FakeSim:
        hSimConnect = 1
        dll = FakeDll()

    sim = FakeSim()
    executor = SimConnectExecutor.__new__(SimConnectExecutor)  # skip AircraftEvents lookup
    executor._sim, executor._wasm, executor._cache = sim, None, {}
    executor.send(SimAction(type="calculator", value="@ (>L:A32NX_THROTTLE)"), -8192)

    assert sim.dll.calls[0] == ("MapClientDataNameToID", (b"MobiFlight.Command", MobiFlightWasm.AREA_ID))
    name, (area, size, data) = sim.dll.calls[-1]
    assert (name, area, size) == ("SetClientData", MobiFlightWasm.AREA_ID, MobiFlightWasm.MESSAGE_SIZE)
    assert data.rstrip(b"\0") == b"MF.SimVars.Set.-8192 (>L:A32NX_THROTTLE)"


def test_dry_run_shows_calculator_code_with_axis_value():
    from msfs_mapper.models import SimAction

    executor = LogExecutor()
    executor.send(SimAction(type="calculator", value="@ (>L:X)"), 100)
    assert executor.sent == [("100 (>L:X)", 100)]
