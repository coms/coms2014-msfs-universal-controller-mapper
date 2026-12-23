"""Desktop window: hardware, MobiFlight import, aircraft and the resulting mapping in one place.

Built on tkinter, which ships with Python on Windows, so the GUI needs no extra install.
Slow work (USB scan, SimConnect, Claude calls) runs on a worker thread; results come back to
the Tk thread through a queue polled with `after`, because Tk widgets are not thread-safe.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont
from typing import TYPE_CHECKING, Any

import anthropic

from msfs_mapper.ai import AIError, Claude
from msfs_mapper.aircraft.library import AircraftLibrary
from msfs_mapper.data import function_catalog
from msfs_mapper.devices.mobiflight import is_board, is_knob_push
from msfs_mapper.firmware_config import load_mobiflight_config, save_mobiflight_config
from msfs_mapper.mapping.engine import control_names, functions_for
from msfs_mapper.mobiflight import MobiFlightError
from msfs_mapper.mobiflight_export import ExportResult
from msfs_mapper.models import (
    AircraftInfo,
    AircraftProfile,
    Binding,
    ControllerSetup,
    DetectedDevice,
    KeyboardKnob,
    MappingProfile,
    MobiFlightImport,
)
from msfs_mapper.pipeline import Mapper, generate_mapping  # noqa: F401 - generate_mapping re-exported
from msfs_mapper.profiles.store import Store
from msfs_mapper.runtime.camera import Camera
from msfs_mapper.runtime.checklist import ChecklistProgress
from msfs_mapper.runtime.keyboard import KEY_PRESETS, KEYBOARD_INDEX, KNOB_ROLES, PRESS_ROLES, choice_for
from msfs_mapper.vision.layout import POSITIONS

if TYPE_CHECKING:
    from msfs_mapper.gui_camera import CameraWindow
    from msfs_mapper.gui_panel import PanelWindow

log = logging.getLogger(__name__)

ENGINE_TYPES = {"Piston": 0, "Jet": 1, "Turbine (heli)": 3, "Turboprop": 5}
NOT_RECOGNISED = "(not recognised)"
UNTICKED, TICKED = "☐", "☑"
SIM_POLL_MS = 1000  # how often checklist steps are compared with the sim
SIM_RETRY_MS = 10_000  # how often to look for the sim while it isn't running


def detect_usb() -> list[DetectedDevice]:
    from msfs_mapper.devices.discovery import PygameBackend  # needs pygame (msfs-mapper[sim])

    return PygameBackend().list_devices()


def open_sim() -> Any:
    from msfs_mapper.aircraft.detect import SimState  # needs SimConnect (msfs-mapper[sim])

    return SimState()


class App:
    def __init__(
        self,
        root: tk.Tk,
        store: Store,
        detect: Callable[[], list[DetectedDevice]] = detect_usb,
        claude_factory: Callable[[], Claude] | None = None,
        use_ai: bool = True,
        sim_factory: Callable[[], Any] = open_sim,
    ):
        self.root = root
        self.store = store
        self.detect = detect
        self.claude_factory = claude_factory or (lambda: Claude(api_key=store.load_api_key()))
        self.detected: list[DetectedDevice] = []
        self.setup = ControllerSetup()
        self.profile: AircraftProfile | None = None
        self.mapping: MappingProfile | None = None
        self.last_export: ExportResult | None = None
        self.progress = ChecklistProgress([])
        self.sim_factory = sim_factory
        self._library = AircraftLibrary()
        self._sim: Any | None = None  # only touched by the one sim-reading thread at a time
        self._sim_aircraft: AircraftInfo | None = None
        self._sim_title: str | None = None  # the aircraft the sim had loaded when we last looked
        self.panel_window: PanelWindow | None = None
        self.open_camera: Callable[[int], Any] = Camera  # tests swap in a fake camera
        self._results: queue.Queue[Callable[[], None]] = queue.Queue()
        self._busy = 0

        # Pixel sizes below are written for 96 DPI; scale them to the display's real DPI.
        self.scale = max(1.0, root.winfo_fpixels("1i") / 96)
        root.title("MSFS Controller Mapper")
        root.geometry(f"{self.px(1000)}x{self.px(700)}")
        root.minsize(self.px(800), self.px(620))
        # Treeview rows have a fixed pixel height; size them to the font so text isn't clipped.
        line = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        ttk.Style(root).configure("Treeview", rowheight=line + self.px(4))
        self.use_ai = tk.BooleanVar(value=use_ai)
        self.status = tk.StringVar(value="Ready")
        self._build()
        self.show_mobiflight()  # a project imported in an earlier session shows straight away
        self.show_export()
        root.after(100, self._poll)
        root.after(SIM_POLL_MS, self.watch_sim)
        self.refresh_devices()

    def px(self, pixels: int) -> int:
        return round(pixels * self.scale)

    # ------------------------------------------------------------------ layout

    def _build(self) -> None:
        # Pack order matters: Tk gives space to widgets in packing order and squeezes out the
        # last ones when the window is small. Fixed-size rows go first, expanding tables last.
        pad = {"padx": 8, "pady": 4}
        ttk.Label(self.root, textvariable=self.status, relief="sunken", anchor="w").pack(
            fill="x", side="bottom")
        bar = ttk.Frame(self.root)
        bar.pack(fill="x", **pad)
        ttk.Button(bar, text="Refresh devices", command=self.refresh_devices).pack(side="left")
        ttk.Button(bar, text="Scan setup photo…", command=self.ask_photo).pack(side="left", padx=(4, 0))
        ttk.Button(bar, text="Take setup photo…", command=self.take_photo).pack(side="left", padx=4)
        ttk.Button(bar, text="Keyboard knob…", command=self.open_knob_dialog).pack(side="left")
        ttk.Button(bar, text="Test MobiFlight knobs…", command=self.open_panel_window).pack(
            side="left", padx=(4, 0))
        ttk.Button(bar, text="Configure Mega pins…", command=self.configure_mega).pack(side="left", padx=4)
        ttk.Button(bar, text="API key…", command=self.open_api_key_dialog).pack(side="left")

        hardware = ttk.LabelFrame(self.root, text="Hardware")
        hardware.pack(fill="x", **pad)
        self.devices = self._tree(
            hardware, ("name", "kind", "id", "catalog", "position", "controls"),
            ("Device", "Connected via", "ID", "Recognised as", "Position", "Controls"), height=5,
            widths=(220, 100, 110, 220, 80, 160),
        )
        self.devices.bind("<Double-1>", lambda _e: self.edit_position())

        aircraft = ttk.LabelFrame(self.root, text="Aircraft")
        aircraft.pack(fill="x", **pad)
        self.title = tk.StringVar()
        self.engine = tk.StringVar(value="Piston")
        self.engines = tk.IntVar(value=1)
        self.retractable = tk.BooleanVar()
        self.helicopter = tk.BooleanVar()
        ttk.Label(aircraft, text="Title").grid(row=0, column=0, sticky="w", padx=4, pady=4)
        ttk.Entry(aircraft, textvariable=self.title, width=36).grid(row=0, column=1, sticky="we")
        ttk.Label(aircraft, text="Engine").grid(row=0, column=2, padx=(12, 4))
        ttk.Combobox(aircraft, textvariable=self.engine, values=list(ENGINE_TYPES), width=10,
                     state="readonly").grid(row=0, column=3)
        ttk.Label(aircraft, text="Engines").grid(row=0, column=4, padx=(12, 4))
        ttk.Spinbox(aircraft, from_=1, to=4, textvariable=self.engines, width=3).grid(row=0, column=5)
        ttk.Checkbutton(aircraft, text="Retractable gear", variable=self.retractable).grid(
            row=0, column=6, padx=12)
        ttk.Checkbutton(aircraft, text="Helicopter", variable=self.helicopter).grid(row=0, column=7)
        buttons = ttk.Frame(aircraft)
        buttons.grid(row=1, column=0, columnspan=8, sticky="w", padx=4, pady=(0, 6))
        ttk.Button(buttons, text="Read from sim", command=self.read_from_sim).pack(side="left")
        ttk.Button(buttons, text="Build mapping", command=lambda: self.build_mapping(False)).pack(
            side="left", padx=4)
        ttk.Button(buttons, text="Rebuild", command=lambda: self.build_mapping(True)).pack(side="left")
        ttk.Checkbutton(buttons, text="Use Claude AI", variable=self.use_ai).pack(side="left", padx=12)
        aircraft.columnconfigure(1, weight=1)

        tabs = ttk.Notebook(self.root)
        tabs.pack(fill="both", expand=True, **pad)
        mapping_tab = ttk.Frame(tabs)
        tabs.add(mapping_tab, text="Mapping")
        ttk.Button(mapping_tab, text="Lock / unlock selected", command=self.toggle_lock).pack(
            side="bottom", anchor="w", pady=4)
        self.mapping_tree = self._tree(
            mapping_tab, ("function", "device", "control", "source"),
            ("Function", "Assigned to", "Control", "Source"),
        )

        mf_tab = ttk.Frame(tabs)
        tabs.add(mf_tab, text="MobiFlight")
        self._build_mobiflight_settings(mf_tab)
        ttk.Label(mf_tab, text="Double-click an input to set which function it operates.").pack(
            side="bottom", anchor="w", pady=4)
        self.mf_tree = self._tree(
            mf_tab, ("module", "input", "type", "description", "function", "command"),
            ("Panel", "Input", "Kind", "Description", "Function", "Command"), height=6,
        )
        self.mf_tree.bind("<Double-1>", lambda _e: self.edit_mobiflight_function())
        self._build_checklist(tabs)
        self.tabs = tabs

    def _build_checklist(self, tabs: ttk.Notebook) -> None:
        self.checklist_tab = tab = ttk.Frame(tabs)
        tabs.add(tab, text="Checklist")
        self.checklist_info = tk.StringVar(value="Build a mapping to see the aircraft's checklist.")
        ttk.Label(tab, textvariable=self.checklist_info).pack(anchor="w", padx=4, pady=(4, 0))
        bottom = ttk.Frame(tab)
        bottom.pack(side="bottom", fill="x", pady=4)
        ttk.Button(bottom, text="Untick all", command=self.reset_checklist).pack(side="left")
        self.auto_tick = tk.BooleanVar(value=True)
        ttk.Checkbutton(bottom, text="Tick steps from the simulator", variable=self.auto_tick,
                        command=lambda: self.sim_info.set("")).pack(side="left", padx=12)
        self.sim_info = tk.StringVar()
        ttk.Label(bottom, textvariable=self.sim_info, foreground="gray").pack(side="left")
        tree = self.checklist_tree = self._tree(
            tab, ("done", "step", "action", "auto", "control"), ("", "Step", "Do", "Ticked by", "Your control"),
            widths=(30, 200, 325, 70, 335),
        )
        tree.column("done", stretch=False, anchor="center")
        tree.column("auto", stretch=False, anchor="center")
        bold = tkfont.nametofont("TkDefaultFont").copy()
        bold.configure(weight="bold")
        self._bold = bold  # Tk drops a font once Python no longer refers to it
        tree.tag_configure("phase", font=bold)
        tree.tag_configure("missing", foreground="#b00020")
        tree.tag_configure("done", foreground="gray")
        tree.bind("<ButtonRelease-1>", lambda e: self.toggle_step(tree.identify_row(e.y)))
        tree.bind("<space>", lambda _e: self.toggle_step(tree.focus()))

    def _build_mobiflight_settings(self, parent: ttk.Frame) -> None:
        """Import and export settings for MobiFlight Connector, always visible above the table."""
        box = ttk.LabelFrame(parent, text="MobiFlight Connector")
        box.pack(fill="x", padx=4, pady=4)
        box.columnconfigure(2, weight=1)
        ttk.Button(box, text="Import project…", command=self.ask_mobiflight).grid(
            row=0, column=0, padx=4, pady=4, sticky="w")
        ttk.Button(box, text="Clear", command=self.clear_mobiflight).grid(row=0, column=1, pady=4, sticky="w")
        self.project_info = tk.StringVar()
        ttk.Label(box, textvariable=self.project_info).grid(row=0, column=2, sticky="w", padx=8)

        self.share_mf = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            box, variable=self.share_mf, command=lambda: self.set_mobiflight_sharing(self.share_mf.get()),
            text="Also map MobiFlight buttons and knobs to my other buttons and knobs "
                 "(switches and levers are never doubled)",
        ).grid(row=1, column=0, columnspan=3, sticky="w", padx=4)

        self.export_mf = tk.BooleanVar(value=self.store.load_settings().export_mobiflight)
        ttk.Checkbutton(
            box, variable=self.export_mf, command=lambda: self.set_export(self.export_mf.get()),
            text="Export my automatic mapping into a MobiFlight project, so MobiFlight runs it",
        ).grid(row=2, column=0, columnspan=3, sticky="w", padx=4, pady=(4, 0))
        folder = ttk.Frame(box)
        folder.grid(row=3, column=0, columnspan=3, sticky="we", padx=(24, 4))
        # Buttons before the path, so a long path can't push them out of the window.
        ttk.Label(folder, text="Export folder:").pack(side="left")
        ttk.Button(folder, text="Change…", command=self.ask_export_folder).pack(side="left", padx=4)
        ttk.Button(folder, text="Open", command=self.open_export_folder).pack(side="left")
        self.export_folder = tk.StringVar()
        ttk.Label(folder, textvariable=self.export_folder).pack(side="left", padx=8)
        self.export_info = tk.StringVar(value="")
        info = ttk.Label(box, textvariable=self.export_info, foreground="gray", justify="left")
        info.grid(row=4, column=0, columnspan=3, sticky="we", padx=(24, 4), pady=(2, 6))
        # Wrap to the panel's width so long paths never push the panel wider than the window.
        box.bind("<Configure>", lambda e: info.configure(wraplength=max(e.width - 40, 200)))

    def _tree(
        self, parent: tk.Widget, columns: tuple, headings: tuple, height: int = 10,
        widths: tuple | None = None,
    ) -> ttk.Treeview:
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True, padx=4, pady=4)
        tree = ttk.Treeview(frame, columns=columns, show="headings", height=height)
        for i, (column, heading) in enumerate(zip(columns, headings)):
            tree.heading(column, text=heading)
            tree.column(column, width=self.px(widths[i] if widths else 120), stretch=True)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        return tree

    # --------------------------------------------------------------- threading

    def run_task(self, label: str, work: Callable[[], Any], done: Callable[[Any], None]) -> None:
        """Run `work` on a worker thread, then `done(result)` on the Tk thread."""
        self._busy += 1
        self.status.set(f"{label}…")

        def worker() -> None:
            try:
                result = work()
                self._results.put(lambda: done(result))
            except Exception as exc:  # noqa: BLE001 - every failure must reach the user, not a dead thread
                log.exception("%s failed", label)
                self._results.put(lambda exc=exc: self._fail(label, exc))
            finally:
                self._results.put(self._task_finished)

        threading.Thread(target=worker, daemon=True).start()

    def _task_finished(self) -> None:
        self._busy -= 1

    def _fail(self, label: str, exc: Exception) -> None:
        self.status.set(f"{label} failed: {exc}")
        self.alert(f"{label} failed:\n\n{exc}", error=True)

    def alert(self, text: str, error: bool = False) -> None:
        show = messagebox.showerror if error else messagebox.showinfo
        show("MSFS Controller Mapper", text, parent=self.root)

    def _poll(self) -> None:
        try:
            while True:
                try:
                    callback = self._results.get_nowait()
                except queue.Empty:
                    break
                try:
                    callback()
                except Exception:  # noqa: BLE001 - one bad result must not stop the poll loop
                    log.exception("updating the window failed")
        finally:
            self.root.after(100, self._poll)

    def wait_idle(self, timeout: float = 10.0) -> None:
        """Pump events until background tasks are finished (used by tests and scripts)."""
        import time

        deadline = time.monotonic() + timeout
        while (self._busy or not self._results.empty()) and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.01)
        self.root.update()

    def mapper(self) -> Mapper:
        claude = None
        if self.use_ai.get():
            try:
                claude = self.claude_factory()
            except anthropic.AnthropicError as exc:
                log.warning("Claude unavailable, continuing without AI: %s", exc)
        return Mapper(self.store, claude)

    # ----------------------------------------------------------------- devices

    def refresh_devices(self) -> None:
        def work() -> tuple[list[DetectedDevice], str]:
            try:
                return self.detect(), ""
            except ImportError:
                return [], "USB scan needs pygame: pip install msfs-mapper[sim]"

        def done(result: tuple[list[DetectedDevice], str]) -> None:
            self.detected, problem = result
            self.setup = self.mapper().setup(self.detected)
            self.show_devices()
            self.status.set(problem or f"{len(self.detected)} USB controller(s) found")

        self.run_task("Scanning USB controllers", work, done)

    def show_devices(self) -> None:
        self.devices.delete(*self.devices.get_children())
        # Our own devices get their setup index as row id, so a double-click can edit their position.
        for i, d in enumerate(self.setup.devices):
            if d.detected.index == KEYBOARD_INDEX:
                self.devices.insert("", "end", iid=str(i), values=(
                    d.detected.name, "Keyboard keys", KEY_PRESETS[self.store.load_keyboard().keys][0],
                    "Radio knob (nothing better found)" if d.automatic else "Rotary knob", d.position,
                    f"{len(d.controls)} controls"))
                continue
            if is_board(d):
                knobs = sum(c.kind == "encoder" for c in d.controls)
                pushes = sum(map(is_knob_push, d.controls))  # part of their knob, not buttons
                buttons = len(d.controls) - knobs - pushes
                summary = f"{knobs} free knobs" + (f" ({pushes} with push)" if pushes else "")
                self.devices.insert("", "end", iid=str(i), values=(
                    d.detected.name, "MobiFlight", d.detected.guid.split("/ ")[-1], "Tested panel", d.position,
                    summary + (f", {buttons} buttons" if buttons else "")))
                continue
            catalog = f"{d.definition.manufacturer} {d.definition.name}".strip() if d.definition else "unknown"
            verified = sum(c.verified for c in d.controls)
            self.devices.insert("", "end", iid=str(i), values=(
                d.detected.name, "USB", d.detected.usb_id or "?", catalog, d.position,
                f"{verified}/{len(d.controls)} verified"))
        imported = self.store.load_mobiflight()
        modules: dict[str, list] = {}
        for b in imported.bindings if imported else []:
            if "JS-" not in b.serial:  # MobiFlight joystick inputs are USB devices already listed
                modules.setdefault(b.module, []).append(b)
        for module, inputs in modules.items():
            handled = sum(1 for b in inputs if b.function)
            serial = inputs[0].serial.split("/", 1)[-1].strip()
            self.devices.insert("", "end", values=(
                module, "MobiFlight", serial, "MobiFlight panel", "-",
                f"{len(inputs)} inputs, {handled} recognised"))

    def edit_position(self) -> None:
        selection = self.devices.selection()
        if not selection or not selection[0].isdigit():
            return  # MobiFlight panels have no position
        index = int(selection[0])
        device = self.setup.devices[index]

        dialog = tk.Toplevel(self.root)
        dialog.title("Device position")
        dialog.transient(self.root)
        ttk.Label(dialog, text=f"{device.detected.name}\nWhere is it, seen from the pilot seat?").pack(
            padx=12, pady=8, anchor="w")
        choice = tk.StringVar(value=device.position)
        ttk.Combobox(dialog, textvariable=choice, values=POSITIONS, state="readonly", width=20).pack(padx=12)

        def save() -> None:
            self.set_position(index, choice.get())
            dialog.destroy()

        ttk.Button(dialog, text="Save", command=save).pack(pady=8)

    def set_position(self, index: int, position: str) -> None:
        device = self.setup.devices[index]
        device.position = position
        positions = self.store.load_positions()
        positions[device.key] = position
        self.store.save_positions(positions)
        self.show_devices()
        # Only the AI mapping reads positions, and a saved mapping is reused as-is until rebuilt.
        self.status.set(f"{device.detected.name}: {position}. Press Rebuild to re-map with AI.")

    def ask_photo(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root, title="Photo of your controller setup",
            filetypes=[("Images", "*.jpg *.jpeg *.png *.webp"), ("All files", "*.*")])
        if path:
            self.scan_photo(Path(path))

    def take_photo(self) -> CameraWindow:
        """Photograph the setup with a camera on this PC, then scan it like a loaded photo."""
        from msfs_mapper.gui_camera import CameraWindow

        return CameraWindow(self, self.root, "Take a photo of your controller setup", "setup",
                            self.scan_photo, open_camera=self.open_camera)

    def scan_photo(self, photo: Path) -> None:
        mapper = self.mapper()

        def done(result: tuple[ControllerSetup, list[str]]) -> None:
            self.setup, messages = result
            self.show_devices()
            self.status.set("Setup photo analysed")
            if messages:
                self.alert("\n".join(messages))

        self.run_task("Analysing setup photo", lambda: mapper.scan_photo(photo, self.detected), done)

    # ----------------------------------------------------------------- API key

    def open_api_key_dialog(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("Claude API key")
        dialog.transient(self.root)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)

        if self.store.load_api_key():
            current = "A key is saved in this app."
        elif os.environ.get("ANTHROPIC_API_KEY"):
            current = "Using ANTHROPIC_API_KEY from the environment."
        else:
            current = "No key saved here; `ant auth login` is used if you have run it."
        key = tk.StringVar()
        ttk.Label(frame, text=current).grid(row=0, column=0, columnspan=3, sticky="w")
        entry = ttk.Entry(frame, textvariable=key, show="•", width=52)
        entry.grid(row=1, column=0, columnspan=3, sticky="we", pady=8)
        entry.focus_set()
        ttk.Label(frame, foreground="gray", wraplength=420, text=(
            "Create a key at console.anthropic.com. It is stored in plain text under "
            f"{self.store.home} and takes priority over ANTHROPIC_API_KEY.")).grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(0, 8))

        def save() -> None:
            if not key.get().strip():
                self.alert("Paste a key first, or use Remove to forget the saved one.")
                return
            self.save_api_key(key.get())
            dialog.destroy()

        def remove() -> None:
            self.save_api_key(None)
            dialog.destroy()

        ttk.Button(frame, text="Remove saved key", command=remove).grid(row=3, column=0, sticky="w")
        ttk.Button(frame, text="Save", command=save).grid(row=3, column=2, sticky="e")
        entry.bind("<Return>", lambda _event: save())

    def save_api_key(self, key: str | None) -> None:
        self.store.save_api_key(key)
        self.status.set("API key saved" if key else "Saved API key removed")

    # ----------------------------------------------------------- keyboard knob

    def open_knob_dialog(self) -> None:
        knob = self.store.load_keyboard()
        dialog = tk.Toplevel(self.root)
        dialog.title("Keyboard knob")
        dialog.transient(self.root)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)

        enabled = tk.BooleanVar(value=knob.enabled)
        keys = tk.StringVar(value=KEY_PRESETS[knob.keys][0])
        drives = tk.StringVar(value=KNOB_ROLES[choice_for(KNOB_ROLES, knob.knob_role)][0])
        press = tk.StringVar(value=PRESS_ROLES[choice_for(PRESS_ROLES, knob.press_role)][0])
        suppress = tk.BooleanVar(value=knob.suppress)
        fallback = tk.BooleanVar(value=knob.radio_fallback)

        ttk.Checkbutton(frame, text="Use the rotary knob on my keyboard", variable=enabled).grid(
            row=0, column=0, columnspan=2, sticky="w")
        for row, (label, var, values) in enumerate([
            ("Knob sends", keys, [label for label, _ in KEY_PRESETS.values()]),
            ("Turning drives", drives, [label for label, _ in KNOB_ROLES.values()]),
            ("Pressing does", press, [label for label, _ in PRESS_ROLES.values()]),
        ], start=1):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=4)
            ttk.Combobox(frame, textvariable=var, values=values, state="readonly", width=38).grid(
                row=row, column=1, sticky="we", padx=(8, 0))
        ttk.Checkbutton(frame, text="Stop Windows changing the volume while the knob flies the plane",
                        variable=suppress).grid(row=4, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Checkbutton(frame, text="Tune the radio with these keys when no MobiFlight or Bravo knob can",
                        variable=fallback).grid(row=5, column=0, columnspan=2, sticky="w")
        ttk.Label(frame, foreground="gray", wraplength=420, text=(
            "Most volume knobs send Volume Up / Down / Mute. If your keyboard software lets you "
            "reprogram the knob, F13 / F14 / F15 keeps it separate from your media keys. "
            "As the radio knob, a press steps through MHz, kHz and heading, and holding it swaps the "
            "frequencies. The knob is read while `msfs-mapper run` is running (Windows only).")).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(4, 8))

        def by_label(choices: dict, label: str) -> str:
            return next(cid for cid, (text, *_) in choices.items() if text == label)

        def save() -> None:
            self.save_knob(KeyboardKnob(
                enabled=enabled.get(),
                keys=by_label(KEY_PRESETS, keys.get()),
                knob_role=KNOB_ROLES[by_label(KNOB_ROLES, drives.get())][1],
                press_role=PRESS_ROLES[by_label(PRESS_ROLES, press.get())][1],
                suppress=suppress.get(),
                radio_fallback=fallback.get(),
            ))
            dialog.destroy()

        ttk.Button(frame, text="Save", command=save).grid(row=7, column=1, sticky="e")

    def save_knob(self, knob: KeyboardKnob) -> None:
        self.store.save_keyboard(knob)
        self.setup = self.mapper().setup(self.detected)
        self.show_devices()
        self.status.set(f"Keyboard knob {'enabled' if knob.enabled else 'disabled'}")
        if self.profile:
            self.build_mapping(False)

    # ------------------------------------------------------- MobiFlight knob test

    def open_panel_window(self) -> PanelWindow:
        from msfs_mapper.gui_panel import PanelWindow

        if self.panel_window is None or self.panel_window.closed:
            self.panel_window = PanelWindow(self)
        self.panel_window.window.lift()
        return self.panel_window

    def panels_changed(self) -> None:
        """Knobs were tested, renamed or marked not operable: map with what works now."""
        self.reload_setup()
        self.status.set("MobiFlight panel saved")
        if self.profile:
            self.build_mapping(False)

    def reload_setup(self) -> None:
        self.setup = self.mapper().setup(self.detected)
        self.show_devices()

    # ------------------------------------------------- custom-firmware Mega pins

    def configure_mega(self) -> None:
        """Edit the wiring of the companion Mega sketch (see upload_mobiflight.bat)."""
        config_path = self.store.home / "mobiflight_mega.json"
        try:
            config = load_mobiflight_config(config_path)
        except ValueError as exc:
            self.alert(f"Invalid Mega pin configuration:\n\n{exc}", error=True)
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("MobiFlight Mega pin configuration")
        dialog.transient(self.root)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Separate button pins (comma-separated, may be empty)").grid(row=0, column=0, sticky="w", pady=(0, 4))
        button_pins = tk.StringVar(value=", ".join(str(pin) for pin in config["button_pins"]))
        ttk.Entry(frame, textvariable=button_pins, width=52).grid(row=1, column=0, sticky="ew", pady=(0, 10))
        ttk.Label(
            frame, text="Encoders: A, B and, if you can press the knob, its push pin (separate encoders with ;)",
        ).grid(row=2, column=0, sticky="w", pady=(0, 4))
        encoder_pins = tk.StringVar(value="; ".join(", ".join(map(str, pins)) for pins in config["encoder_pins"]))
        ttk.Entry(frame, textvariable=encoder_pins, width=52).grid(row=3, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(
            frame, wraplength=440,
            text="Example: buttons 24, 25, 26; encoders 2, 3, 22; 18, 19, 23. A and B must support interrupts "
                 "(2, 3, 18, 19, 20, 21). A knob's push is part of the knob: don't list it with the buttons. "
                 "Upload the firmware again after a change.",
        ).grid(row=4, column=0, sticky="w", pady=(0, 10))

        def save() -> None:
            try:
                saved = self.save_mega_pins(button_pins.get(), encoder_pins.get())
            except ValueError as exc:
                messagebox.showerror("Invalid pin configuration", str(exc), parent=dialog)
                return
            self.status.set(f"Mega pin configuration saved to {saved}")
            dialog.destroy()

        buttons = ttk.Frame(frame)
        buttons.grid(row=5, column=0, sticky="e")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")
        ttk.Button(buttons, text="Save configuration", command=save).pack(side="right", padx=(0, 8))

    def save_mega_pins(self, button_text: str, encoder_text: str) -> Path:
        """Parse '24, 25' and '2, 3, 22; 18, 19' and save them; raises ValueError when invalid."""
        buttons = [int(pin) for pin in button_text.split(",") if pin.strip()]
        encoders = [
            [int(pin) for pin in pair.split(",")]
            for pair in encoder_text.split(";") if pair.strip()
        ]
        return save_mobiflight_config(
            self.store.home / "mobiflight_mega.json", {"button_pins": buttons, "encoder_pins": encoders})

    # -------------------------------------------------------------- MobiFlight

    def ask_mobiflight(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root, title="MobiFlight Connector project",
            filetypes=[("MobiFlight project", "*.mfproj *.mcc"), ("All files", "*.*")])
        if path:
            self.import_mobiflight(Path(path))

    def import_mobiflight(self, path: Path) -> None:
        mapper = self.mapper()

        def work() -> MobiFlightImport:
            try:
                return mapper.import_mobiflight(path, self.setup, self.profile)
            except (MobiFlightError, OSError) as exc:
                raise MobiFlightError(f"{path.name}: {exc}") from exc

        def done(imported: MobiFlightImport) -> None:
            self.show_mobiflight()
            self.reload_setup()  # the project may use knobs that were free until now
            self.tabs.select(1)
            handled = imported.handled_functions()
            self.status.set(
                f"Imported {len(imported.bindings)} MobiFlight inputs; "
                f"{len(handled)} functions left to MobiFlight")
            if self.profile:
                self.build_mapping(False)

        self.run_task(f"Importing {path.name}", work, done)

    def clear_mobiflight(self) -> None:
        self.store.clear_mobiflight()
        self.show_mobiflight()
        self.reload_setup()
        self.status.set("MobiFlight import cleared")
        if self.profile:
            self.build_mapping(False)

    def show_mobiflight(self) -> None:
        self.mf_tree.delete(*self.mf_tree.get_children())
        imported = self.store.load_mobiflight()
        self.share_mf.set(bool(imported and imported.allow_shared))
        self.project_info.set(f"Project: {imported.project}" if imported else "No project imported")
        names = {fid: f.name for fid, f in self._functions().items()}
        for i, b in enumerate(imported.bindings if imported else []):
            function = names.get(b.function, b.function) if b.function else NOT_RECOGNISED
            kind = f"{'switch / lever' if b.maintained else 'button / knob'} ({b.input_type})"
            self.mf_tree.insert("", "end", iid=str(i), values=(
                b.module, b.input, kind, b.description, function, "; ".join(b.commands)))

    def set_mobiflight_sharing(self, allow: bool) -> None:
        if self.mapper().set_mobiflight_sharing(allow) is None:
            self.share_mf.set(False)
            self.status.set("Import a MobiFlight project first")
            return
        self.status.set("MobiFlight buttons and knobs " + ("may also be mapped" if allow else "stay MobiFlight-only"))
        if self.profile:
            self.build_mapping(False)

    def edit_mobiflight_function(self) -> None:
        imported = self.store.load_mobiflight()
        selection = self.mf_tree.selection()
        if not imported or not selection:
            return
        index = int(selection[0])
        binding = imported.bindings[index]
        functions = self._functions()
        choices = [NOT_RECOGNISED] + sorted(f.name for f in functions.values())
        by_name = {f.name: fid for fid, f in functions.items()}

        dialog = tk.Toplevel(self.root)
        dialog.title("MobiFlight input")
        dialog.transient(self.root)
        ttk.Label(dialog, text=f"{binding.module} / {binding.input}\nWhich function does it operate?").pack(
            padx=12, pady=8, anchor="w")
        current = functions[binding.function].name if binding.function in functions else NOT_RECOGNISED
        choice = tk.StringVar(value=current)
        ttk.Combobox(dialog, textvariable=choice, values=choices, state="readonly", width=40).pack(padx=12)

        def save() -> None:
            self.set_mobiflight_function(index, by_name.get(choice.get()))
            dialog.destroy()

        ttk.Button(dialog, text="Save", command=save).pack(pady=8)

    def set_mobiflight_function(self, index: int, function: str | None) -> None:
        imported = self.store.load_mobiflight()
        if imported is None:
            return
        bindings = list(imported.bindings)
        bindings[index] = bindings[index].model_copy(update={"function": function})
        self.store.save_mobiflight(imported.model_copy(update={"bindings": bindings}))
        self.show_mobiflight()
        self.show_devices()
        if self.profile:
            self.build_mapping(False)

    # ---------------------------------------------------------------- aircraft

    def read_from_sim(self) -> None:
        def work() -> AircraftInfo | None:
            from msfs_mapper.aircraft.detect import SimConnectAircraftSource

            return SimConnectAircraftSource().read()

        def done(info: AircraftInfo | None) -> None:
            if info is None:
                self.status.set("No aircraft loaded in the sim")
                return
            self.use_sim_aircraft(info)

        self.run_task("Reading aircraft from the sim", work, done)

    def use_sim_aircraft(self, info: AircraftInfo) -> None:
        self.title.set(info.title)
        engine = next((n for n, v in ENGINE_TYPES.items() if v == info.engine_type), "Piston")
        self.engine.set(engine)
        self.engines.set(info.engine_count)
        self.retractable.set(info.retractable_gear)
        self.helicopter.set(info.category.strip().casefold() == "helicopter")
        self._sim_aircraft = info
        self.build_mapping(False)

    def aircraft_info(self) -> AircraftInfo:
        sim = self._sim_aircraft
        if sim is not None and sim.title == self.title.get().strip():
            return sim
        return AircraftInfo(
            title=self.title.get().strip(),
            engine_type=ENGINE_TYPES[self.engine.get()],
            engine_count=int(self.engines.get()),
            retractable_gear=self.retractable.get(),
            category="Helicopter" if self.helicopter.get() else "Airplane",
        )

    def build_mapping(self, refresh: bool) -> None:
        if not self.title.get().strip():
            self.status.set("Enter an aircraft title or read it from the sim")
            return
        mapper, info, setup = self.mapper(), self.aircraft_info(), self.setup

        def work() -> tuple[AircraftProfile, MappingProfile, ExportResult | None]:
            profile = mapper.aircraft_profile(info, refresh=refresh)
            mapping = mapper.mapping(setup, profile, refresh=refresh)
            return profile, mapping, mapper.last_export

        def done(result: tuple[AircraftProfile, MappingProfile, ExportResult | None]) -> None:
            self.profile, self.mapping, self.last_export = result
            self.show_export()
            self.show_mapping()
            self.show_checklist(mapper)
            self.show_mobiflight()
            if self.tabs.select() != str(self.checklist_tab):  # stay there while flying
                self.tabs.select(0)
            self.status.set(
                f"{info.title}: {len(self.mapping.bindings)} controls mapped "
                f"({'with AI' if self.mapping.source == 'ai' else 'automatically'}), "
                f"{len(self.mapping.external)} left to MobiFlight, "
                f"{len(self.mapping.unassigned_functions)} without a control")

        self.run_task(f"Mapping {info.title}", work, done)

    def show_mapping(self) -> None:
        tree = self.mapping_tree
        tree.delete(*tree.get_children())
        if not (self.profile and self.mapping):
            return
        functions = self._functions()
        names = {d.key: d.detected.name for d in self.setup.devices}
        labels = {(d.key, c.id): c.label for d in self.setup.devices if is_board(d) for c in d.controls}

        def control(b: Binding) -> str:
            text = labels.get((b.device, b.control)) or b.control
            return f"{text} at {b.position}" if b.position else text

        def name(fid: str) -> str:
            return functions[fid].name if fid in functions else fid

        auto = {"ai": "AI", "heuristic": "auto"}.get(self.mapping.source, "user")
        exported = {(b.device, b.control) for b in self.last_export.exported} if self.last_export else set()

        def source(b: Binding) -> str:
            text = "locked" if b.locked else auto
            return f"{text}, run by MobiFlight" if (b.device, b.control) in exported else text

        rows = [
            (b.function, f"b{i}", (name(b.function), names.get(b.device, b.device), control(b), source(b)))
            for i, b in enumerate(self.mapping.bindings)
        ] + [
            (b.function, None, (name(b.function), b.module, b.input, "MobiFlight"))
            for b in self.mapping.external
        ]
        # Checklist priority order; a function shared with MobiFlight shows both controls together.
        order = {fid: i for i, fid in enumerate(self.profile.functions)}
        rows.sort(key=lambda row: order.get(row[0], len(order)))
        for _, iid, values in rows:
            tree.insert("", "end", iid=iid, values=values)
        for fid in self.mapping.unassigned_functions:
            tree.insert("", "end", values=(name(fid), "— no free control —", "", ""))

    def show_checklist(self, mapper: Mapper) -> None:
        """Each step with the control that does it. Ticks survive a rebuild of the same checklist."""
        tree = self.checklist_tree
        tree.delete(*tree.get_children())
        if not (self.profile and self.mapping):
            return
        if self.profile.checklists != self.progress.checklists:
            self.progress = ChecklistProgress(self.profile.checklists)
        self._library = mapper.library
        model = self._library.find(self.profile.aircraft)
        stored = [c.phase for c in model.checklists] if model else []
        if not model:
            info = "No plane file for this aircraft: this checklist is generic or AI-written."
        elif all(c.phase in stored for c in self.progress.checklists):
            info = f"{model.name}: the whole checklist comes from its plane file."
        else:
            info = (f"{model.name}: {', '.join(stored).replace('_', ' ')} from its plane file; "
                    "other phases are generic or AI-written.")
        self.checklist_info.set(info)
        controls = control_names(self.setup, self.mapping)
        for p, checklist in enumerate(self.progress.checklists):
            tree.insert("", "end", iid=f"p{p}", tags="phase", values=(
                "", checklist.phase.replace("_", " ").upper(), "", "", ""))
            for i, item in enumerate(checklist.items):
                missing = item.function in self.mapping.unassigned_functions
                control = "— no free control —" if missing else controls.get(item.function, "")
                tree.insert("", "end", iid=f"p{p}s{i}", tags="missing" if missing else "", values=(
                    UNTICKED, item.challenge, item.response, "simulator" if item.when else "you", control))
        self._shown_phase = -1
        self.draw_progress()

    def draw_progress(self) -> None:
        """Ticks and the ▶ on the current phase; scrolls when the phase changes."""
        tree, progress = self.checklist_tree, self.progress
        for p, checklist in enumerate(progress.checklists):
            tree.set(f"p{p}", "done", "▶" if p == progress.phase else "")
            for i in range(len(checklist.items)):
                iid, ticked = f"p{p}s{i}", (p, i) in progress.ticked
                tree.set(iid, "done", TICKED if ticked else UNTICKED)
                tags = [t for t in tree.item(iid, "tags") if t != "done"]
                tree.item(iid, tags=[*tags, "done"] if ticked else tags)
        if progress.checklists and progress.phase != self._shown_phase:
            self._shown_phase = progress.phase
            tree.see(tree.get_children()[-1])  # from below, so the heading ends up on top
            tree.see(f"p{progress.phase}")

    def toggle_step(self, iid: str) -> None:
        phase, _, step = iid.removeprefix("p").partition("s")
        if not phase:
            return  # a click below the last row
        if step:
            self.progress.toggle((int(phase), int(step)))
        else:
            self.progress.select_phase(int(phase))
        if self.progress.phase == int(phase):
            self._shown_phase = int(phase)  # just clicked, so it is in view: don't scroll
        self.draw_progress()

    def reset_checklist(self) -> None:
        self.progress.reset()
        self.draw_progress()

    # ------------------------------------------------------- ticking from the sim

    def watch_sim(self) -> None:
        """Look at the sim on a worker thread: map a newly loaded aircraft, tick checklist steps.

        Not `run_task`: this runs all the time, so it must not touch the status bar or pop up errors.
        """
        progress, profile, library = self.progress, self.profile, self._library
        ticking = self.auto_tick.get() and profile is not None
        names = progress.wanted() if ticking and progress.automatic else []

        def work() -> None:
            loaded, values, info, delay = self._read_sim(names, profile, library)
            self._results.put(lambda: done(loaded, values, info, delay))

        def done(
            loaded: AircraftInfo | None, values: dict[str, float | None], info: str, delay: int
        ) -> None:
            if loaded and self._sim_loaded(loaded):
                info = f"Mapping {loaded.title}, just loaded in the simulator."
            if self.auto_tick.get():
                if profile and not progress.automatic and loaded:
                    info = "This checklist has no steps the simulator can tick."
                self.sim_info.set(info)
                if self.progress is progress and progress.update(values):  # not another aircraft by now
                    self.draw_progress()
            self.root.after(delay, self.watch_sim)

        threading.Thread(target=work, daemon=True).start()

    def _sim_loaded(self, loaded: AircraftInfo) -> bool:
        """Map an aircraft the moment it is loaded. One the user typed in stays until the sim's changes."""
        if loaded.title == self._sim_title or self._busy:
            return False
        first, self._sim_title = self._sim_title is None, loaded.title
        if self.profile and (first or self._same_plane(loaded, self.profile.aircraft, self._library)):
            return False
        self.use_sim_aircraft(loaded)
        return True

    @staticmethod
    def _same_plane(a: AircraftInfo, b: AircraftInfo, library: AircraftLibrary) -> bool:
        model = library.find(a)
        return a.title == b.title or (model is not None and model == library.find(b))

    def _read_sim(
        self, names: list[str], profile: AircraftProfile | None, library: AircraftLibrary
    ) -> tuple[AircraftInfo | None, dict[str, float | None], str, int]:
        """The loaded aircraft, values, a message for the user, and the wait until the next look.
        Runs on the worker thread."""
        try:
            if self._sim is None:
                self._sim = self.sim_factory()
            loaded = self._sim.aircraft()
            if loaded is None:
                raise ConnectionError("no aircraft loaded")
            if profile and not self._same_plane(loaded, profile.aircraft, library):
                return loaded, {}, (f"Not ticking: the simulator has {loaded.title} loaded. "
                                    "Press Read from sim."), SIM_POLL_MS
            return loaded, self._sim.values(names) if names else {}, "Connected to the simulator.", SIM_POLL_MS
        except ImportError:
            return None, {}, "Ticking from the simulator needs: pip install msfs-mapper[sim]", SIM_RETRY_MS
        except Exception as exc:  # noqa: BLE001 - whatever broke, the pilot can still tick by hand
            log.debug("reading the sim failed: %s", exc)
            if self._sim is not None:
                with contextlib.suppress(Exception):
                    self._sim.close()
                self._sim = None
            return None, {}, "Simulator not connected: tick the steps yourself.", SIM_RETRY_MS

    def toggle_lock(self) -> None:
        if not self.mapping:
            return
        for iid in self.mapping_tree.selection():
            if iid.startswith("b"):
                binding = self.mapping.bindings[int(iid[1:])]
                binding.locked = not binding.locked
        self.store.save_mapping(self.mapping)
        if self.profile:
            mapper = self.mapper()
            mapper.export_mobiflight(self.setup, self.profile, self.mapping)
            self.last_export = mapper.last_export
            self.show_export()
        self.show_mapping()
        self.status.set("Locked bindings are kept when the mapping is rebuilt")

    def set_export(self, enabled: bool) -> None:
        settings = self.store.load_settings().model_copy(update={"export_mobiflight": enabled})
        self.store.save_settings(settings)
        self.reload_setup()  # without the export, MobiFlight's own knobs can't be used
        if self.profile:
            self.build_mapping(False)
        else:
            self.show_export()

    def export_dir(self) -> Path:
        folder = self.store.load_settings().export_folder
        return Path(folder) if folder else self.store.home / "mobiflight"

    def ask_export_folder(self) -> None:
        folder = filedialog.askdirectory(
            parent=self.root, title="Folder for exported MobiFlight projects",
            initialdir=str(self.export_dir()), mustexist=False)
        if folder:
            self.set_export_folder(Path(folder))

    def set_export_folder(self, folder: Path | None) -> None:
        """None goes back to the default folder. Re-exports so the project lands there."""
        settings = self.store.load_settings().model_copy(
            update={"export_folder": str(folder) if folder else None})
        self.store.save_settings(settings)
        self.status.set(f"MobiFlight projects will be written to {self.export_dir()}")
        if self.profile:
            self.build_mapping(False)
        else:
            self.show_export()

    def open_export_folder(self) -> None:
        folder = self.export_dir()
        folder.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform == "win32":
                os.startfile(folder)  # noqa: S606 - opens Explorer on a folder we own
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(folder)])
        except OSError as exc:
            self.alert(f"Could not open {folder}:\n\n{exc}", error=True)

    def show_export(self) -> None:
        self.export_folder.set(str(self.export_dir()))
        result = self.last_export
        if not self.export_mf.get():
            text = "Off: `msfs-mapper run` drives all your controls itself."
        elif result is None:
            text = "Build a mapping to write the MobiFlight project."
        else:
            lines = []
            if result.path:
                lines.append(f"{len(result.exported)} controls written to {result.path}. Load this "
                             "project in MobiFlight Connector; `msfs-mapper run` leaves them to MobiFlight.")
            else:
                lines.append("Nothing written yet: MobiFlight doesn't know any of your controllers.")
            for device in result.needs_device_id:
                lines.append(f"{device}: configure any one input of it in MobiFlight, save, and "
                             "re-import the project, so it can be exported too.")
            text = "\n".join(lines)
        self.export_info.set(text)

    def _functions(self) -> dict:
        return functions_for(self.profile) if self.profile else function_catalog()


def _enable_dpi_awareness() -> None:
    """Stop Windows from bitmap-stretching (blurring) the window when display scaling is above 100%.

    Must run before the first Tk window exists. System-aware rather than per-monitor, because Tk 8.6
    doesn't rescale itself on WM_DPICHANGED; Windows still stretches it on a monitor with other DPI.
    """
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # PROCESS_SYSTEM_DPI_AWARE
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # pre-Windows 8.1
        except (AttributeError, OSError):
            pass


def launch_gui(home: Path | None = None, no_ai: bool = False) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    _enable_dpi_awareness()
    root = tk.Tk()
    App(root, Store(home), use_ai=not no_ai)
    root.mainloop()


def main() -> None:
    launch_gui()


if __name__ == "__main__":
    main()
