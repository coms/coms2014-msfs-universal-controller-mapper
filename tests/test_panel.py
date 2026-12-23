import itertools

import pytest
from PIL import Image

from msfs_mapper.models import Board, BoardInput, Panel, PanelControl
from msfs_mapper.profiles.store import Store
from msfs_mapper.runtime.board import (
    BoardError, BoardReader, Moved, Pushed, Turned, parse_config, parse_event, split_fields)
from msfs_mapper.runtime.panel_test import PanelTest, schematic
from msfs_mapper.vision.panel import SeenControl, SeenPanel, locate_controls

from conftest import fake_claude
from fake_board import FakeBoard

BOARD = Board(name="Radio box", serial="SN-ABC-123", inputs=[
    BoardInput(name=n, kind=k) for n, k in
    [("ENC1", "encoder"), ("ENC2", "encoder"), ("BTN1", "button"), ("BTN2", "button")]])


def reader(board):
    ticks = itertools.count()
    return BoardReader("COM7", connection=board, clock=lambda: next(ticks) * 0.05)


def drain(board_reader, reads=60):
    return [e for _ in range(reads) for e in board_reader.events()]


def test_board_lists_its_inputs_and_reports_turns_by_name():
    port = FakeBoard()
    r = reader(port)
    board = r.connect()
    assert (board.name, board.serial, board.firmware) == ("Radio box", "SN-ABC-123", "mobiflight")
    assert [(i.name, i.kind) for i in board.inputs] == [
        ("ENC1", "encoder"), ("ENC2", "encoder"), ("HDG knob", "encoder"),
        ("BTN1", "button"), ("BTN2", "button"), ("Pot", "analog")]  # the lamp is an output
    assert set(port.asked) == {b"9;", b"12;"}  # questions only: nothing may change the board
    port.turn("ENC1", right=True)
    port.turn("ENC1", right=False, fast=True)
    port.push("BTN1")
    port.say("28,Pot,512;")
    assert drain(r) == [Turned("ENC1", True), Turned("ENC1", False), Pushed("BTN1", True),
                        Pushed("BTN1", False), Moved("Pot", 512)]


def test_our_own_mega_firmware_is_understood_too():
    port = FakeBoard(boot_reads=10**6)
    port.say("READY,1,8,2")
    r = reader(port)
    board = r.connect()
    assert board.firmware == "msfs-mapper"
    assert sum(i.kind == "encoder" for i in board.inputs) == 2
    port.say("E,1,-1")
    port.say("B,3,1")
    assert drain(r) == [Turned("Encoder 2", False), Pushed("Button 4", True)]


def test_our_mega_firmware_reports_a_knob_push_as_part_of_the_knob():
    port = FakeBoard(boot_reads=10**6)
    port.say("READY,2,0,2,2")
    r = reader(port)
    assert [i.name for i in r.connect().inputs] == ["Encoder 1", "Encoder 2", "Encoder 2 push"]
    port.say("P,1,1")
    assert drain(r) == [Pushed("Encoder 2 push", True)]


def test_silent_port_and_odd_messages():
    with pytest.raises(BoardError, match="COM7"):
        reader(FakeBoard(boot_reads=10**6)).connect()
    assert split_fields(r"6,Fuel\, left,2") == ["6", "Fuel, left", "2"]
    assert parse_config("") == [] and parse_config("rubbish:99.1.x:") == []
    assert parse_event(["6", "ENC1", "x"]) is None and parse_event(["5", "OK"]) is None
    assert parse_event(["30", "Mux", "4", "0"]) == Pushed("Mux:4", True)


def two_knobs():
    return PanelTest(Panel(board=BOARD, photo="photo.jpg", controls=[
        PanelControl(label="COM MHz"), PanelControl(label="COM kHz"), PanelControl(label="ENT", kind="button")]))


def test_guided_test_learns_what_each_knob_is():
    test = two_knobs()
    test.start()
    assert "COM MHz" in test.instruction() and "RIGHT" in test.instruction()
    assert test.handle(Turned("ENC2", True)) == [0]
    test.handle(Turned("ENC2", True))  # one more click the same way is not the answer to "left"
    assert "LEFT" in test.instruction()
    test.handle(Turned("ENC2", False))
    assert "PUSH" in test.instruction()
    test.handle(Pushed("BTN1", True))
    assert test.current == 1

    test.handle(Turned("ENC2", True))  # the first knob again
    assert "COM MHz" in test.message and test.panel.controls[1].encoder is None
    test.handle(Turned("ENC1", False))  # wired the other way round
    test.handle(Turned("ENC1", True))
    test.no_push()
    test.handle(Pushed("BTN2", True))
    first, second, button = test.panel.controls
    assert (first.encoder, first.push, first.reversed, first.turns) == ("ENC2", "BTN1", False, True)
    assert (second.encoder, second.push, second.reversed, second.turns) == ("ENC1", None, True, True)
    assert button.push == "BTN2" and test.current is None
    assert [test.state(c) for c in test.panel.controls] == ["Works"] * 3


def test_not_operable_moves_on_and_can_be_undone():
    test = two_knobs()
    test.start()
    test.handle(Turned("ENC2", True))
    for _ in range(12):
        test.handle(Turned("ENC2", True))  # a worn encoder that only ever counts up
    assert "Not operable" in test.message
    test.set_broken(0, True)
    assert test.current == 1 and test.state(test.panel.controls[0]) == "Not operable"
    test.set_broken(0, False)
    test.restart(0)
    assert test.current == 0 and test.panel.controls[0].encoder is None


def test_without_a_picture_each_input_must_answer_for_itself():
    test = PanelTest(Panel(board=BOARD, controls=schematic(BOARD)))
    test.start()
    test.handle(Turned("ENC2", True))
    assert test.panel.controls[0].encoder is None and "ENC2" in test.message
    test.handle(Turned("ENC1", True))
    assert test.panel.controls[0].encoder == "ENC1"


def test_picture_and_configuration_are_saved_together(tmp_path):
    source = tmp_path / "phone.png"
    Image.new("RGB", (3000, 1500), "gray").save(source)
    store = Store(tmp_path / "home")
    panel = Panel(board=BOARD, controls=[PanelControl(label="HDG", encoder="ENC1", broken=True)])
    store.save_panel_photo(panel, source)
    store.save_panel(panel)
    folder = tmp_path / "home" / "panels" / "sn-abc-123"
    assert {p.name for p in folder.iterdir()} == {"panel.json", "photo.jpg"}
    source.unlink()
    [loaded] = Store(tmp_path / "home").load_panels()
    assert loaded == panel
    with Image.open(store.panel_photo(loaded)) as image:
        assert image.size == (1568, 784)


def test_claude_places_the_knobs(tmp_path):
    photo = tmp_path / "photo.jpg"
    Image.new("RGB", (1000, 500)).save(photo)
    claude, messages = fake_claude(SeenPanel(controls=[
        SeenControl(kind="knob", label="COM outer", x=250, y=250, radius=50),
        SeenControl(kind="button", label="", x=5000, y=10, radius=5)]))  # off the picture
    [control] = locate_controls(claude, photo, BOARD)
    assert (control.x, control.y, control.radius, control.label) == (0.25, 0.5, 0.05, "COM outer")
    assert "1000 x 500" in messages.calls[0]["messages"][0]["content"][1]["text"]
