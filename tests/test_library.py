import pytest

from msfs_mapper import cli
from msfs_mapper.aircraft.knowledge import AircraftAdvice
from msfs_mapper.aircraft.library import AircraftLibrary
from msfs_mapper.mapping.engine import heuristic_map
from msfs_mapper.mapping.knobs import RADIO_FUNCTIONS
from msfs_mapper.models import PHASES, AircraftInfo, Checklist, ChecklistItem
from msfs_mapper.pipeline import Mapper
from msfs_mapper.profiles.store import Store

from conftest import ALPHA, BRAVO, PEDALS, fake_claude

C172 = AircraftInfo(title="Cessna Skyhawk G1000 Asobo", engine_type=0)

MY_PLANE = """
# my own notes
id: {id}
name: My plane
template: piston_single
match: {{title: '{title}'}}
checklists:
  - phase: engine_start
    items: [{{challenge: Beacon, response: "ON", function: {function}}}]
"""


def plane_file(tmp_path, id="my_plane", title="DA40", function="beacon"):
    path = tmp_path / "download.yaml"
    path.write_text(MY_PLANE.format(id=id, title=title, function=function), "utf-8")
    return path


def phases(profile):
    return [c.phase for c in profile.checklists]


@pytest.mark.parametrize("title", [
    "Cessna Skyhawk G1000 Asobo", "Cessna 172", "Cessna 172 Skyhawk", "C172SP_G1000", "Cessna 172S",
    "Cessna 172 G1000",
])
def test_172s_titles_match(title):
    assert AircraftLibrary().find(AircraftInfo(title=title, engine_type=0)).id == "cessna_172s"


@pytest.mark.parametrize("aircraft", [
    AircraftInfo(title="Cessna 172N Skyhawk", engine_type=0),  # carbureted
    AircraftInfo(title="Cessna 172 M", engine_type=0),
    AircraftInfo(title="C172N_White", engine_type=0),
    AircraftInfo(title="Cessna 172RG", engine_type=0),
    AircraftInfo(title="Cessna 172", engine_type=0, retractable_gear=True),
    AircraftInfo(title="A-4 Skyhawk", engine_type=1),
    AircraftInfo(title="Cessna 152", engine_type=0),
])
def test_other_aircraft_do_not_get_the_172s_checklist(aircraft):
    assert AircraftLibrary().find(aircraft) is None


def test_172_start_steps_are_mapped_and_start_button_is_not_autostart(tmp_path, setup):
    profile = Mapper(Store(tmp_path)).aircraft_profile(C172)
    assert phases(profile) == list(PHASES)  # nothing left to the generic template
    bound = {b.function: b.control for b in heuristic_map(setup, profile).bindings}
    assert bound["engine_start"] == "magneto_start"
    assert "engine_autostart" not in profile.functions
    needed = {i.function for c in profile.checklists for i in c.items if i.function}
    assert needed <= bound.keys()


def test_stored_checklist_wins_over_ai_and_adds_its_functions(tmp_path):
    invented = Checklist(phase="engine_start", items=[ChecklistItem(challenge="Invented")])
    cruise = Checklist(phase="cruise", items=[ChecklistItem(challenge="Lean")])
    claude, _ = fake_claude(AircraftAdvice(
        template="piston_single", functions=["throttle", "mixture"], checklists=[cruise, invented],
        custom_functions=[], notes=""))
    store = Store(tmp_path / "home")
    AircraftLibrary(store.planes_dir).add(plane_file(tmp_path, title="DA40"))
    profile = Mapper(store, claude).aircraft_profile(AircraftInfo(title="Diamond DA40", engine_type=0))
    assert phases(profile) == ["engine_start", "cruise"]  # AI fills only the phases the file lacks
    assert "Invented" not in [i.challenge for c in profile.checklists for i in c.items]
    assert profile.functions[:3] == ["throttle", "mixture", "beacon"]
    assert all(f in RADIO_FUNCTIONS for f in profile.functions[3:])


def test_added_plane_overrides_builtin_and_applies_to_cached_profiles(tmp_path):
    store = Store(tmp_path / "home")
    Mapper(store).aircraft_profile(C172)  # caches the profile
    _, saved = AircraftLibrary(store.planes_dir).add(plane_file(tmp_path, id="mine", title="Skyhawk"))
    assert "# my own notes" in saved.read_text("utf-8")
    start = next(c for c in Mapper(store).aircraft_profile(C172).checklists if c.phase == "engine_start")
    assert [i.challenge for i in start.items] == ["Beacon"]


def test_bad_plane_files_are_refused_or_skipped(tmp_path):
    library = AircraftLibrary(tmp_path / "planes")
    for bad in ({"function": "made_up"}, {"function": "beacon, state: up"}, {"title": "("}, {"id": "../evil"}):
        with pytest.raises(ValueError):
            library.add(plane_file(tmp_path, **bad))
    assert not (tmp_path / "planes").exists()
    (tmp_path / "planes").mkdir()
    (tmp_path / "planes" / "broken.yaml").write_text("id: [", "utf-8")
    assert AircraftLibrary(tmp_path / "planes").find(C172).id == "cessna_172s"


def test_planes_and_checklist_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_detect", lambda: [ALPHA, BRAVO, PEDALS])
    home = ["--home", str(tmp_path / "home"), "--no-ai"]
    assert cli.main([*home, "planes", "--add", str(plane_file(tmp_path))]) == 0
    assert cli.main([*home, "planes"]) == 0
    out = capsys.readouterr().out
    assert "my_plane" in out and "cessna_172s" in out
    assert cli.main([*home, "planes", "nope"]) == 1
    assert cli.main([*home, "map", "--title", "Cessna 172", "--checklist"]) == 0
    out = capsys.readouterr().out
    assert "Magnetos: START (10 seconds at most, then wait 20)  <- Alpha Flight Controls / Magneto START" in out
    assert cli.main([*home, "map", "--title", "Cessna 152", "--checklist"]) == 0
    out = capsys.readouterr().out
    assert "Flaps: FULL" in out and "Gear:" not in out  # fixed gear
