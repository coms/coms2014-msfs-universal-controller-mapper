"""Command line entry point: `msfs-mapper --help`."""

from __future__ import annotations

import argparse
import logging
import queue
import sys
import threading
from pathlib import Path

from msfs_mapper.ai import AIError, Claude
from msfs_mapper.aircraft.library import AircraftLibrary
from msfs_mapper.mapping.engine import control_names, functions_for
from msfs_mapper.models import (
    AircraftInfo,
    AircraftProfile,
    Checklist,
    ControllerSetup,
    DetectedDevice,
    MappingProfile,
    SetupDevice,
)
from msfs_mapper.pipeline import Mapper
from msfs_mapper.profiles.store import Store


def _detect():
    from msfs_mapper.devices.discovery import PygameBackend

    return PygameBackend().list_devices()


def _mapper(args: argparse.Namespace) -> Mapper:
    store = Store(args.home)
    return Mapper(store, None if args.no_ai else Claude(api_key=store.load_api_key()))


def cmd_devices(args: argparse.Namespace) -> int:
    setup = _mapper(args).setup(_detect())
    if not setup.devices:
        print("No game controllers found.")
    for d in setup.devices:
        known = f"-> {d.definition.manufacturer} {d.definition.name}" if d.definition else "-> not in catalog"
        verified = sum(c.verified for c in d.controls)
        print(f"[{d.detected.index}] {d.detected.name} (USB {d.detected.usb_id or '?'}) {known}")
        print(f"     {d.detected.num_axes} axes, {d.detected.num_buttons} buttons, {d.detected.num_hats} hats;"
              f" position {d.position}; {verified}/{len(d.controls)} controls verified")
    return 0


def cmd_scan_setup(args: argparse.Namespace) -> int:
    store = Store(args.home)
    setup, messages = Mapper(store, Claude(api_key=store.load_api_key())).scan_photo(args.photo, _detect())
    for d in setup.devices:
        print(f"{d.detected.name}: {d.position}")
    for message in messages:
        print(message)
    return 0


def cmd_import_mobiflight(args: argparse.Namespace) -> int:
    from msfs_mapper.mobiflight import MobiFlightError

    mapper = _mapper(args)
    try:
        imported = mapper.import_mobiflight(args.project, mapper.setup(_detect()))
    except (MobiFlightError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.share is not None:
        imported = mapper.set_mobiflight_sharing(args.share)
    for b in imported.bindings:
        kind = "switch/lever" if b.maintained else "button/knob"
        print(f"{b.module} / {b.input:<24} ({kind:<12}) -> {b.function or 'not recognised'}")
    exclusive, shared = imported.exclusive_functions(), imported.shared_functions()
    print(f"{len(exclusive)} functions left to MobiFlight only", end="")
    print(f", {len(shared)} also mapped to your buttons and knobs" if shared else "")
    return 0


def cmd_keyboard_knob(args: argparse.Namespace) -> int:
    from msfs_mapper.runtime.keyboard import KEY_PRESETS, KNOB_ROLES, PRESS_ROLES, choice_for

    store = Store(args.home)
    update = {k: v for k, v in {"enabled": args.enabled, "keys": args.keys, "suppress": args.suppress,
                                 "radio_fallback": args.radio}.items()
              if v is not None}
    if args.drives:
        update["knob_role"] = KNOB_ROLES[args.drives][1]
    if args.press:
        update["press_role"] = PRESS_ROLES[args.press][1]
    knob = store.load_keyboard().model_copy(update=update)
    store.save_keyboard(knob)
    print(f"keyboard knob {'enabled' if knob.enabled else 'disabled'}: keys {KEY_PRESETS[knob.keys][0]};"
          f" turning drives {KNOB_ROLES[choice_for(KNOB_ROLES, knob.knob_role)][0]};"
          f" pressing does {PRESS_ROLES[choice_for(PRESS_ROLES, knob.press_role)][0]};"
          f" keys are {'swallowed' if knob.suppress else 'passed on to Windows'} while mapped")
    return 0


def cmd_learn(args: argparse.Namespace) -> int:
    from msfs_mapper.runtime.inputs import PygameInputSource
    from msfs_mapper.runtime.learn import learn_device

    mapper = Mapper(Store(args.home))
    device = next((d for d in mapper.setup(_detect()).devices if d.detected.index == args.index), None)
    if device is None or device.definition is None:
        print("Device not found or not in catalog; run `scan-setup` first to draft a definition.")
        return 1
    source = PygameInputSource()
    learned = learn_device(device.definition, args.index, lambda t: source.events(timeout=t))
    print(f"saved {mapper.catalog.save(learned)}")
    return 0


def _aircraft_from_args(args: argparse.Namespace) -> AircraftInfo:
    if args.title:
        return AircraftInfo(
            title=args.title, engine_type=args.engine_type, engine_count=args.engines,
            retractable_gear=args.retractable,
            category=args.category,
        )
    from msfs_mapper.aircraft.detect import SimConnectAircraftSource

    info = SimConnectAircraftSource().read()
    if info is None:
        raise SystemExit("No aircraft loaded in the sim (or pass --title)")
    return info


def print_mapping(setup: ControllerSetup, profile: AircraftProfile, mapping: MappingProfile) -> None:
    functions = functions_for(profile)
    names = {d.key: d.detected.name for d in setup.devices}
    print(f"\n{profile.aircraft.title}  [{profile.template}, mapped by {mapping.source}]")
    for b in mapping.bindings:
        lock = " (locked)" if b.locked else ""
        at = f" at {b.position}" if b.position else ""
        print(f"  {functions[b.function].name:<32} <- {names.get(b.device, b.device)} / {b.control}{at}{lock}")
    if mapping.unassigned_functions:
        print("  no free control for: " + ", ".join(mapping.unassigned_functions))
    for b in mapping.external:
        name = functions[b.function].name if b.function in functions else b.function
        print(f"  {name:<32} <- MobiFlight: {b.module} / {b.input}")
    if profile.notes:
        print(f"  notes: {profile.notes}")


def print_checklists(
    checklists: list[Checklist], setup: ControllerSetup | None = None, mapping: MappingProfile | None = None
) -> None:
    """Every step, with the control that does it when a mapping is given."""
    where = control_names(setup, mapping) if setup and mapping else {}
    for checklist in checklists:
        print(f"\n  {checklist.phase.replace('_', ' ').upper()}")
        for item in checklist.items:
            line = f"  [ ] {item.challenge}: {item.response}"
            if item.function in where:
                line += f"  <- {where[item.function]}"
            elif mapping and item.function in mapping.unassigned_functions:
                line += "  <- no free control"
            print(line)


def cmd_planes(args: argparse.Namespace) -> int:
    library = AircraftLibrary(Store(args.home).planes_dir)
    if args.add:
        try:
            model, path = library.add(args.add)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"saved {model.name} to {path}")
        return 0
    if args.id:
        model = library.models.get(args.id)
        if model is None:
            print(f"error: no plane {args.id!r}; run `msfs-mapper planes` for the list", file=sys.stderr)
            return 1
        print(f"{model.name}  [other phases from template {model.template}]")
        print_checklists(model.checklists)
        for source in model.sources:
            print(f"  source: {source}")
        return 0
    for model in library.models.values():
        origin = "yours" if model.id in library.user_ids else "built-in"
        print(f"{model.id:<20} {model.name}  ({origin}; {', '.join(c.phase for c in model.checklists)})")
    print(f"your plane files: {library.user_dir}")
    return 0


def print_export(mapper: Mapper) -> None:
    result = mapper.last_export
    if result is None:
        return
    if result.path:
        print(f"\nMobiFlight project: {result.path}")
        print(f"  {len(result.exported)} controls written; load this project in MobiFlight Connector."
              " `msfs-mapper run` leaves them to MobiFlight.")
    for name in result.needs_device_id:
        print(f"  {name}: not exported yet. Configure any one input of it in MobiFlight, save,"
              " and re-import the project so its MobiFlight device id is known.")


def cmd_map(args: argparse.Namespace) -> int:
    mapper = _mapper(args)
    setup = mapper.setup(_detect())
    profile = mapper.aircraft_profile(_aircraft_from_args(args), refresh=args.refresh)
    mapping = mapper.mapping(setup, profile, refresh=args.refresh)
    print_mapping(setup, profile, mapping)
    if args.checklist:
        print_checklists(profile.checklists, setup, mapping)
    print_export(mapper)
    return 0


def cmd_mobiflight_export(args: argparse.Namespace) -> int:
    store = Store(args.home)
    update = {"export_mobiflight": args.enabled} if args.enabled is not None else {}
    if args.folder is not None:
        update["export_folder"] = str(args.folder) if str(args.folder) else None
    settings = store.load_settings().model_copy(update=update)
    store.save_settings(settings)
    folder = settings.export_folder or store.home / "mobiflight"
    state = "on" if settings.export_mobiflight else "off"
    print(f"MobiFlight export is {state}; projects are written to {folder}")
    return 0


def cmd_gui(args: argparse.Namespace) -> int:
    from msfs_mapper.gui import launch_gui

    launch_gui(home=args.home, no_ai=args.no_ai)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from SimConnect import SimConnect

    from msfs_mapper.aircraft.detect import SimConnectAircraftSource, watch_aircraft
    from msfs_mapper.runtime.bridge import LogExecutor, Router, SimConnectExecutor
    from msfs_mapper.devices.mobiflight import mega_definition
    from msfs_mapper.firmware_config import encoder_pushes, load_mobiflight_config
    from msfs_mapper.runtime.inputs import MobiFlightSerialInputSource, PygameInputSource
    from msfs_mapper.runtime.keyboard import KEYBOARD_INDEX, KeyboardKnobHook

    mapper = _mapper(args)
    sim = SimConnect()
    source = PygameInputSource()
    detected = _detect()
    mobiflight_source = None
    extra = []
    if args.mobiflight_port:
        # The wiring saved with Configure Mega pins, unless the counts are given here.
        wiring = load_mobiflight_config(mapper.store.home / "mobiflight_mega.json")
        buttons = len(wiring["button_pins"]) if args.mobiflight_buttons is None else args.mobiflight_buttons
        encoders = len(wiring["encoder_pins"]) if args.mobiflight_encoders is None else args.mobiflight_encoders
        pushes = tuple(encoder_pushes(wiring)[:encoders])
        index = max((device.index for device in detected), default=-1) + 1
        name = f"MobiFlight Mega ({buttons}B/{encoders}E{'+push' if any(pushes) else ''})"
        panel = next((p for p in mapper.store.load_panels() if p.board.firmware == "msfs-mapper"), None)
        extra.append(SetupDevice(
            detected=DetectedDevice(index=index, name=name, num_buttons=buttons + encoders * 2 + len(pushes)),
            definition=mega_definition(buttons, encoders, panel, pushes),
        ))
        mobiflight_source = MobiFlightSerialInputSource(
            args.mobiflight_port, index, buttons, encoders, pushes=pushes)
        print(
            f"Connected MobiFlight Mega on {args.mobiflight_port} ({buttons} buttons, {encoders} encoders, "
            f"{sum(pushes)} of them press as a button too)"
        )
    setup = mapper.setup(detected, extra)
    router = None
    knob = None
    keyboard = next((d for d in setup.devices if d.detected.index == KEYBOARD_INDEX), None)
    if keyboard:
        # Swallow knob keys only while the current aircraft's mapping uses them.
        knob = KeyboardKnobHook(
            mapper.store.load_keyboard(),
            capture=lambda button: router is not None and router.handles(KEYBOARD_INDEX, button),
            radio=any(c.positions for c in keyboard.controls),
        )
        knob.start()
    executor = LogExecutor() if args.dry_run else SimConnectExecutor(sim)
    loaded: queue.Queue[AircraftInfo] = queue.Queue()
    aircraft_source = SimConnectAircraftSource(sim)

    def watcher() -> None:
        for info in watch_aircraft(aircraft_source.read):
            loaded.put(info)

    threading.Thread(target=watcher, daemon=True).start()
    print("Waiting for an aircraft to load... (Ctrl+C to quit)")
    try:
        while True:
            try:
                info = loaded.get_nowait()
                profile = mapper.aircraft_profile(info)
                mapping = mapper.mapping(setup, profile)
                print_mapping(setup, profile, mapping)
                print_export(mapper)
                routed = mapper.routed_mapping(setup, profile, mapping)
                router = Router(setup, routed, functions_for(profile), executor,
                                held=source.held, announce=print)
            except queue.Empty:
                pass
            # Short timeout so keyboard knob and Mega events are forwarded without noticeable lag.
            events = list(source.events(timeout=0.02))
            if knob:
                events.extend(knob.drain())
            if mobiflight_source:
                events.extend(mobiflight_source.events(timeout=0))
            for event in events:
                if router:
                    router.handle(event)
    except KeyboardInterrupt:
        return 0
    finally:
        if knob:
            knob.stop()
        if mobiflight_source:
            mobiflight_source.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="msfs-mapper", description=__doc__)
    parser.add_argument("--home", type=Path, default=None, help="data directory (default ~/.msfs-mapper)")
    parser.add_argument("--no-ai", action="store_true", help="offline: templates and heuristics only")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("devices", help="list connected controllers and catalog matches").set_defaults(fn=cmd_devices)

    p = sub.add_parser("scan-setup", help="locate devices from a photo of your setup")
    p.add_argument("photo", type=Path)
    p.set_defaults(fn=cmd_scan_setup)

    p = sub.add_parser("import-mobiflight", help="respect inputs from a MobiFlight .mfproj or .mcc project")
    p.add_argument("project", type=Path)
    share = p.add_mutually_exclusive_group()
    share.add_argument("--share-buttons", dest="share", action="store_const", const=True,
                       help="also map MobiFlight buttons/knobs' functions to your other buttons and knobs")
    share.add_argument("--no-share-buttons", dest="share", action="store_const", const=False,
                       help="leave every MobiFlight function to MobiFlight only (default)")
    p.set_defaults(fn=cmd_import_mobiflight, share=None)

    sub.add_parser("gui", help="open the mapper window").set_defaults(fn=cmd_gui)

    p = sub.add_parser("mobiflight-export", help="write mappings into MobiFlight projects (on by default)")
    on_off = p.add_mutually_exclusive_group()
    on_off.add_argument("--on", dest="enabled", action="store_const", const=True)
    on_off.add_argument("--off", dest="enabled", action="store_const", const=False)
    p.add_argument("--folder", type=Path, help="where to write the projects ('' for the default)")
    p.set_defaults(fn=cmd_mobiflight_export, enabled=None)

    from msfs_mapper.runtime.keyboard import KEY_PRESETS, KNOB_ROLES, PRESS_ROLES

    p = sub.add_parser("keyboard-knob", help="use a keyboard volume knob as an encoder")
    on_off = p.add_mutually_exclusive_group()
    on_off.add_argument("--enable", dest="enabled", action="store_const", const=True)
    on_off.add_argument("--disable", dest="enabled", action="store_const", const=False)
    p.add_argument("--keys", choices=list(KEY_PRESETS), help="which keys the knob sends")
    p.add_argument("--drives", choices=list(KNOB_ROLES), help="what turning the knob controls")
    p.add_argument("--press", choices=list(PRESS_ROLES), help="what pressing the knob does")
    suppress = p.add_mutually_exclusive_group()
    suppress.add_argument("--suppress", dest="suppress", action="store_const", const=True,
                          help="stop Windows changing the volume while the knob is mapped (default)")
    suppress.add_argument("--no-suppress", dest="suppress", action="store_const", const=False,
                          help="let Windows still change the volume")
    radio = p.add_mutually_exclusive_group()
    radio.add_argument("--radio-fallback", dest="radio", action="store_const", const=True,
                       help="tune the radio with these keys when no MobiFlight or Bravo knob can (default)")
    radio.add_argument("--no-radio-fallback", dest="radio", action="store_const", const=False)
    p.set_defaults(fn=cmd_keyboard_knob, enabled=None, suppress=None, radio=None)

    p = sub.add_parser("learn", help="confirm a device's button/axis indices interactively")
    p.add_argument("index", type=int, help="device index from `devices`")
    p.set_defaults(fn=cmd_learn)

    p = sub.add_parser("map", help="build (or show the saved) mapping for an aircraft")
    p.add_argument("--title", help="aircraft title; omit to read it from the running sim")
    p.add_argument("--engine-type", type=int, default=0, help="0 piston, 1 jet, 3 helicopter turbine, 5 turboprop")
    p.add_argument("--category", default="Airplane", help="aircraft category (e.g. Airplane, Helicopter)")
    p.add_argument("--engines", type=int, default=1)
    p.add_argument("--retractable", action="store_true", help="retractable landing gear")
    p.add_argument("--refresh", action="store_true", help="regenerate even if a mapping is saved")
    p.add_argument("--checklist", action="store_true", help="also print each checklist step with its control")
    p.set_defaults(fn=cmd_map)

    p = sub.add_parser("planes", help="list, show or add plane models with their own checklists")
    p.add_argument("id", nargs="?", help="show this plane's checklists")
    p.add_argument("--add", type=Path, metavar="FILE", help="check a plane .yaml file and add it to your library")
    p.set_defaults(fn=cmd_planes)


    p = sub.add_parser("run", help="auto-map each aircraft as it loads and drive the sim")
    p.add_argument("--dry-run", action="store_true", help="log actions instead of sending them")
    p.add_argument("--mobiflight-port", help="COM port for the companion Mega serial firmware")
    p.add_argument("--mobiflight-buttons", type=int,
                   help="number of Mega buttons (default: from the saved Mega pins)")
    p.add_argument("--mobiflight-encoders", type=int,
                   help="number of Mega encoders (default: from the saved Mega pins, with their pushes)")
    p.set_defaults(fn=cmd_run)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(levelname)s %(message)s")
    try:
        return args.fn(args)
    except AIError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except ModuleNotFoundError as exc:
        if exc.name not in {"pygame", "SimConnect"}:
            raise
        print(f"error: {exc.name} is not installed; on the PC running MSFS: pip install msfs-mapper[sim]",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
