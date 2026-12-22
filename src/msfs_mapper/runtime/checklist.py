"""Which checklist steps are done, ticked by the pilot or from the simulator's state."""

from __future__ import annotations

from collections.abc import Mapping

from msfs_mapper.models import Checklist, ChecklistItem

Step = tuple[int, int]  # (phase index, step index)


class ChecklistProgress:
    """Only the current phase is ticked from the sim: "Beacon OFF" at shutdown is also true
    before engine start. A phase is current until all its steps are ticked, or until the pilot
    picks another one or ticks a step in it.
    """

    def __init__(self, checklists: list[Checklist]):
        self.checklists = checklists
        self.phase = 0
        self.ticked: set[Step] = set()
        # Unticked by hand while the sim says done: left alone until the sim says otherwise.
        self._held: set[Step] = set()

    @property
    def automatic(self) -> bool:
        return any(item.when for checklist in self.checklists for item in checklist.items)

    def toggle(self, step: Step) -> None:
        if step in self.ticked:
            self.ticked.remove(step)
            self._held.add(step)
        else:
            self.ticked.add(step)
            self.phase = step[0]
            self._advance()

    def select_phase(self, phase: int) -> None:
        self.phase = phase

    def reset(self) -> None:
        self.phase = 0
        self.ticked.clear()
        self._held.clear()

    def wanted(self) -> list[str]:
        """Simulation variables the open steps of the current phase depend on."""
        names = [name for step, item in self._current() if step not in self.ticked for name in item.when]
        return list(dict.fromkeys(names))

    def update(self, values: Mapping[str, float | None]) -> bool:
        """Tick what the sim says is done; True if anything was. Unknown values never tick a step."""
        before = len(self.ticked)
        for step, item in self._current():
            if not item.when or step in self.ticked:
                continue
            state = [values.get(name) for name in item.when]
            if None in state:
                continue
            done = all(low <= value <= high for value, (low, high) in zip(state, item.when.values()))
            if not done:
                self._held.discard(step)
            elif step not in self._held and self._in_order(step, item):
                self.ticked.add(step)
        self._advance()
        return len(self.ticked) > before

    def _current(self) -> list[tuple[Step, ChecklistItem]]:
        if self.phase >= len(self.checklists):
            return []
        return [((self.phase, i), item) for i, item in enumerate(self.checklists[self.phase].items)]

    def _in_order(self, step: Step, item: ChecklistItem) -> bool:
        if not item.after_previous:
            return True
        phase, index = step
        items = self.checklists[phase].items
        earlier = [
            i for i in range(index)
            if items[i].when  # a step only the pilot can tick must not block this one
            and (items[i].function == item.function or items[i].when.keys() & item.when.keys())
        ]
        return not earlier or (phase, earlier[-1]) in self.ticked

    def _advance(self) -> None:
        while self.phase < len(self.checklists) - 1 and all(
            step in self.ticked for step, _ in self._current()
        ):
            self.phase += 1
