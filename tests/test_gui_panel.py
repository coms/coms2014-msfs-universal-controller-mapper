"""The knob test window, with a simulated board. Needs Tk and a display, like test_gui.py."""

import json
from types import SimpleNamespace

import pytest
from PIL import Image

pytest.importorskip("tkinter")

from msfs_mapper.gui_panel import PanelWindow  # noqa: E402
from msfs_mapper.runtime.board import BoardError, BoardReader  # noqa: E402
from msfs_mapper.vision.panel import SeenControl, SeenPanel  # noqa: E402

from conftest import fake_claude  # noqa: E402
from fake_board import FakeBoard  # noqa: E402
from test_gui import FakeSim, app, rows, wait_for  # noqa: E402, F401

CONFIG = "8.2.3.1.ENC1:8.18.19.1.ENC2:8.20.21.1.ENC3:1.22.BTN1:"


@pytest.fixture
def panel(app, tmp_path):  # noqa: F811
    port = FakeBoard(config=CONFIG)
    window = PanelWindow(app, ports=lambda: [("COM7", "Arduino Mega")],
                         open_board=lambda name: BoardReader(name, connection=port))
    app.panel_window = window
    window.connect()
    app.wait_idle()
    photo = tmp_path / "panel.png"
    Image.new("RGB", (800, 400), "#445566").save(photo)
    yield SimpleNamespace(app=app, window=window, port=port, photo=photo)
    window.close()


def click(window, x, y):
    left, top, width, height = window._area
    event = SimpleNamespace(x=left + x * width, y=top + y * height)
    window._press(event)
    window._release(event)


def turn_both_ways(panel, name):
    panel.port.turn(name, right=True)
    panel.port.turn(name, right=False)


def test_knobs_on_a_picture_are_tested_saved_and_mapped(panel):
    app, window, port = panel.app, panel.window, panel.port  # noqa: F811
    app.title.set("Cessna 172")
    app.build_mapping(False)
    app.wait_idle()
    assert ("COM 1 MHz", "Bravo Throttle Quadrant", "ap_knob at IAS", "auto") in rows(app.mapping_tree)

    assert len(window.panel.controls) == 4  # stand-ins, until there is a picture
    window.load_photo(panel.photo)
    app.wait_idle()
    assert window.panel.controls == []
    for x, label in [(0.2, "COM MHz"), (0.4, "COM kHz"), (0.6, "HDG")]:
        click(window, x, 0.5)
        window.set_label(window.selected, label)
    window.start()
    assert "COM MHz" in window.ask.get() and "RIGHT" in window.ask.get()

    turn_both_ways(panel, "ENC2")
    port.push("BTN1")
    wait_for(app, lambda: "COM kHz" in window.ask.get())
    port.turn("ENC1", right=True)
    wait_for(app, lambda: "LEFT" in window.ask.get())
    port.turn("ENC1", right=False)
    wait_for(app, lambda: "PUSH" in window.ask.get())
    window.no_push()
    assert "HDG" in window.ask.get()
    window.toggle_broken()  # nothing happens when it is turned
    assert "done" in window.ask.get()
    assert [r[1] for r in rows(window.controls)] == ["Works", "Works", "Not operable"]
    assert ("ENC2", "encoder", "1 left, 1 right") in rows(window.inputs)

    folder = app.store.home / "panels" / "sn-abc-123"
    saved = json.loads((folder / "panel.json").read_text("utf-8"))
    assert (folder / "photo.jpg").exists() and [c["broken"] for c in saved["controls"]] == [False, False, True]

    window.close()
    app.wait_idle()
    assert port.closed and not app.alerts
    mapping = rows(app.mapping_tree)
    assert ("COM 1 MHz", "Radio box", "COM MHz", "auto, run by MobiFlight") in mapping
    assert ("COM 1 kHz", "Radio box", "COM kHz", "auto, run by MobiFlight") in mapping
    assert ("COM 1 swap frequencies", "Radio box", "COM MHz push", "auto, run by MobiFlight") in mapping
    assert any(r[0] == "Radio box" and r[5] == "2 free knobs (1 with push)" for r in rows(app.devices))


def test_saved_panel_comes_back_with_its_picture_and_marks(panel):
    app, window = panel.app, panel.window  # noqa: F811
    window.load_photo(panel.photo)
    app.wait_idle()
    click(window, 0.3, 0.5)
    window.toggle_broken()
    window.close()
    again = PanelWindow(app, ports=lambda: [])
    again.open_saved(0)
    assert again._photo is not None and [r[1] for r in rows(again.controls)] == ["Not operable"]
    again.controls.selection_set("0")
    app.root.update()
    again.toggle_broken()  # repaired
    assert rows(again.controls)[0][1] == "Not tested" and "RIGHT" in again.ask.get()
    again.close()


def test_claude_marks_the_knobs(panel):
    app, window = panel.app, panel.window  # noqa: F811
    claude, _ = fake_claude(SeenPanel(controls=[
        SeenControl(kind="knob", label="COM outer", x=200, y=200, radius=60),
        SeenControl(kind="knob", label="COM inner", x=200, y=200, radius=25)]))
    app.claude_factory = lambda: claude
    app.use_ai.set(True)
    window.load_photo(panel.photo)
    app.wait_idle()
    app.wait_idle()
    assert [c.label for c in window.panel.controls] == ["COM outer", "COM inner"]
    click(window, 0.25, 0.5)
    assert window.selected == 1  # the inner knob lies on top
    assert "COM outer" in window.ask.get()


def test_busy_port_and_unplugged_board_are_explained(app):  # noqa: F811
    def busy(_port):
        raise BoardError("could not open COM7: close MobiFlight Connector")

    window = PanelWindow(app, ports=lambda: [("COM7", "Arduino")], open_board=busy)
    window.connect()
    app.wait_idle()
    assert "MobiFlight Connector" in window.note.get() and not app.alerts

    def write_fails(_data):
        raise OSError("write timeout")

    port = FakeBoard(config=CONFIG)
    port.write = write_fails
    window._open_board = lambda name: BoardReader(name, connection=port)
    window.connect()
    app.wait_idle()
    assert "write timeout" in window.note.get() and str(window.connect_button.cget("state")) == "normal"

    port = FakeBoard(config=CONFIG)
    window._open_board = lambda name: BoardReader(name, connection=port)
    window.connect()
    app.wait_idle()
    assert window.connect_button.cget("text") == "Disconnect"

    def unplugged(_size):
        raise OSError("device gone")

    port.read = unplugged
    wait_for(app, lambda: window.ask.get() == "Connection lost")
    assert window.connect_button.cget("text") == "Connect"
    window.close()


def test_aircraft_loaded_in_the_sim_is_mapped_by_itself(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr("msfs_mapper.gui.SIM_POLL_MS", 20)
    monkeypatch.setattr("msfs_mapper.gui.SIM_RETRY_MS", 20)
    sim = FakeSim(title="Cessna Skyhawk G1000 Asobo")
    app._sim, app.sim_factory = None, lambda: sim
    app.root.after(0, app.watch_sim)
    wait_for(app, lambda: app.profile is not None and app.profile.aircraft.title == sim.info.title)
    assert ("COM 1 MHz", "Bravo Throttle Quadrant", "ap_knob at IAS", "auto") in rows(app.mapping_tree)

    sim.info = sim.info.model_copy(update={"title": "Airbus A320neo", "engine_type": 1, "engine_count": 2})
    wait_for(app, lambda: app.profile.aircraft.title == "Airbus A320neo")
    app.wait_idle()
    assert app.engine.get() == "Jet" and not app.alerts

    # A plane typed in by hand stays, although the sim has another one loaded.
    app.title.set("Cessna 172")
    app.build_mapping(False)
    app.wait_idle()
    wait_for(app, lambda: "Not ticking" in app.sim_info.get())
    assert app.profile.aircraft.title == "Cessna 172"
