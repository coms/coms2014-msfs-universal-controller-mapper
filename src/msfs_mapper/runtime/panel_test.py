"""Guided test of a MobiFlight panel: highlight a knob on its picture, ask for a turn and a push.

What the board reports back tells which input sits behind which knob on the picture, whether it
turns both ways, and which button its push is. Pure logic; the window is gui_panel.py.
"""

from __future__ import annotations

from collections import Counter
from typing import Literal

from msfs_mapper.models import Board, Panel, PanelControl
from msfs_mapper.runtime.board import BoardEvent, Moved, Pushed, Turned

Step = Literal["right", "left", "push"]
ASK = {
    "right": "Turn it to the RIGHT (clockwise)",
    "left": "Now turn it to the LEFT (counter-clockwise)",
    "push": "PUSH it",
}


class PanelTest:
    def __init__(self, panel: Panel):
        self.panel = panel
        self.current: int | None = None
        self.message = ""
        self.seen: Counter[tuple[str, str]] = Counter()  # (input, "right"/"left"/"pressed")
        self.values: dict[str, int] = {}
        self._same = 0  # turns in the wrong direction while waiting for the other one

    # ------------------------------------------------------------------ progress

    def step(self, control: PanelControl) -> Step | None:
        """What still has to be tried on this control, or None when it is finished."""
        if control.broken or control.skipped:
            return None
        if control.kind == "button":
            return None if control.push else "push"
        if not control.tested_right:
            return "right"
        if not control.tested_left:
            return "left"
        return None if control.push or control.no_push else "push"

    def start(self) -> None:
        """Go to the first control that is not finished."""
        self.message = ""
        self.current = next((i for i, c in enumerate(self.panel.controls) if self.step(c)), None)

    def restart(self, index: int) -> None:
        """Test one control again from the beginning."""
        control = self.panel.controls[index]
        control.encoder = control.push = None
        control.reversed = control.tested_right = control.tested_left = False
        control.no_push = control.skipped = control.broken = False
        self.message = ""
        self.current = index

    def instruction(self) -> str:
        if not self.panel.controls:
            return "Mark the knobs on the picture first."
        if self.current is None:
            return "All knobs on the picture are done."
        control = self.panel.controls[self.current]
        step = self.step(control)
        name = control.label or f"{control.kind} {self.current + 1}"
        return f"{name}: {ASK[step]}" if step else name

    # -------------------------------------------------------------------- answers

    def handle(self, event: BoardEvent) -> list[int]:
        """Take in one board event. Returns the controls to light up on the picture."""
        if isinstance(event, Moved):
            self.values[event.name] = event.value
            return []
        if isinstance(event, Pushed) and not event.pressed:
            return []
        if isinstance(event, Turned):
            self.seen[event.name, "right" if event.clockwise else "left"] += 1
        else:
            self.seen[event.name, "pressed"] += 1
        self._answer(event)
        return [i for i, c in enumerate(self.panel.controls) if self._is(c, event)]

    @staticmethod
    def _is(control: PanelControl, event: BoardEvent) -> bool:
        return event.name == (control.encoder if isinstance(event, Turned) else control.push)

    def _answer(self, event: BoardEvent) -> None:
        if self.current is None:
            return
        control = self.panel.controls[self.current]
        step = self.step(control)
        owner = next((c for c in self.panel.controls if c is not control and self._is(c, event)), None)
        if owner is None and isinstance(event, Turned if control.kind == "knob" else Pushed):
            owner = next((c for c in self.panel.controls
                          if c is not control and control.expects and c.expects == event.name), None)
        if owner:
            self.message = f"That was {owner.label or event.name}. Use the highlighted one."
            return
        if step == "push":
            if isinstance(event, Pushed):
                control.push = event.name
                self._next(f"Push works ({event.name}).")
            elif event.name != control.encoder:
                self.message = f"{event.name} turned. Push the highlighted one instead."
            return
        if step is None or isinstance(event, Pushed):
            self.message = f"{event.name} was pressed. Turn the highlighted knob." if step else ""
            return
        if step == "right":
            control.encoder = event.name
            control.reversed = not event.clockwise
            control.tested_right = True
            self._same = 0
            self.message = f"Right works ({event.name})."
        elif event.name != control.encoder:
            self.message = f"That was {event.name}. Use the highlighted knob."
        elif event.clockwise == control.reversed:
            control.tested_left = True
            self.message = "Left works."
        else:
            self._same += 1
            self.message = ("Still the same direction. If you are turning it left, mark it Not operable."
                            if self._same > 10 else f"Right works ({event.name}).")

    def no_push(self) -> None:
        if self.current is not None:
            self.panel.controls[self.current].no_push = True
            self._next("No push.")

    def skip(self) -> None:
        if self.current is not None:
            self.panel.controls[self.current].skipped = True
            self._next("Skipped.")

    def set_broken(self, index: int, broken: bool) -> None:
        self.panel.controls[index].broken = broken
        if self.current == index or self.current is None:
            self.start()

    def _next(self, message: str) -> None:
        self.start()
        self.message = message

    # -------------------------------------------------------------------- summary

    def state(self, control: PanelControl) -> str:
        if control.broken:
            return "Not operable"
        if control.skipped:
            return "Skipped"
        if self.step(control) is None:
            return "Works"
        return "Partly tested" if control.encoder or control.push else "Not tested"


def schematic(board: Board) -> list[PanelControl]:
    """Stand-in controls in rows, for testing without a picture: one per input the board has."""
    names = [(i.name, i.kind) for i in board.inputs if i.kind in ("encoder", "button")]
    columns = 6
    rows = max(1, -(-len(names) // columns))
    return [
        PanelControl(label=name, expects=name, kind="knob" if kind == "encoder" else "button",
                     x=(n % columns + 0.5) / columns, y=(n // columns + 0.5) / rows, radius=0.05)
        for n, (name, kind) in enumerate(names)
    ]
