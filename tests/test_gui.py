"""Drives the real Tk window. Skipped where Tk or a display is unavailable (e.g. headless CI);
run under `xvfb-run` to include it."""

import gc
import time
from pathlib import Path

import pytest

tk = pytest.importorskip("tkinter")

from msfs_mapper.gui import NOT_RECOGNISED, App  # noqa: E402
from msfs_mapper.models import AircraftInfo  # noqa: E402
from msfs_mapper.profiles.store import Store  # noqa: E402

from conftest import ALPHA, BRAVO, PEDALS  # noqa: E402

PROJECT = Path(__file__).parent / "data" / "cockpit.mcc"


@pytest.fixture
def app(tmp_path):
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    app = App(root, Store(tmp_path), detect=lambda: [ALPHA, BRAVO, PEDALS])
    app.use_ai.set(False)
    app.alerts = []
    app.alert = lambda text, error=False: app.alerts.append(text)
    app.wait_idle()
    yield app
    root.destroy()
    del app, root
    # Collect this window's Tk variables now, on the main thread. Left for later, a worker
    # thread may collect them, and Tkinter then waits ~1s per variable for a main loop.
    gc.collect()


def rows(tree):
    return [tree.item(i, "values") for i in tree.get_children()]


def test_devices_listed(app):
    assert [r[0] for r in rows(app.devices)] == [
        "Alpha Flight Controls", "Bravo Throttle Quadrant", "Saitek Pro Flight Rudder Pedals"]


def test_import_then_map_shows_mobiflight_rows(app):
    app.title.set("Airbus A320neo")
    app.engine.set("Jet")
    app.engines.set(2)
    app.retractable.set(True)
    app.build_mapping(False)
    app.wait_idle()
    assert ("Landing gear", "Bravo Throttle Quadrant", "gear_lever", "auto") in rows(app.mapping_tree)

    app.import_mobiflight(PROJECT)
    app.wait_idle()
    assert not app.alerts
    mf = rows(app.mf_tree)
    assert ("Cockpit Mega", "Gear switch", "switch / lever (Button)", "Gear lever", "Landing gear",
            "(>K:GEAR_DOWN); (>K:GEAR_UP)") in mf
    assert any(r[1] == "SEATBELT" and r[4] == NOT_RECOGNISED for r in mf)
    assert [r[:2] for r in rows(app.devices)[3:]] == [("Cockpit Mega", "MobiFlight"), ("Overhead Nano", "MobiFlight")]

    # Import triggers a rebuild: gear is now MobiFlight's.
    mapping = rows(app.mapping_tree)
    assert ("Landing gear", "Cockpit Mega", "Gear switch", "MobiFlight") in mapping
    assert not any(r[0] == "Landing gear" and r[3] == "auto" for r in mapping)


def test_manual_function_assignment_and_lock(app):
    app.title.set("Cessna 172")
    app.build_mapping(False)
    app.wait_idle()
    app.import_mobiflight(PROJECT)
    app.wait_idle()
    seatbelt = next(i for i in app.mf_tree.get_children() if app.mf_tree.item(i, "values")[1] == "SEATBELT")
    app.set_mobiflight_function(int(seatbelt), "beacon")
    app.wait_idle()
    assert app.mf_tree.item(seatbelt, "values")[4] == "Beacon light"
    assert ("Beacon light", "Overhead Nano", "SEATBELT", "MobiFlight") in rows(app.mapping_tree)

    first = app.mapping_tree.get_children()[0]
    app.mapping_tree.selection_set(first)
    app.toggle_lock()
    assert app.mapping_tree.item(first, "values")[3] == "locked"


def test_bad_project_reports_error(app, tmp_path):
    bad = tmp_path / "broken.mcc"
    bad.write_text("<nope")
    app.import_mobiflight(bad)
    app.wait_idle()
    assert app.alerts and "broken.mcc" in app.alerts[0]


def test_keyboard_knob_settings(app):
    from msfs_mapper.models import KeyboardKnob

    app.title.set("Cessna 172")
    app.build_mapping(False)
    app.wait_idle()
    app.save_knob(KeyboardKnob(enabled=True, knob_role="encoder.hdg"))
    app.wait_idle()
    assert rows(app.devices)[0][:2] == ("Keyboard knob", "Keyboard keys")
    assert ("Heading bug", "Keyboard knob", "knob", "auto") in rows(app.mapping_tree)

    app.open_knob_dialog()  # builds without errors
    app.root.update()


def test_sharing_checkbox(app):
    app.title.set("Cessna 172")
    app.import_mobiflight(PROJECT)
    app.wait_idle()
    app.build_mapping(False)
    app.wait_idle()
    heading = [r for r in rows(app.mapping_tree) if r[0] == "Heading bug"]
    assert heading == [("Heading bug", "Cockpit Mega", "HDG encoder", "MobiFlight")]
    assert app.mf_tree.item("1", "values")[2] == "button / knob (Encoder)"

    app.share_mf.set(True)
    app.set_mobiflight_sharing(True)
    app.wait_idle()
    heading = [r for r in rows(app.mapping_tree) if r[0] == "Heading bug"]
    assert heading == [("Heading bug", "Bravo Throttle Quadrant", "ap_knob", "auto, run by MobiFlight"),
                       ("Heading bug", "Cockpit Mega", "HDG encoder", "MobiFlight")]


def test_export_checkbox(app):
    app.title.set("Cessna 172")
    app.import_mobiflight(PROJECT)
    app.wait_idle()
    app.build_mapping(False)
    app.wait_idle()
    assert app.export_mf.get()  # on by default
    assert "controls written to" in app.export_info.get()
    assert "Alpha Flight Controls: configure any one input" in app.export_info.get()
    sources = {r[2]: r[3] for r in rows(app.mapping_tree) if r[1] == "Bravo Throttle Quadrant"}
    assert sources["lever_1"] == "auto, run by MobiFlight"

    app.export_mf.set(False)
    app.set_export(False)
    app.wait_idle()
    assert app.export_info.get().startswith("Off")
    sources = {r[2]: r[3] for r in rows(app.mapping_tree) if r[1] == "Bravo Throttle Quadrant"}
    assert sources["lever_1"] == "auto"


def test_mega_pins_dialog(app):
    import json

    saved = app.save_mega_pins("30, 31", "2, 3; 18, 19")
    assert json.loads(saved.read_text()) == {"button_pins": [30, 31], "encoder_pins": [[2, 3], [18, 19]]}
    with pytest.raises(ValueError):
        app.save_mega_pins("22", "4, 5")  # not interrupt pins
    app.configure_mega()  # builds without errors, prefilled from the saved file
    app.root.update()


def test_api_key_saved_and_used_by_claude(app, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    app.save_api_key("  sk-ant-test  \n")
    assert app.store.load_api_key() == "sk-ant-test"
    assert app.claude_factory().client.api_key == "sk-ant-test"
    app.open_api_key_dialog()
    app.save_api_key(None)
    assert app.store.load_api_key() is None
    assert not (app.store.home / "api_key").exists()


def test_position_edited_and_remembered(app):
    pedals = next(i for i, d in enumerate(app.setup.devices) if d.detected.name == PEDALS.name)
    app.devices.selection_set(str(pedals))
    app.edit_position()
    app.set_position(pedals, "center/bottom")
    assert app.devices.item(str(pedals), "values")[4] == "center/bottom"
    assert app.store.load_positions() == {app.setup.devices[pedals].key: "center/bottom"}
    # A fresh setup (e.g. after Refresh devices) keeps the user's choice.
    assert app.mapper().setup(app.detected).devices[pedals].position == "center/bottom"


def test_helicopter_checkbox_uses_helicopter_template(app):
    app.title.set("Robinson R44")
    app.helicopter.set(True)
    app.build_mapping(False)
    app.wait_idle()
    assert app.profile.template == "helicopter"
    assert "Collective" in {r[0] for r in rows(app.mapping_tree)}


def test_checklist_tab_shows_steps_with_controls_and_ticks(app):
    assert not rows(app.checklist_tree)
    app.title.set("Cessna 172")
    app.build_mapping(False)
    app.wait_idle()
    tree = app.checklist_tree
    assert "Cessna 172S Skyhawk SP: the whole checklist" in app.checklist_info.get()
    assert ("☐", "Magnetos", "START (10 seconds at most, then wait 20)", "simulator",
            "Alpha Flight Controls / Magneto START") in rows(tree)
    assert ("☐", "Fuel selector", "BOTH", "you", "") in rows(tree)

    # A real click ticks a step; clicking a phase heading does nothing.
    app.tabs.select(app.checklist_tab)
    app.root.update()
    for row in ("p0", "p0s1"):
        x, y, width, height = tree.bbox(row, "step")
        tree.event_generate("<ButtonRelease-1>", x=x + 5, y=y + height // 2)
    app.root.update()
    assert [tree.item(i, "values")[1] for i in tree.get_children() if tree.set(i, "done") == "☑"] == ["Brakes"]

    # Rebuilding keeps the ticks and the open tab.
    app.build_mapping(True)
    app.wait_idle()
    assert tree.set("p0s1", "done") == "☑"
    assert app.tabs.select() == str(app.checklist_tab)
    app.reset_checklist()
    assert "☑" not in {r[0] for r in rows(tree)}

    # Another aircraft starts with a clean checklist; steps without a control say so.
    app.toggle_step("p0s1")
    app.title.set("Airbus A320neo")
    app.engine.set("Jet")
    app.engines.set(2)
    app.build_mapping(False)
    app.wait_idle()
    assert "☑" not in {r[0] for r in rows(tree)}
    assert "No plane file" in app.checklist_info.get()
    assert ("☐", "Reversers", "AS REQUIRED", "you", "— no free control —") in rows(tree)


class FakeSim:
    def __init__(self, title="Cessna Skyhawk G1000 Asobo", **values):
        self.info = AircraftInfo(title=title, engine_type=0) if title else None
        self.state = values
        self.closed = False

    def aircraft(self):
        return self.info

    def values(self, names):
        return {n: self.state.get(n) for n in names}

    def close(self):
        self.closed = True


def wait_for(app, condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        app.root.update()
        time.sleep(0.01)
    assert condition()


@pytest.fixture
def cessna(app, monkeypatch):
    monkeypatch.setattr("msfs_mapper.gui.SIM_POLL_MS", 20)
    monkeypatch.setattr("msfs_mapper.gui.SIM_RETRY_MS", 20)
    app.title.set("Cessna 172")
    app.build_mapping(False)
    app.wait_idle()
    return app


def test_steps_are_ticked_from_the_sim(cessna):
    app, tree = cessna, cessna.checklist_tree
    sim = FakeSim(BRAKE_PARKING_POSITION=1, AVIONICS_MASTER_SWITCH=0, LIGHT_BEACON=1)
    app.sim_factory = lambda: sim
    wait_for(app, lambda: tree.set("p0s1", "done") == "☑" and tree.set("p0s4", "done") == "☑")
    assert app.sim_info.get() == "Connected to the simulator."
    assert tree.set("p0", "done") == "▶"
    app.toggle_step("p1")  # move on to engine start by clicking its heading
    wait_for(app, lambda: tree.set("p1s7", "done") == "☑")
    assert (tree.set("p0", "done"), tree.set("p1", "done")) == ("", "▶")

    app.auto_tick.set(False)
    sim.state["ELECTRICAL_MASTER_BATTERY"] = 1
    until = time.monotonic() + 0.3
    wait_for(app, lambda: time.monotonic() > until)
    assert tree.set("p1s5", "done") == "☐"


def test_plane_without_its_own_file_ticks_too(cessna):
    app, tree = cessna, cessna.checklist_tree
    app.sim_factory = lambda: FakeSim(title="Diamond DA40 NG", BRAKE_PARKING_POSITION=1)
    app.title.set("Diamond DA40 NG")
    app.build_mapping(False)
    app.wait_idle()
    wait_for(app, lambda: tree.set("p0s0", "done") == "☑")  # generic "Parking brake: SET"
    assert tree.set("p0s0", "auto") == "simulator"


def test_other_aircraft_or_lost_sim_never_ticks(cessna):
    app = cessna
    sim = FakeSim(title="Airbus A320neo", BRAKE_PARKING_POSITION=1)
    app.sim_factory = lambda: sim
    wait_for(app, lambda: "Airbus A320neo" in app.sim_info.get())
    assert not app.progress.ticked
    sim.info = None  # back in the menu, or the sim was closed
    app.sim_factory = lambda: (_ for _ in ()).throw(ConnectionError("not running"))
    wait_for(app, lambda: "not connected" in app.sim_info.get())
    assert sim.closed and not app.progress.ticked and not app.alerts
    app.sim_factory = lambda: FakeSim(BRAKE_PARKING_POSITION=1)  # reconnects by itself
    wait_for(app, lambda: (0, 1) in app.progress.ticked)


def test_settings_stay_visible_in_a_small_window(app):
    app.root.geometry("900x560")
    app.tabs.select(1)
    for _ in range(5):
        app.root.update()
    mf_tab = app.tabs.nametowidget(app.tabs.tabs()[1])
    panel = next(w for w in mf_tab.winfo_children() if isinstance(w, tk.ttk.Labelframe))
    checkboxes = [w for w in panel.winfo_children() if isinstance(w, tk.ttk.Checkbutton)]
    assert len(checkboxes) == 2 and all(c.winfo_ismapped() for c in checkboxes)
    bottom = panel.winfo_rooty() + panel.winfo_height()
    assert bottom <= app.root.winfo_rooty() + app.root.winfo_height()
    status_bar = next(w for w in app.root.winfo_children()
                      if isinstance(w, tk.ttk.Label) and str(w.cget("textvariable")) == str(app.status))
    assert status_bar.winfo_ismapped()


def test_export_folder_setting(app, tmp_path):
    app.title.set("Airbus A320neo")
    app.import_mobiflight(PROJECT)
    app.wait_idle()
    assert app.project_info.get() == f"Project: {PROJECT}"
    app.build_mapping(False)
    app.wait_idle()
    custom = tmp_path / "my projects"
    app.set_export_folder(custom)
    app.wait_idle()
    assert app.export_folder.get() == str(custom)
    assert app.last_export.path.parent == custom and app.last_export.path.exists()
    app.set_export_folder(None)
    app.wait_idle()
    assert app.export_folder.get() == str(app.store.home / "mobiflight")


def test_earlier_import_is_shown_at_startup(tmp_path):
    from msfs_mapper.data import function_catalog
    from msfs_mapper.mobiflight import import_project

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    store = Store(tmp_path)
    store.save_mobiflight(import_project(PROJECT, function_catalog()))
    app = App(root, store, detect=lambda: [])
    try:
        assert len(app.mf_tree.get_children()) == 5
        assert app.project_info.get().startswith("Project:")
    finally:
        root.destroy()
        del app, root
        gc.collect()
