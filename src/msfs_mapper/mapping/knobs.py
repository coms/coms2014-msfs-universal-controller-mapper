"""Give scarce knobs to the jobs that need them: the COM radio first, then shared selector knobs.

The COM 1 radio goes on, in this order:

1. MobiFlight knobs, always two different ones: one for MHz, one for kHz;
2. a shared knob with a selector switch (Honeycomb Bravo), which keeps heading, altitude and
   vertical speed on its other positions;
3. the keyboard knob, stepping between MHz and kHz when pressed.

NAV 1 and COM 2 get whatever pairs are left once the aircraft's own functions have their controls.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator

from msfs_mapper.models import (
    AircraftProfile,
    Binding,
    ControlKind,
    ControllerSetup,
    KnobPosition,
    PhysicalControl,
    SetupDevice,
    SimFunction,
)

RADIOS = ("com1", "nav1", "com2")
RADIO_FUNCTIONS = tuple(f"{radio}_{part}" for radio in RADIOS for part in ("mhz", "khz", "swap"))
# Only COM 1 is reported when there is no control for it; the others are a bonus.
OPTIONAL_FUNCTIONS = frozenset(f for f in RADIO_FUNCTIONS if not f.startswith("com1"))

RADIO_WORDS = {"com1": r"com\s*1?", "com2": r"com\s*2", "nav1": r"nav\s*1?"}
PART_WORDS = {
    "mhz": r"mhz|outer|big|large|coarse|whole",
    "khz": r"khz|inner|small|fine|fract\w*",
}

Place = tuple[SetupDevice, PhysicalControl]


def with_radios(profile: AircraftProfile) -> AircraftProfile:
    """Every aircraft has radios, also in profiles saved before radios could be mapped."""
    missing = [f for f in RADIO_FUNCTIONS if f not in profile.functions]
    return profile.model_copy(update={"functions": profile.functions + missing}) if missing else profile


def knob_inventory(setup: ControllerSetup) -> str:
    """Changes whenever different knobs can be used, so saved mappings know to re-plan them."""
    return "|".join(
        f"{d.key}/{c.id}/{c.label}/{int(c.reversed)}"
        for d in setup.devices for c in d.controls
        if d.automatic or c.positions or "radio.mhz" in c.roles
    )


def is_planned(binding: Binding) -> bool:
    """Bindings this module makes; the AI pass must leave them as they are."""
    return binding.position is not None or binding.function in RADIO_FUNCTIONS


def is_mobiflight(device: SetupDevice) -> bool:
    return device.definition is not None and device.definition.manufacturer == "MobiFlight"


class KnobPlan:
    """Places functions on free controls. `free` is shared with the mapper and shrinks as we go."""

    def __init__(
        self, functions: dict[str, SimFunction], wanted: list[str], free: list[Place],
        bindings: list[Binding], shared_with_mobiflight: set[str],
        score: Callable[[SimFunction, PhysicalControl], int],
    ):
        self.functions = functions
        self.wanted = wanted
        self.free = free
        self.bindings = bindings
        self.shared = shared_with_mobiflight
        self._score = score

    def needed(self, function: str) -> bool:
        return (function in self.wanted and function in self.functions
                and all(b.function != function for b in self.bindings))

    def tune(self, radios: tuple[str, ...]) -> None:
        for radio in radios:
            parts = [p for p in ("mhz", "khz") if self.needed(f"{radio}_{p}")]
            if parts:
                chosen = self._separate_knobs(radio, parts) or self._shared_knob(radio, parts)
                if not chosen:
                    continue
                self.bindings.extend(chosen)
            if self.needed(f"{radio}_swap"):
                self._swap(radio)

    def _separate_knobs(self, radio: str, parts: list[str]) -> list[Binding]:
        if self.shared & {f"{radio}_{p}" for p in parts}:
            return []  # already on the MobiFlight panel; doubling belongs on other hardware
        knobs = [p for p in self.free if p[1].kind == ControlKind.ENCODER and not p[1].positions
                 and {"radio.mhz", "radio.khz"} & set(p[1].roles)]
        chosen: dict[str, Place] = {}
        for part in parts:
            left = [k for k in knobs if k not in chosen.values()]
            if not left:
                return []  # MHz and kHz only ever go on two different knobs
            chosen[part] = max(left, key=lambda k: _suits(k[1], radio, part))
        for place in chosen.values():
            self.free.remove(place)
        return [Binding(device=d.key, control=c.id, function=f"{radio}_{part}",
                        reason=f"{'MHz' if part == 'mhz' else 'kHz'} knob: {c.label or c.id}")
                for part, (d, c) in chosen.items()]

    def _shared_knob(self, radio: str, parts: list[str]) -> list[Binding]:
        # A selector shows what the knob does, so it goes before one stepped blindly by a button.
        for device, control in sorted(self._selectors(), key=lambda p: p[1].cycle_button is not None):
            spots = {part: next((q for q in self._open(device, control) if f"radio.{part}" in q.roles), None)
                     for part in parts}
            if all(spots.values()):
                return [self._at(device, control, spot, f"{radio}_{part}") for part, spot in spots.items()]
        return []

    def use_mobiflight_knobs(self) -> None:
        """MobiFlight knobs for the aircraft's own knob functions, unless a control made for the
        job (a trim wheel, a flap lever) is there."""
        for function in self.wanted:
            spec = self.functions.get(function)
            if (
                spec is None or not self.needed(function) or function in RADIO_FUNCTIONS
                or function in self.shared or spec.preferred_kinds[:1] != [ControlKind.ENCODER]
            ):
                continue
            knobs = [p for p in self.free if is_mobiflight(p[0]) and p[1].kind == ControlKind.ENCODER]
            best = max(knobs, key=lambda p: self._score(spec, p[1]), default=None)
            if best is None or self._score(spec, best[1]) == 0:
                continue
            if self._score(spec, best[1]) < self._best_dedicated(spec, but=knobs):
                continue
            self.free.remove(best)
            self.bindings.append(Binding(device=best[0].key, control=best[1].id, function=function,
                                         reason=f"MobiFlight knob: {best[1].label or best[1].id}"))

    def _best_dedicated(self, spec: SimFunction, but: list[Place] = ()) -> int:
        return max((self._score(spec, c) for d, c in self.free if (d, c) not in but and not c.positions), default=0)

    def fill_positions(self) -> None:
        """Put heading, altitude... on the selector positions named after them."""
        for device, control in list(self._selectors()):
            for position in self._open(device, control):
                for function in self.wanted:
                    if (
                        self.needed(function) and self.functions[function].roles[:1]
                        and self.functions[function].roles[0] in position.roles
                        and function not in RADIO_FUNCTIONS
                        # A control named for the job (a keyboard knob set to heading) goes first.
                        and self._best_dedicated(self.functions[function]) < 100
                    ):
                        self.bindings.append(self._at(device, control, position, function))
                        break

    def release_selectors(self) -> None:
        """A shared knob with a job is taken; one without any is an ordinary knob."""
        used = {(b.device, b.control) for b in self.bindings}
        self.free[:] = [p for p in self.free if (p[0].key, p[1].id) not in used]

    def _swap(self, radio: str) -> None:
        knobs = [b for b in self.bindings if b.function in (f"{radio}_khz", f"{radio}_mhz")]
        knobs.sort(key=lambda b: b.function.endswith("mhz"))
        pushes = [(b.device, f"{b.control}:push") for b in knobs]
        near = {b.device for b in knobs}

        def rank(place: Place) -> int:
            device, control = place
            if (device.key, control.id) in pushes:
                return 100 - pushes.index((device.key, control.id))
            if control.id.endswith(":push"):
                return 0  # the push of some other knob
            if "radio.swap" in control.roles:
                return 20 + 10 * (device.key in near) + _suits(control, radio, "")
            # The Mega with our own firmware has nothing but unlabelled buttons.
            return 60 if not control.roles and is_mobiflight(device) and device.key in near else 0

        buttons = [p for p in self.free if p[1].kind == ControlKind.BUTTON]
        best = max(buttons, key=rank, default=None)
        if best is not None and rank(best) > 0:
            self.free.remove(best)
            self.bindings.append(Binding(device=best[0].key, control=best[1].id, function=f"{radio}_swap",
                                         reason=f"next to the {radio} knobs: {best[1].label or best[1].id}"))

    def _selectors(self) -> Iterator[Place]:
        return (p for p in self.free if p[1].positions)

    def _open(self, device: SetupDevice, control: PhysicalControl) -> list[KnobPosition]:
        used = {b.position for b in self.bindings if (b.device, b.control) == (device.key, control.id)}
        return [p for p in control.positions if p.label not in used]

    @staticmethod
    def _at(device: SetupDevice, control: PhysicalControl, position: KnobPosition, function: str) -> Binding:
        return Binding(device=device.key, control=control.id, function=function, position=position.label,
                       reason=f"{control.label or control.id}, set to {position.label}")


def _suits(control: PhysicalControl, radio: str, part: str) -> int:
    """How well a printed label matches this radio and digit group."""
    text = f"{control.label} {control.mobiflight_input}".lower().replace("_", " ")

    def says(words: str) -> bool:
        return re.search(rf"(?<![a-z])(?:{words})(?![a-z0-9])", text) is not None

    score = 0
    if says(RADIO_WORDS[radio]):
        score += 4
    elif any(says(words) for other, words in RADIO_WORDS.items() if other != radio):
        score -= 4
    for name, words in PART_WORDS.items():
        if part and says(words):
            score += 2 if name == part else -2
    return score
