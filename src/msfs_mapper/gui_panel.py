"""Window that tests a MobiFlight panel on its picture, one highlighted knob at a time."""

from __future__ import annotations

import logging
import queue
import threading
import time
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import filedialog, simpledialog, ttk
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageTk

from msfs_mapper.models import Board, Panel, PanelControl
from msfs_mapper.runtime.board import BoardError, BoardEvent, BoardReader, Turned, list_ports
from msfs_mapper.runtime.panel_test import PanelTest, schematic

if TYPE_CHECKING:
    from msfs_mapper.gui import App
    from msfs_mapper.gui_camera import CameraWindow

log = logging.getLogger(__name__)

POLL_MS = 40
FLASH_SECONDS = 0.35
NO_PORT = "(no board found)"
COLOURS = {
    "Works": "#1b9e3e", "Not operable": "#c62828", "Skipped": "#757575",
    "Partly tested": "#e08a00", "Not tested": "#1e6fd9",
}
CURRENT = "#ffd400"


class PanelWindow:
    def __init__(self, app: App, ports: Callable[[], list[tuple[str, str]]] = list_ports,
                 open_board: Callable[[str], Any] = BoardReader):
        self.app = app
        self.store = app.store
        self._list_ports = ports
        self._open_board = open_board
        self.panel: Panel | None = None
        self.test: PanelTest | None = None
        self.selected: int | None = None
        self._reader: Any | None = None
        self._events: queue.Queue[BoardEvent | Exception] = queue.Queue()
        self._flash: dict[int, float] = {}
        self._photo: Image.Image | None = None
        self._shown: ImageTk.PhotoImage | None = None  # Tk needs us to keep a reference
        self._area = (0, 0, 1, 1)  # x, y, width, height of the picture on the canvas
        self._drag = False
        self._turned_right = False
        self._changed = False
        self.closed = False

        self.window = tk.Toplevel(app.root)
        self.window.title("Test MobiFlight knobs")
        self.window.geometry(f"{app.px(1080)}x{app.px(680)}")
        self.window.minsize(app.px(820), app.px(520))
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.ask = tk.StringVar(value="Connect the board to begin.")
        self.note = tk.StringVar()
        self.saved = tk.StringVar()
        self._build()
        self.refresh_ports()
        self.show_saved_panels()
        self.window.after(POLL_MS, self._poll)

    # ------------------------------------------------------------------ layout

    def _build(self) -> None:
        px = self.app.px
        bar = ttk.Frame(self.window)
        bar.pack(fill="x", padx=8, pady=(8, 4))
        ttk.Label(bar, text="Board").pack(side="left")
        self.port = tk.StringVar()
        self.port_box = ttk.Combobox(bar, textvariable=self.port, state="readonly", width=34)
        self.port_box.pack(side="left", padx=4)
        ttk.Button(bar, text="↻", width=3, command=self.refresh_ports).pack(side="left")
        self.connect_button = ttk.Button(bar, text="Connect", command=self.connect)
        self.connect_button.pack(side="left", padx=4)
        ttk.Button(bar, text="Load picture…", command=self.ask_photo).pack(side="left", padx=(12, 0))
        ttk.Button(bar, text="Take picture…", command=self.take_photo).pack(side="left", padx=(4, 0))
        ttk.Button(bar, text="Find knobs with Claude", command=self.find_knobs).pack(side="left", padx=4)
        ttk.Label(bar, text="Saved").pack(side="left", padx=(12, 4))
        self.saved_panel = tk.StringVar()
        self.saved_box = ttk.Combobox(bar, textvariable=self.saved_panel, state="readonly", width=20)
        self.saved_box.pack(side="left")
        self.saved_box.bind("<<ComboboxSelected>>", lambda _e: self.open_saved(self.saved_box.current()))

        ttk.Label(self.window, textvariable=self.saved, foreground="gray", anchor="w").pack(
            side="bottom", fill="x", padx=8, pady=(0, 6))
        side = ttk.Frame(self.window, width=px(330))
        side.pack(side="right", fill="y", padx=(0, 8), pady=4)
        side.pack_propagate(False)
        ttk.Label(side, textvariable=self.ask, font=("TkDefaultFont", 14, "bold"),
                  wraplength=px(320), justify="left").pack(anchor="w")
        ttk.Label(side, textvariable=self.note, wraplength=px(320), justify="left").pack(anchor="w", pady=(4, 8))
        for row in (
            (("Start / continue", self.start), ("Skip", self.skip), ("No push", self.no_push)),
            (("Not operable", self.toggle_broken), ("Test again", self.retest)),
            (("Rename…", self.rename), ("Knob ↔ button", self.change_kind), ("Remove", self.remove)),
        ):
            frame = ttk.Frame(side)
            frame.pack(anchor="w", pady=2)
            for text, command in row:
                ttk.Button(frame, text=text, command=command).pack(side="left", padx=(0, 4))
        self.controls = self._table(side, ("Knob", "State", "Input"), (120, 90, 110), 8)
        self.controls.bind("<<TreeviewSelect>>", lambda _e: self._pick_row())
        ttk.Label(side, text="Everything on the board, live").pack(anchor="w", pady=(6, 0))
        self.inputs = self._table(side, ("Input", "Kind", "Seen"), (120, 65, 135), 8)

        self.canvas = tk.Canvas(self.window, background="#2b2b2b", highlightthickness=0)
        self.canvas.pack(side="left", fill="both", expand=True, padx=8, pady=4)
        self.canvas.bind("<Configure>", lambda _e: self.draw(resized=True))
        self.canvas.bind("<Button-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._move)
        self.canvas.bind("<ButtonRelease-1>", self._release)

    def _table(self, parent: ttk.Frame, headings: tuple, widths: tuple, height: int) -> ttk.Treeview:
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True, pady=4)
        tree = ttk.Treeview(frame, columns=headings, show="headings", height=height, selectmode="browse")
        for heading, width in zip(headings, widths):
            tree.heading(heading, text=heading)
            tree.column(heading, width=self.app.px(width))
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        return tree

    # ------------------------------------------------------------------- board

    def refresh_ports(self) -> None:
        try:
            self._ports = self._list_ports()
        except ImportError:
            self._ports = []
            self.note.set("Reading a board needs pyserial: pip install msfs-mapper[sim]")
        labels = [f"{port} - {text}" if text != port else port for port, text in self._ports]
        self.port_box.configure(values=labels)
        self.port.set(labels[0] if labels else NO_PORT)

    def connect(self) -> None:
        if self._reader is not None:
            self.disconnect()
            return
        index = self.port_box.current()
        if index < 0:
            self.note.set("No MobiFlight board found on USB. Plug it in and press ↻.")
            return
        port = self._ports[index][0]
        self.ask.set("Connecting… the board restarts, this takes a few seconds.")
        self.connect_button.configure(state="disabled")

        def work() -> tuple[Any, Board] | BoardError:
            reader = None
            try:
                reader = self._open_board(port)
                return reader, reader.connect()
            except ImportError:
                return BoardError("Reading a board needs pyserial: pip install msfs-mapper[sim]")
            except Exception as exc:  # noqa: BLE001 - whatever the driver raises, the user can try again
                log.info("connecting to %s failed: %s", port, exc)
                if reader is not None:
                    reader.close()
                return exc if isinstance(exc, BoardError) else BoardError(f"{port}: {exc}")

        def done(result: tuple[Any, Board] | BoardError) -> None:
            if self.closed:
                if not isinstance(result, BoardError):
                    result[0].close()
                return
            self.connect_button.configure(state="normal")
            if isinstance(result, BoardError):
                self.ask.set("Not connected")
                self.note.set(str(result))
                return
            self._reader, board = result
            self.connect_button.configure(text="Disconnect")
            threading.Thread(target=self._listen, args=(self._reader,), daemon=True).start()
            self.use_board(board)

        self.app.run_task(f"Connecting to {port}", work, done)

    def _listen(self, reader: Any) -> None:
        while reader is self._reader:
            try:
                for event in reader.events():
                    self._events.put(event)
            except Exception as exc:  # noqa: BLE001 - e.g. unplugged; the window must hear about it
                if reader is self._reader:  # not simply closed by us
                    self._events.put(exc)
                return
            time.sleep(0.005)

    def disconnect(self) -> None:
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.close()
        self.connect_button.configure(text="Connect")

    def use_board(self, board: Board) -> None:
        """Continue with this board's saved panel, or start a new one."""
        new = Panel(board=board)
        saved = next((p for p in self.store.load_panels() if p.id == new.id), None)
        if saved:
            saved.board = board  # inputs may have been added or renamed in MobiFlight
            names = {i.name for i in board.inputs}
            for control in saved.controls:
                if {control.encoder, control.push} - {None} - names:
                    control.encoder = control.push = None
                    control.tested_right = control.tested_left = False
        else:
            new.controls = schematic(board)
        self.show_panel(saved or new)
        self.start()

    # ------------------------------------------------------------------- panel

    def show_saved_panels(self) -> None:
        self._saved = self.store.load_panels()
        self.saved_box.configure(values=[p.board.name for p in self._saved])

    def open_saved(self, index: int) -> None:
        self.show_panel(self._saved[index])
        self.start()

    def show_panel(self, panel: Panel) -> None:
        self.panel = panel
        self.test = PanelTest(panel)
        self.selected = None
        self._flash.clear()
        path = self.store.panel_photo(panel)
        self._photo = None
        if path:
            with Image.open(path) as image:
                self._photo = image.convert("RGB")
        self.window.title(f"Test MobiFlight knobs: {panel.board.name}")
        self.saved_panel.set(panel.board.name)
        self.draw(resized=True)
        self.show_tables()

    def ask_photo(self) -> None:
        if not self.panel:
            self.note.set("Connect the board first, so the picture is saved with it.")
            return
        path = filedialog.askopenfilename(
            parent=self.window, title="Picture of the MobiFlight panel",
            filetypes=[("Images", "*.jpg *.jpeg *.png *.webp"), ("All files", "*.*")])
        if path:
            self.load_photo(Path(path))

    def take_photo(self) -> CameraWindow | None:
        from msfs_mapper.gui_camera import CameraWindow

        if not self.panel:
            self.note.set("Connect the board first, so the picture is saved with it.")
            return None
        panel = self.panel

        def taken(photo: Path) -> None:
            if not self.closed and self.panel is panel:
                self.load_photo(photo)

        return CameraWindow(self.app, self.window, "Take a picture of the MobiFlight panel", "panel",
                            taken, open_camera=self.app.open_camera)

    def load_photo(self, photo: Path) -> None:
        panel = self.panel
        if panel is None:
            return
        if not panel.photo:
            panel.controls = []  # the stand-ins; the real knobs are on the picture

        def done(_path: Path) -> None:
            self._save()
            if self.closed or self.panel is not panel:
                return
            self.show_panel(panel)
            self.ask.set("Where are the knobs?")
            self.note.set("Press \"Find knobs with Claude\", or click each knob on the picture. Drag to "
                          "move one. Then press Start.")
            if self.app.use_ai.get() and not panel.controls:
                self.find_knobs()

        self.app.run_task("Loading the picture", lambda: self.store.save_panel_photo(panel, photo), done)

    def find_knobs(self) -> None:
        from msfs_mapper.vision.panel import locate_controls

        panel = self.panel
        photo = self.store.panel_photo(panel) if panel else None
        if photo is None:
            self.note.set("Load a picture first.")
            return
        claude = self.app.mapper().claude
        if claude is None:
            self.note.set("Claude AI is off. Click each knob on the picture yourself.")
            return
        self.note.set("Claude is looking for the knobs…")

        def done(found: list[PanelControl]) -> None:
            # Keep what is already tested; only add knobs that aren't marked yet.
            panel.controls = [c for c in panel.controls if c.encoder or c.push or c.broken] + [
                f for f in found if not any(
                    (c.encoder or c.push or c.broken) and _near(c, f) for c in panel.controls)]
            self._save()
            if self.closed or self.panel is not panel:
                return
            self.show_panel(panel)
            self.start()
            self.note.set(f"Found {len(found)}. Click the picture to add a missing one.")

        self.app.run_task("Finding the knobs", lambda: locate_controls(claude, photo, panel.board), done)

    def _save(self) -> None:
        if self.panel is None:
            return
        self._changed = True
        path = self.store.save_panel(self.panel)
        self.saved.set(f"Picture and configuration saved in {path.parent}")
        self.show_saved_panels()

    # -------------------------------------------------------------------- test

    def start(self) -> None:
        if self.test:
            self.test.start()
            self.selected = self.test.current
            self.refresh()

    def skip(self) -> None:
        self._apply(lambda test: test.skip())

    def no_push(self) -> None:
        self._apply(lambda test: test.no_push())

    def toggle_broken(self) -> None:
        """Marks the selected knob, or takes the mark off again."""
        index = self.selected
        if self.panel and index is not None:
            broken = not self.panel.controls[index].broken
            self._apply(lambda test: test.set_broken(index, broken), follow=broken)

    def retest(self) -> None:
        index = self.selected
        if index is not None:
            self._apply(lambda test: test.restart(index))

    def rename(self) -> None:
        if self.panel is None or self.selected is None:
            return
        control = self.panel.controls[self.selected]
        label = simpledialog.askstring(
            "Label", "What does it say on the panel? Words like COM MHz, COM kHz, HDG, ALT or TRIM "
            "decide what the knob is used for.", initialvalue=control.label, parent=self.window)
        if label is not None:
            self.set_label(self.selected, label)

    def set_label(self, index: int, label: str) -> None:
        self.panel.controls[index].label = label.strip()
        self._apply(lambda test: None, follow=False)

    def change_kind(self) -> None:
        index = self.selected
        if self.panel and index is not None:
            control = self.panel.controls[index]
            control.kind = "button" if control.kind == "knob" else "knob"
            self._apply(lambda test: test.restart(index))

    def remove(self) -> None:
        if self.panel and self.selected is not None:
            del self.panel.controls[self.selected]
            self.selected = None
            self._flash.clear()
            self._apply(lambda test: test.start())

    def _apply(self, change: Callable[[PanelTest], None], follow: bool = True) -> None:
        if not self.test:
            return
        change(self.test)
        if follow:
            self.selected = self.test.current
        self._save()
        self.refresh()

    def _poll(self) -> None:
        if self.closed:
            return
        try:
            turned = False
            while not self._events.empty():
                event = self._events.get_nowait()
                if isinstance(event, Exception):
                    self.disconnect()
                    self.ask.set("Connection lost")
                    self.note.set(str(event))
                elif self.test:
                    self.on_event(event)
                    turned = True
            now = time.monotonic()
            faded = [i for i, until in self._flash.items() if until < now]
            for i in faded:
                del self._flash[i]
            if turned or faded:
                self.draw()
        finally:
            self.window.after(POLL_MS, self._poll)

    def on_event(self, event: BoardEvent) -> None:
        before = self.panel.model_dump()
        for i in self.test.handle(event):
            self._flash[i] = time.monotonic() + FLASH_SECONDS
        self._turned_right = isinstance(event, Turned) and event.clockwise
        if self.panel.model_dump() != before:
            self.selected = self.test.current
            self._save()
        self.refresh()

    # ----------------------------------------------------------------- drawing

    def refresh(self) -> None:
        self.ask.set(self.test.instruction())
        self.note.set(self.test.message)
        self.draw()
        self.show_tables()

    def show_tables(self) -> None:
        tree = self.controls
        tree.delete(*tree.get_children())
        for i, c in enumerate(self.panel.controls):
            tree.insert("", "end", iid=str(i), values=(
                c.label or f"{c.kind} {i + 1}", self.test.state(c),
                " + ".join(n for n in (c.encoder, c.push) if n)))
        if self.selected is not None and tree.exists(str(self.selected)):
            tree.selection_set(str(self.selected))
            tree.see(str(self.selected))
        seen, values = self.test.seen, self.test.values
        top = self.inputs.yview()[0]
        self.inputs.delete(*self.inputs.get_children())
        names = [(i.name, i.kind) for i in self.panel.board.inputs if i.kind != "other"]
        # Inputs behind a shift register or multiplexer only show their names once used.
        names += sorted({(n, "button") for n, what in seen if what == "pressed"} - set(names))
        for name, kind in names:
            if kind == "encoder":
                text = f"{seen[name, 'left']} left, {seen[name, 'right']} right"
            elif kind == "analog":
                text = str(values.get(name, "-"))
            else:
                text = f"{seen[name, 'pressed']} presses"
            self.inputs.insert("", "end", values=(name, kind, text))
        self.inputs.yview_moveto(top)

    def draw(self, resized: bool = False) -> None:
        canvas = self.canvas
        width, height = max(canvas.winfo_width(), 50), max(canvas.winfo_height(), 50)
        if resized:
            if self._photo:
                scale = min(width / self._photo.width, height / self._photo.height)
                size = max(1, round(self._photo.width * scale)), max(1, round(self._photo.height * scale))
                self._shown = ImageTk.PhotoImage(self._photo.resize(size), master=canvas)
            else:
                size, self._shown = (width, height), None
            self._area = ((width - size[0]) // 2, (height - size[1]) // 2, *size)
        canvas.delete("all")
        if self._shown:
            canvas.create_image(self._area[0], self._area[1], image=self._shown, anchor="nw")
        if not self.panel:
            return
        for i, control in enumerate(self.panel.controls):
            self._draw_control(i, control)

    def _draw_control(self, index: int, control: PanelControl) -> None:
        x, y, r = self._circle(control)
        colour = COLOURS[self.test.state(control)]
        current = index == self.test.current
        if index in self._flash:
            self.canvas.create_oval(x - r, y - r, x + r, y + r, fill=CURRENT, outline="", stipple="gray50")
        if current:
            self.canvas.create_oval(x - r - 7, y - r - 7, x + r + 7, y + r + 7, outline=CURRENT, width=6)
        self.canvas.create_oval(x - r, y - r, x + r, y + r, outline=colour, width=4,
                                dash=(6, 4) if index == self.selected and not current else ())
        if control.broken:
            d = r * 0.7
            self.canvas.create_line(x - d, y - d, x + d, y + d, fill=colour, width=4)
            self.canvas.create_line(x - d, y + d, x + d, y - d, fill=colour, width=4)
        step = self.test.step(control) if current else None
        symbol = {"right": "↻", "left": "↺", "push": "●"}.get(step, "")
        if index in self._flash and not symbol:
            symbol = "↻" if self._turned_right else "↺"
        if symbol:
            self._text(x, y, symbol, CURRENT, max(12, int(r)))
        self._text(x, y + r + 16, control.label or f"{control.kind} {index + 1}", "white", 10)

    def _text(self, x: float, y: float, text: str, colour: str, size: int) -> None:
        for dx, dy, fill in ((1, 1, "black"), (-1, -1, "black"), (0, 0, colour)):  # readable on any picture
            self.canvas.create_text(x + dx, y + dy, text=text, fill=fill, font=("TkDefaultFont", size, "bold"))

    def _circle(self, control: PanelControl) -> tuple[float, float, float]:
        left, top, width, height = self._area
        return left + control.x * width, top + control.y * height, max(control.radius * width, 9)

    # ------------------------------------------------------------------- mouse

    def _hit(self, x: int, y: int) -> int | None:
        """The smallest circle under the pointer: an inner knob sits on top of its outer ring."""
        hits = []
        for i, control in enumerate(self.panel.controls if self.panel else []):
            cx, cy, r = self._circle(control)
            if (x - cx) ** 2 + (y - cy) ** 2 <= r * r:
                hits.append((r, i))
        return min(hits)[1] if hits else None

    def _press(self, event: tk.Event) -> None:
        if not self.panel:
            return
        hit = self._hit(event.x, event.y)
        if hit is None:
            self.add_control(event.x, event.y)
            return
        self.selected = hit
        self.show_tables()
        self.draw()

    def add_control(self, x: int, y: int) -> None:
        left, top, width, height = self._area
        fx, fy = (x - left) / width, (y - top) / height
        if not self._photo or not (0 <= fx <= 1 and 0 <= fy <= 1):
            return
        size = self.panel.controls[-1].radius if self.panel.controls else 0.03
        self.panel.controls.append(PanelControl(x=fx, y=fy, radius=size))
        self.selected = len(self.panel.controls) - 1
        self._save()
        if self.test.current is None:
            self.test.start()
        self.refresh()

    def _move(self, event: tk.Event) -> None:
        if self.panel and self.selected is not None:
            left, top, width, height = self._area
            control = self.panel.controls[self.selected]
            control.x = min(max((event.x - left) / width, 0), 1)
            control.y = min(max((event.y - top) / height, 0), 1)
            self._drag = True
            self.draw()

    def _release(self, _event: tk.Event) -> None:
        if self._drag:
            self._drag = False
            self._save()

    def _pick_row(self) -> None:
        selection = self.controls.selection()
        if selection and int(selection[0]) != self.selected:
            self.selected = int(selection[0])
            self.draw()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.disconnect()
        self.window.destroy()
        if self._changed:
            self.app.panels_changed()


def _near(a: PanelControl, b: PanelControl) -> bool:
    """The same control marked twice; concentric knobs share a centre but not a size."""
    size = max(a.radius, b.radius)
    return abs(a.x - b.x) < size and abs(a.y - b.y) < size and min(a.radius, b.radius) > 0.7 * size
