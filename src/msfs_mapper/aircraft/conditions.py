"""Work out from a checklist step's `state` how the simulator shows that it is done."""

from __future__ import annotations

from msfs_mapper.data import function_catalog
from msfs_mapper.models import AircraftProfile, ChecklistItem

ALL_ENGINES = ":n"  # in functions.yaml: the condition must hold on every engine


def add_conditions(profile: AircraftProfile) -> AircraftProfile:
    """Fill in `when` for steps that name a state their function defines; the rest stay manual.

    Add-on controls (custom functions) have no states: their aircraft ignore the standard events,
    so the standard variables can't be trusted for them either.
    """
    engines = max(profile.aircraft.engine_count, 1)
    return profile.model_copy(update={"checklists": [
        checklist.model_copy(update={"items": [_with_condition(i, engines) for i in checklist.items]})
        for checklist in profile.checklists
    ]})


def _with_condition(item: ChecklistItem, engines: int) -> ChecklistItem:
    function = function_catalog().get(item.function or "")
    if item.when or function is None or item.state not in function.states:
        return item
    when = {}
    for name, band in function.states[item.state].items():
        if name.endswith(ALL_ENGINES):
            when |= {f"{name.removesuffix(ALL_ENGINES)}:{n}": band for n in range(1, engines + 1)}
        else:
            when[name] = band
    return item.model_copy(update={"when": when, "after_previous": True})
