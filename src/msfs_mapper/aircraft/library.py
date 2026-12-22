"""One file per plane model with its own checklists: built-in ones overlaid with the user's."""

from __future__ import annotations

import logging
from functools import cache
from pathlib import Path

import yaml
from pydantic import ValidationError

from msfs_mapper.aircraft.templates import templates
from msfs_mapper.data import function_catalog, list_yaml
from msfs_mapper.models import PHASES, AircraftInfo, AircraftModel, AircraftProfile

log = logging.getLogger(__name__)


@cache
def builtin_models() -> tuple[AircraftModel, ...]:
    return tuple(_validate(raw) for raw in list_yaml("aircraft"))


def read_model(path: Path) -> AircraftModel:
    """Parse and check a plane file. Raises ValueError with a readable message."""
    try:
        return _validate(yaml.safe_load(path.read_text("utf-8")))
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError, ValueError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _validate(raw: object) -> AircraftModel:
    model = AircraftModel.model_validate(raw)
    if model.template not in templates():
        raise ValueError(f"unknown template {model.template!r}; use one of {', '.join(templates())}")
    used = {i.function for c in model.checklists for i in c.items if i.function}
    unknown = (used | set(model.replace_functions.values())) - function_catalog().keys()
    if unknown:
        raise ValueError(f"unknown function ids: {', '.join(sorted(unknown))}")
    for item in (i for c in model.checklists for i in c.items if i.state):
        states = function_catalog()[item.function].states if item.function else {}
        if item.state not in states:
            raise ValueError(f"step {item.challenge!r}: {item.function} has no state {item.state!r}"
                             f"; it has {', '.join(states) or 'none'}")
    return model


class AircraftLibrary:
    def __init__(self, user_dir: Path | None = None):
        self.user_dir = user_dir
        self.models: dict[str, AircraftModel] = {}
        # User files first, so theirs win when two models match the same aircraft.
        for path in sorted(user_dir.glob("*.yaml")) if user_dir and user_dir.is_dir() else []:
            try:
                model = read_model(path)
            except ValueError as exc:  # one bad file must not stop the sim session
                log.warning("skipping plane file %s", exc)
                continue
            self.models[model.id] = model
        self.user_ids = set(self.models)
        for model in builtin_models():
            self.models.setdefault(model.id, model)

    def find(self, aircraft: AircraftInfo) -> AircraftModel | None:
        return next((m for m in self.models.values() if m.match.matches(aircraft)), None)

    def add(self, path: Path) -> tuple[AircraftModel, Path]:
        """Check a plane file and copy it, comments included, into the user's library."""
        if self.user_dir is None:
            raise ValueError("library has no user directory to save into")
        model = read_model(path)
        self.user_dir.mkdir(parents=True, exist_ok=True)
        target = self.user_dir / f"{model.id}.yaml"
        target.write_text(path.read_text("utf-8"), "utf-8")
        self.models = {model.id: model, **{k: v for k, v in self.models.items() if k != model.id}}
        self.user_ids.add(model.id)
        return model, target

    def apply(self, profile: AircraftProfile) -> AircraftProfile:
        """Put the plane's stored checklists in place of generic or AI-written ones."""
        model = self.find(profile.aircraft)
        if model is None:
            return profile
        stored = {c.phase for c in model.checklists}
        checklists = model.checklists + [c for c in profile.checklists if c.phase not in stored]
        checklists.sort(key=lambda c: PHASES.index(c.phase))
        functions = [model.replace_functions.get(f, f) for f in profile.functions]
        functions += [i.function for c in model.checklists for i in c.items if i.function]
        return profile.model_copy(update={
            "checklists": checklists,
            "functions": list(dict.fromkeys(functions)),
        })
