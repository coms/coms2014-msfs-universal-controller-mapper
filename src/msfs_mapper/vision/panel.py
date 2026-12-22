"""Find the knobs and buttons on a picture of a MobiFlight panel."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from PIL import Image
from pydantic import BaseModel, Field

from msfs_mapper.ai import Claude, image_block
from msfs_mapper.models import Board, PanelControl


class SeenControl(BaseModel):
    kind: Literal["knob", "button"]
    label: str = Field(description="Text printed at this control, with 'outer'/'inner' for concentric knobs")
    x: int = Field(description="Centre, pixels from the left edge")
    y: int = Field(description="Centre, pixels from the top edge")
    radius: int = Field(description="Radius of the control in pixels")


class SeenPanel(BaseModel):
    controls: list[SeenControl]


SYSTEM = """You locate controls on a photo of a home-built flight simulator panel.
List every rotary knob (encoder) and push button you can see, left to right, top to bottom, with
its centre and radius in pixels. Transcribe the text printed at each one; leave the label empty
when there is none rather than guessing. A dual concentric knob is two entries with the same
centre: the large outer ring first, then the small inner knob. Leave out displays, lamps, toggle
switches, screws and keyboards."""


def locate_controls(claude: Claude, photo: Path, board: Board) -> list[PanelControl]:
    """`photo` must be a stored panel picture: already upright and no larger than Claude looks at."""
    with Image.open(photo) as image:
        width, height = image.size
    names = {kind: [i.name for i in board.inputs if i.kind == kind] for kind in ("encoder", "button")}
    seen = claude.structured(
        system=SYSTEM,
        content=[
            image_block(photo),
            {"type": "text", "text": (
                f"The picture is {width} x {height} pixels. The board reports "
                f"{len(names['encoder'])} rotary encoders named {names['encoder']} and "
                f"{len(names['button'])} buttons named {names['button']}; an encoder's own push is "
                "one of those buttons and is not a separate control on the picture.")},
        ],
        output=SeenPanel,
        effort="medium",
    )
    return [
        PanelControl(label=c.label, kind=c.kind, x=c.x / width, y=c.y / height,
                     radius=min(max(c.radius / width, 0.01), 0.2))
        for c in seen.controls if 0 <= c.x <= width and 0 <= c.y <= height
    ]
