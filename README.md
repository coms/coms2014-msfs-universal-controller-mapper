# MSFS Universal Controller Mapper

Stop re-binding your controllers every time you load a different aircraft.

`msfs-mapper` detects the controllers on your USB ports, works out where they sit from a photo of
your setup, reads which aircraft is loaded in Microsoft Flight Simulator, and maps your
axes, buttons, switches and knobs to the functions that aircraft's **takeoff and landing
checklists** need. Mappings are saved per aircraft + hardware combination, so the next time you
load that aircraft they come back instantly.

## How it works

```
USB HID devices ──► device catalog (VID:PID) ──┐
setup photo ──► Claude vision (positions,      ├─► ControllerSetup
                 unknown devices)              ┘
                                                        │
MSFS (SimConnect) ──► AircraftInfo ──► checklist        ▼
                       template + Claude ──► AircraftProfile ──► mapper ──► MappingProfile
                                                                (heuristic + Claude, validated)
                                                                        │
USB input ──► Router ──► SimConnect key events ◄────────────────────────┘
```

1. **Recognise the hardware.** Controllers are enumerated through SDL (pygame) and matched to a
   catalog of known devices by USB vendor/product id (Honeycomb Alpha & Bravo, Logitech/Saitek
   throttle quadrant and rudder pedals, VKB Gladiator, T.16000M so far). Each catalog entry describes every control: its kind (axis, button,
   two-position switch, rotary encoder, hat), label and *role* (`gear`, `lights.landing`,
   `autopilot.hdg`...).
2. **Read the photo.** `scan-setup photo.jpg` sends the picture to Claude, which identifies the
   devices, where they sit relative to the seat, and any labels you stuck on them. Devices that are
   not in the catalog get a drafted control layout that you confirm with `learn`.
3. **Know the aircraft.** When an aircraft loads, its title, category, engine type/count and gear type
   are read over SimConnect. A checklist template (helicopter, piston, turboprop, jet; up to four engines) gives the
   function list in priority order; Claude then tailors it to the specific aircraft and add-on
   (e.g. which functions a Fenix A320 drives differently).
4. **Map.** A deterministic scorer matches functions to controls by role, control kind and
   cockpit order (throttle → prop → mixture lands on levers 1 → 2 → 3). Claude refines that,
   and every binding it proposes is validated (control exists, kind compatible, no control used
   twice) before it is accepted. Bindings you `lock` are never changed.
5. **Fly.** `run` watches for aircraft changes, loads or builds the mapping, and forwards your
   input to the sim as SimConnect events.

## Quick start (Windows PC running MSFS 2020/2024)

```powershell
pip install -e ".[sim]"
setx ANTHROPIC_API_KEY "sk-ant-..."     # or `ant auth login`; use --no-ai to stay offline

msfs-mapper-gui                         # the window: everything below, point and click

msfs-mapper devices                     # what is plugged in, and what the catalog knows
msfs-mapper learn 1                     # once per device: confirm button/axis numbers
msfs-mapper scan-setup my-cockpit.jpg   # optional: positions + drafts for unknown devices
msfs-mapper import-mobiflight cockpit.mcc  # leave MobiFlight panels' functions to MobiFlight
msfs-mapper keyboard-knob --enable --drives hdg   # keyboard volume knob turns the heading bug
msfs-mapper map --title "Cessna 172" --engine-type 0     # preview a mapping offline
msfs-mapper map --title "Robinson R44" --category Helicopter
msfs-mapper planes                      # plane models with their own stored checklists
msfs-mapper map --title "Cessna 172" --checklist   # each checklist step with its control
msfs-mapper --no-ai gui                # open the desktop mapping interface
msfs-mapper run --dry-run               # watch the sim, print what would be sent
msfs-mapper run                         # the real thing
msfs-mapper run --mobiflight-port COM5  # optional custom-firmware Mega input
```

On Windows, `install.bat` installs the simulator dependencies, `start_gui.bat` opens the offline
GUI, and `run_msfs.bat` starts the simulator runtime in dry-run mode. Pass `--live` as the first
argument to `run_msfs.bat` to send events to the simulator; other arguments are forwarded, e.g.
`run_msfs.bat --live --mobiflight-port COM5`.

### The window

`msfs-mapper-gui` (or `msfs-mapper gui`) opens one window with:

- **Hardware**: USB controllers with their catalog match, position and how many controls are
  verified, plus every imported MobiFlight panel.
- **MobiFlight** tab: the *MobiFlight Connector* panel at the top holds all import and export
  settings: *Import project…* / *Clear*, sharing buttons and knobs, exporting the mapping, and the
  export folder (*Change…*, *Open*). Below it, every imported input with what it does and which
  function it was recognised as; double-click an input to set or correct its function by hand.
- **Aircraft**: type a title or *Read from sim*, then *Build mapping* (*Rebuild* ignores the saved
  mapping but keeps locked bindings).
  While the window is open, an aircraft you load in the simulator is mapped by itself. One you typed in
  stays until the simulator changes to another.
- **Mapping** tab: each function with the control assigned to it, functions MobiFlight handles,
  and functions with no free control. Select rows and *Lock / unlock* to pin them.
- **Checklist** tab: every step with what to do and which of your controls does it. Steps in
  red have no free control. ▶ marks the current phase. While the simulator runs with the same
  aircraft, steps marked *simulator* tick themselves, in the current phase only; click the others
  to tick them. The next phase starts when every step is ticked, or when you click its heading.
- **Scan setup photo…** / **Take setup photo…**: read where your controllers sit from a photo file,
  or from a picture taken there and then with a webcam or other camera on the PC (see below).
- **Test MobiFlight knobs…**: try every knob on a picture of your panel (see below).
- **Keyboard knob…**: use the rotary/volume knob on your keyboard (see below).
- **Configure Mega pins…**: wiring for the custom-firmware Mega (see below).
- **Use Claude AI** switch: off = templates and heuristics only.

### Plane library

Each plane model has one file holding its own checklists. Built-in files are in
`src/msfs_mapper/data/aircraft/`; yours go in `~/.msfs-mapper/planes/` and win over built-in ones.

- `msfs-mapper planes` lists them, `msfs-mapper planes cessna_172s` prints one.
- `msfs-mapper planes --add my_plane.yaml` checks a file and adds it to your library. Start from a
  copy of [`cessna_172s.yaml`](src/msfs_mapper/data/aircraft/cessna_172s.yaml): `match` says which
  aircraft titles it is for, and `function` on a step is an id from `data/functions.yaml` (leave it
  out for steps you do by hand or with the mouse).
- `state` on a step lets the window tick it from the simulator, e.g. `function: beacon, state: on`.
  `data/functions.yaml` lists each function's states (on, off, up, down, full, idle, lean, ...).
- `when` does the same for anything `state` can't say: SimConnect variables with the value,
  or `[lowest, highest]`, that means done, e.g. `when: {LIGHT_BEACON: 1}`. Add `after_previous: true`
  if it must wait for the step before it on the same control (pump ON, then pump OFF).
- Stored phases replace the generic or AI-written ones, also with AI on. Phases the file doesn't
  have still come from the template or AI, and so does everything for planes without a file.
- After adding a plane you already have a mapping for, use *Rebuild* or `map --refresh` so newly
  needed functions get a control.

Included so far: **Cessna 172S** (every phase, before start through shutdown), condensed from published
checklists listed in the file. For flight simulation only.

### Taking pictures with the PC's camera

*Take setup photo…* and *Take picture…* open a live preview from a webcam, USB camera or phone used
as a webcam. Pick the camera if you have more than one, *Rotate* if it is mounted sideways, then
*Take picture* (Space), *Retake* if needed, and *Use picture* (Enter). The picture is saved in
`~/.msfs-mapper/captures/` and then used exactly like a loaded file. It needs OpenCV, which
`pip install -e ".[sim]"` installs (or `pip install opencv-python` on its own).

### Testing MobiFlight knobs on a picture

*Test MobiFlight knobs…* opens a window that finds out what every knob on your panel is:

1. Close MobiFlight Connector (only one program can use a board at a time), pick the board, *Connect*.
2. *Load picture…* of the panel, or *Take picture…* with a camera on the PC. Claude marks the knobs on it, or you click each one yourself. Without
   a picture the board's inputs are shown as a plain grid.
3. The app highlights one knob at a time and asks you to turn it right, turn it left and push it. What
   the board reports shows which input it is, whether it is wired backwards, and which button its push is.
4. *No push* and *Skip* move on. **Not operable** marks a dead knob: it is crossed out on the picture
   and never mapped. Press it again once the knob is repaired.

*Rename…* tells the mapper what a knob is for: words such as `COM MHz`, `COM kHz`, `outer`, `inner`,
`HDG`, `ALT`, `VS` or `TRIM` decide its job. The picture and the configuration are saved after every
step in `~/.msfs-mapper/panels/<board serial>/` (`photo.jpg`, `panel.json`). Nothing is sent to the
simulator or changed on the board.

This works with boards running MobiFlight's own firmware and with our Mega sketch. Buttons behind a
shift register or multiplexer can be tested but are not mapped.

### Radios and shared knobs

COM 1 gets the first of these that you have:

| Hardware | Tuning | Swap |
|---|---|---|
| Two tested, free MobiFlight knobs | one for MHz, a different one for kHz | the kHz knob's push, else the MHz knob's |
| Honeycomb Bravo | the autopilot knob with its selector at **IAS** (MHz) or **CRS** (kHz) | REV button |
| Keyboard volume keys or knob | press Mute to step through MHz, kHz and heading | hold Mute for half a second |

On the Bravo the other selector positions work the knob for heading (HDG), vertical speed (VS) and
altitude (ALT). Other free MobiFlight knobs go to what the aircraft's checklist uses first (trim, for
example), then to the autopilot selectors. NAV 1 and COM 2 are tuned with knobs that are left over.

- MobiFlight's own boards are run by MobiFlight: load the exported project there. In MobiFlight you
  can link that project to the aircraft so it opens by itself.
- The Bravo knob and the keyboard are run by `msfs-mapper run`, because MobiFlight can't follow the
  Bravo's selector from our export.
- The keyboard is only used when nothing else can tune the radio, and while it is, the volume keys no
  longer change the volume. Turn that off under *Keyboard knob…* or with
  `msfs-mapper keyboard-knob --no-radio-fallback`.
- Add-on aircraft with their own radio code may ignore the standard radio events.

### Keyboard volume knob

Keyboards with a volume roller or rotary knob (Corsair, Logitech, Keychron, macro pads...) can
drive the sim as one more encoder. The knob is not a game controller: it sends keys, usually
*Volume Up / Volume Down / Mute*. While `msfs-mapper run` is running, a Windows keyboard hook
catches those keys even though MSFS has focus, and turns them into knob steps.

- **Turning drives**: *Automatic* (any free encoder function), or pin it to heading bug,
  selected altitude, selected vertical speed, elevator trim or flaps.
- **Pressing does**: nothing by default, so Mute keeps working; or autopilot master, AP disconnect,
  heading mode, altitude hold, parking brake.
- **Stop Windows changing the volume** (default on): the keys are swallowed only while the
  current aircraft's mapping actually uses the knob; otherwise your volume works as normal.
- Keys: *Volume Up/Down/Mute*, *Next/Previous track/Play-Pause*, or *F13/F14/F15* if your keyboard
  software lets you reprogram the knob (keeps it separate from your real media keys).

Set it up in the window (*Keyboard knob…*) or with
`msfs-mapper keyboard-knob --enable --keys volume --drives hdg --press ap`.

### MobiFlight Connector projects

MobiFlight boards are Arduinos on a serial port, so they never show up as game controllers.
Importing your MobiFlight Connector project (`.mfproj`, or `.mcc` from older versions) tells the mapper what they already do:

- each input's commands (`(>K:GEAR_DOWN)`, event ids, presets) are matched to the function
  catalog; with AI on, Claude identifies the rest (add-on L:vars, H:events);
- functions a MobiFlight input already operates are **left to MobiFlight** by default: they are
  not mapped a second time onto your Bravo or Alpha. Two controls for one function can disagree
  (panel gear switch DOWN, Bravo gear lever UP), and skipping them frees controls for functions
  that would otherwise have none;
- optionally (*Also map MobiFlight buttons and knobs…* in the window, `--share-buttons` on the
  command line) functions of MobiFlight **buttons and knobs** may also go on one of your buttons
  or knobs, e.g. a heading knob on both the panel and the Bravo. Inputs that hold a position
  (toggle switches acting on press *and* release, analog levers) are never doubled, and a shared
  function never lands on a switch or lever of yours;
- joysticks that MobiFlight reads directly (serial `JS-…`, e.g. a Bravo button you configured in
  MobiFlight) have those buttons reserved, so the same button never fires two actions.

MobiFlight keeps running your boards; your own project file is never modified. A saved mapping is
rebuilt automatically when the import changes.

### Exporting the mapping to MobiFlight (on by default)

Each time a mapping is built, it is also written into a MobiFlight project:
`~/.msfs-mapper/mobiflight/<your project> - <aircraft>.mcc`. That file is a copy of your imported
project (boards, outputs, your inputs untouched) plus one input config per mapped control, tagged
`[msfs-mapper]` in the description. Load it in MobiFlight Connector and MobiFlight runs those
controls; `msfs-mapper run` then leaves them alone, so nothing is sent twice.

- Only controllers MobiFlight already knows are exported. MobiFlight identifies a joystick by an id
  that can't be read from USB, so it is learned from your project: configure any one input of a
  controller in MobiFlight once, save, re-import, and that controller is exported from then on.
- Not exported (kept by `msfs-mapper run`): the keyboard knob, the Bravo's selector knob and hats.
- Re-exporting replaces the previous `[msfs-mapper]` configs; importing the exported file ignores
  them, so the two never feed back into each other.
- Turn it off with the checkbox on the *MobiFlight* tab or `msfs-mapper mobiflight-export
  --off`; `--folder` changes where projects are written.

### Study-level add-ons (Fenix, PMDG, iniBuilds…)

Many add-on airliners ignore some standard SimConnect events and need their own L:vars or
H:events instead. With AI on, Claude adds those as calculator code for the loaded aircraft
(in axis code, `@` is the axis value from -16383 to 16383). `msfs-mapper run` sends calculator
code through the **MobiFlight WASM module**, which MobiFlight Connector installs into the MSFS
Community folder; install MobiFlight once even if you don't otherwise use it. Without the module
these controls do nothing, and standard controls keep working.

### MobiFlight Mega (custom firmware)

The optional direct Mega input is a separate path from stock MobiFlight Connector: it requires
the companion sketch at `src/msfs_mapper/data/firmware/mobiflight_mega/mobiflight_mega.ino`
(also included in the installed package). Configure button/encoder pins in the desktop GUI and
close MobiFlight Connector before opening the Mega's COM port. The sketch reports button
press/release and encoder turns over USB
serial at 115200 baud. An encoder you can press is one control: give it a third pin for its push
(`A, B, push`) and the push belongs to that knob, the way a radio knob's push swaps frequencies.
Don't wire it as one of the separate buttons. By default the sketch reads 2 encoders on pins 2/3
and 18/19 with their pushes on 22 and 23, and 8 separate buttons on pins 24-31. The Mega supports
up to 32 separate buttons and 3 encoders (the three interrupt-capable pin pairs are 2/3, 18/19,
and 20/21); a push can be any digital pin.

Use **Configure Mega pins** in the desktop GUI to edit and save the wiring to
`%USERPROFILE%\.msfs-mapper\mobiflight_mega.json`. Then run `upload_mobiflight.bat COM5` (or omit
the port to be prompted). The script uses Arduino CLI from PATH or the copy bundled with Arduino
IDE 2, generates a matching firmware header from the saved JSON, and uploads for an Arduino Mega
2560. This script does not install Arduino IDE or its AVR board core. Upload again after changing
the pins.

The mapper reads the same saved wiring when it starts:

```powershell
msfs-mapper run --mobiflight-port COM5 --dry-run
```

`--mobiflight-buttons` and `--mobiflight-encoders` still override the counts. If they don't match
the uploaded sketch, the mapper says so and stops.

The first version handles buttons and rotary encoders as mapper inputs; it does not support Mega
analog inputs or drive displays/LEDs. Profiles for a Mega with different input counts are stored
separately.

Because `msfs-mapper` drives the sim itself, **clear the bindings for these devices in the MSFS
controls menu** (an empty profile per device) so the two don't fight.

Saved data lives in `~/.msfs-mapper` (override with `--home` or `MSFS_MAPPER_HOME`):
`mappings/` per aircraft and hardware set, `aircraft/` cached aircraft profiles, `planes/` your
plane files with checklists, `devices/` learned
or drafted device definitions, `positions.json` from the photo scan, `mobiflight.json` the imported
MobiFlight inputs, `keyboard.json` the keyboard knob settings. Mappings are plain JSON —
set `"locked": true` on a binding to pin it.

## Status

This is an early scaffold. What works and what doesn't yet:

| Area | State |
| --- | --- |
| Mapping engine, AI refinement + validation, profile storage | Implemented, unit-tested |
| Desktop window (tkinter) | Implemented, tested under a virtual display |
| MobiFlight `.mcc` / `.mfproj` import | Tested with sample projects; all 97 projects shipped in MobiFlight Connector's repository can be read |
| MobiFlight knob test | Written from MobiFlight's firmware source and tested with a **simulated** board; not yet run with a real one |
| Radio tuning | Mapping tested; the radio events are **not yet run** in a simulator |
| MobiFlight joystick button numbering (`Button N` → SDL index N-1) | Fits MobiFlight's Bravo definition; unverified on hardware |
| MobiFlight export | Written and tested against the format as known; joystick input names (`Button N`, `Axis X`...) and the axis value range are **unverified** until opened in MobiFlight |
| Keyboard volume knob | Key decoding, mapping and window tested; the Windows keyboard hook itself is **not yet run on Windows** |
| Function catalog (≈40 functions, standard SimConnect key events) | Implemented |
| Checklist templates: helicopter, piston, turboprop, jet (split throttles for 2-4 engines) | Implemented; glider missing |
| Ticking checklist steps from the simulator | All planes: stored, generic and AI-written checklists. Tested with simulated flights, **not yet against a running sim**. Add-ons that keep their own switch states (Fenix, PMDG...) may not tick, or tick wrongly |
| Plane library with per-model checklists | Implemented; one plane (Cessna 172S). Title matching and the `MAGNETO1_START` starter button are **untested against a running sim** |
| Device catalog: Alpha, Bravo, Saitek pedals, T.16000M | Alpha and Bravo button numbers match MobiFlight Connector's own definitions; the others come from community references. **None verified on hardware** — run `learn` |
| Logitech/Saitek Pro Flight Throttle Quadrant | 3 axes + 6 buttons cataloged; indices unverified — run `learn` |
| VKB Gladiator NXT/EVO | Stick, twist, throttle, mini-stick, POV hat and buttons cataloged; indices unverified — run `learn` |
| MobiFlight Mega custom-firmware input | Buttons and encoders over USB serial; sketch and mapper path included |
| SDL input, SimConnect aircraft detection and event sending | Written, **not yet run against real hardware/sim** |
| Add-on aircraft L:vars / H:events (calculator code) | Implemented via the MobiFlight WASM module; untested against a running sim |
| Reading or writing MSFS's own input profiles | Not planned for now (we act as the bridge instead) |
| Switch state sync (toggle-only events can drift from the sim) | Not yet; prefer functions with explicit on/off events |

## Development

```bash
pip install -e ".[dev]"
pytest
```

The tests use a fake Claude client and scripted input events, so they run anywhere (no Windows,
sim, hardware, or API key needed). The GUI tests need Tk and a display; on a headless Linux box run
`xvfb-run -a pytest`, otherwise they are skipped. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the
module layout and how to add devices, functions and templates.
