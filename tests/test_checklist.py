"""A simulated Cessna 172 flight driving the checklist, without a window or a sim."""

import json
import sys
from types import SimpleNamespace

from msfs_mapper.aircraft.knowledge import AircraftAdvice
from msfs_mapper.aircraft.library import AircraftLibrary
from msfs_mapper.models import PHASES
from msfs_mapper.runtime.checklist import ChecklistProgress

COLD_AND_DARK = {
    "ELECTRICAL_MASTER_BATTERY": 0, "GENERAL_ENG_MASTER_ALTERNATOR:1": 0, "AVIONICS_MASTER_SWITCH": 0,
    "GENERAL_ENG_FUEL_PUMP_SWITCH:1": 0, "GENERAL_ENG_MIXTURE_LEVER_POSITION:1": 0,
    "GENERAL_ENG_THROTTLE_LEVER_POSITION:1": 0, "GENERAL_ENG_RPM:1": 0, "GENERAL_ENG_COMBUSTION:1": 0,
    "BRAKE_PARKING_POSITION": 1, "RECIP_ENG_LEFT_MAGNETO:1": 0, "RECIP_ENG_RIGHT_MAGNETO:1": 0,
    "AIRSPEED_INDICATED": 0, "SIM_ON_GROUND": 1, "FLAPS_HANDLE_INDEX": 0, "LIGHT_BEACON": 0,
    "LIGHT_TAXI": 0, "LIGHT_LANDING": 0, "LIGHT_STROBE": 0, "LIGHT_NAV": 0, "PITOT_HEAT": 0,
    "AUTOPILOT_MASTER": 0,
}
PUMP, MIXTURE = "GENERAL_ENG_FUEL_PUMP_SWITCH:1", "GENERAL_ENG_MIXTURE_LEVER_POSITION:1"
THROTTLE, RPM = "GENERAL_ENG_THROTTLE_LEVER_POSITION:1", "GENERAL_ENG_RPM:1"
RUNNING, FLAPS = "GENERAL_ENG_COMBUSTION:1", "FLAPS_HANDLE_INDEX"


class Flight:
    def __init__(self, phase):
        self.progress = ChecklistProgress(AircraftLibrary().models["cessna_172s"].checklists)
        self.phase = PHASES.index(phase)
        self.progress.select_phase(self.phase)
        self.state = dict(COLD_AND_DARK)

    def __call__(self, **state):
        """Change the state; returns the names of the steps it ticked."""
        names = {"pump": PUMP, "mixture": MIXTURE, "throttle": THROTTLE, "rpm": RPM, "running": RUNNING,
                 "flaps": FLAPS, "knots": "AIRSPEED_INDICATED", "ground": "SIM_ON_GROUND"}
        self.state |= {names.get(k, k): v for k, v in state.items()}
        before = set(self.progress.ticked)
        self.progress.update({n: self.state[n] for n in self.progress.wanted()})
        items = self.progress.checklists[self.phase].items
        return [f"{items[i].challenge} {items[i].response.split(' ')[0]}"
                for _, i in sorted(self.progress.ticked - before)]


def test_cold_start_in_order():
    fly = Flight("engine_start")
    assert fly() == ["Mixture IDLE"]  # "Fuel pump OFF" is true too, but comes after ON
    assert fly(throttle=8, ELECTRICAL_MASTER_BATTERY=1, LIGHT_BEACON=1) == [
        "Throttle OPEN", "Master switch (battery) ON", "Beacon ON"]
    assert fly(pump=1) == ["Fuel pump (priming) ON"]
    assert fly(mixture=100) == ["Mixture (priming) RICH"]
    assert fly(mixture=0, pump=0) == ["Fuel pump OFF"]
    assert fly(running=1) == ["Magnetos START"]
    assert fly(mixture=100) == ["Mixture (as engine starts) ADVANCE"]


def test_warm_start_leaves_only_priming_open():
    fly = Flight("engine_start")
    fly(throttle=8, running=1)
    assert fly(mixture=100) == ["Mixture (as engine starts) ADVANCE"]
    assert fly() == []


def test_run_up_and_shutdown_wait_for_the_step_before():
    fly = Flight("run_up")
    fly(rpm=1000)
    assert fly(AUTOPILOT_MASTER=1, rpm=1800) == ["Autopilot (test) ENGAGE", "Throttle 1800"]
    assert fly(AUTOPILOT_MASTER=0, rpm=1000) == ["Autopilot (test) DISCONNECT", "Throttle IDLE"]
    fly = Flight("shutdown")
    assert "Throttle 1000" not in fly(rpm=1000, throttle=12)
    assert fly(rpm=650, throttle=0) == ["Throttle IDLE"]
    assert fly(rpm=1000, throttle=12) == ["Throttle 1000"]


def test_takeoff_steps_need_to_be_airborne():
    fly = Flight("takeoff")
    assert fly(mixture=100, throttle=100, knots=75) == ["Mixture RICH", "Throttle FULL", "Rotate 55"]
    assert fly(ground=0) == ["Climb speed 70-80", "Flaps UP"]


def test_later_phases_wait_and_follow_on():
    fly = Flight("before_start")
    fly()
    assert {p for p, _ in fly.progress.ticked} == {0}  # beacon and lights OFF belong to shutdown
    for i in range(len(fly.progress.checklists[0].items)):
        if (0, i) not in fly.progress.ticked:
            fly.progress.toggle((0, i))
    assert fly.progress.phase == 1


def test_step_unticked_by_hand_stays_open_until_done_again():
    fly = Flight("taxi")
    assert fly(LIGHT_TAXI=1) == ["Taxi light ON"]
    fly.progress.toggle((fly.phase, 0))
    assert fly() == []
    assert fly(LIGHT_TAXI=0) == []
    assert fly(LIGHT_TAXI=1) == ["Taxi light ON"]


def test_unknown_values_never_tick():
    fly = Flight("engine_start")
    assert not fly.progress.update({MIXTURE: None})
    assert not fly.progress.update({})


def test_claude_is_not_offered_sim_conditions():
    schema = json.dumps(AircraftAdvice.model_json_schema())
    assert "challenge" in schema and "after_previous" not in schema and '"when"' not in schema


def test_sim_state_reads_through_simconnect(monkeypatch):
    from msfs_mapper.aircraft.detect import SimState

    known = {"TITLE": b"Cessna 172", "ENGINE_TYPE": 0.0, "LIGHT_BEACON": 1.0}
    closed = []
    monkeypatch.setitem(sys.modules, "SimConnect", SimpleNamespace(
        SimConnect=lambda: SimpleNamespace(exit=lambda: closed.append(True)),
        AircraftRequests=lambda sim, _time: SimpleNamespace(get=known.get)))
    state = SimState()
    assert state.aircraft().title == "Cessna 172"
    assert state.values(["LIGHT_BEACON", "MADE_UP"]) == {"LIGHT_BEACON": 1.0, "MADE_UP": None}
    state.close()
    assert closed
