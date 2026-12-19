'''
 * Name: Bounce Layers
 * Author: Jesse Rope
 * AI: Claude (Opus 4.8)
 * Wwise: 2025.1.8
 * Script Version: 1.0
 * About:
    # Flattens a multi-layer container into one Random container of N baked
    # takes, recorded through the Wwise Recorder:
    #   1. Resolve the target (GUID arg or selection); detect infinite loops.
    #   2. Prompt for options.
    #   3. Reroute the target to the capture bus; flatten positioning and
    #      compensate hierarchy gain.
    #   4. Play it N times, one WAV per take; trim silence.
    #   5. Import into "<Name>_COMP" (one take: a Sound under the target); set
    #      looping.
    #   6. Move the originals into a disabled "preComp" (unless Test Run).
    #   7. Restore everything.
    # Setup and usage: jrope_BounceLayers_README.md.
 * Changelog:
    # 1.1 - Bounces of infinitely-looping sources now loop infinitely too,
    #       either as a looping container or looping takes, with an optional
    #       crossfade; looping Random/Sequence containers are detected
    # 1.0 - Initial Release
'''

from __future__ import annotations

if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import argparse
import array
import math
import os
import re
import sys
import time
import wave
from dataclasses import dataclass, field

import tkinter
from tkinter.messagebox import showinfo, showerror
from waapi import WaapiClient, CannotConnectToWaapiException

# Hidden Tk root; every dialog is a Toplevel of it. Destroyed at exit.
_TK_ROOT = tkinter.Tk()
_TK_ROOT.withdraw()


# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------

COMP_SUFFIX = "_COMP"       # "Foo" -> "Foo_COMP" holding "Foo_COMP_01", _02, ...
PRECOMP_NAME = "preComp"    # disabled container inside the target holding originals
DEFAULT_VARIATIONS = 5

# Looping for infinite-loop bounces:
#   "container" - _COMP loops (Continuous + Infinite); crossfade = Xfade transition.
#   "source"    - each take loops; crossfade = source loop crossfade.
DEFAULT_LOOP_MODE = "container"
DEFAULT_XFADE = 1         # seconds; 0 = off

# Voice Volume + Make-Up Gain on the target and its ancestors is baked into the
# takes and applied again on playback, so it is cancelled:
#   "pre"  - boost the target's Voice Volume during capture (can clip but preferrable un-normalized sounds).
#   "post" - set _COMP's Voice Volume afterwards. (use for normalized sounds)
#   "off"  - no compensation.
VOLUME_COMPENSATION = "post"

# Positioning would also be baked in and applied twice. When True the target's
# positioning is overridden and flattened for the capture, then restored. Only
# the enable flags change, never the Attenuation ShareSet reference.
NEUTRALIZE_POSITIONING = True

# Capture values (verified on 2025.1.8; 3DSpatialization 0 = None).
# ListenerRelativeRouting gates the whole 3D chain, so attenuation stays off
# even if the EnableAttenuation write fails.
POSITIONING_CAPTURE_VALUES = {
    "ListenerRelativeRouting": False,
    "EnableAttenuation": False,
    "3DSpatialization": 0,
}
# ---------------------------------------------------------------------------

WAAPI_URL = "ws://127.0.0.1:8080/waapi"

# Made once by the setup script (a bus made at runtime over WAAPI records
# nothing). Both are found by name, so they can live anywhere.
CAPTURE_BUS_NAME = "BounceLayers_CaptureBus"
RECORDER_SHARESET_NAME = "BounceLayers_Recorder"
RECORDER_FILE_PROPERTY = "AuthoringFilename"   # Recorder output path, set per take
BUS_BYPASS_PROPERTY = "BypassEffect"           # toggled to finalize each take's file

# Raw takes, deleted after import copies them into Originals.
SCRATCH_DIR = os.path.join(
    os.environ.get("TEMP", os.path.expanduser("~")), "BounceLayers"
)

# Timing (seconds).
TRANSPORT_POLL = 0.1        # how often to poll transport state
IDLE_TAIL = 0.5             # extra time recorded after the object goes idle (tail)
INTER_TAKE_PAUSE = 0.25     # settle time between takes
AUTO_MAX_DURATION = 60.0    # cap when no record length is set
WARMUP_TIMEOUT = 3.0        # max wait for transport to reach "playing"

# Silence trim. Lead and tail use separate thresholds: a shared one cut decays
# off mid-tail.
TRIM_LEAD_DB = -60.0        # lead silence below this is removed
TRIM_LEAD_PREROLL_MS = 0    # kept before the first audible frame
TRIM_TAIL_DB = -50.0        # tail silence below this is removed
TRIM_TAIL_HOLD_MS = 25      # kept after the last audible frame
TRIM_FADE_MS = 25           # fade when a take ends in audible signal
TRUNCATION_WARN_DB = -45.0  # warn if a take ends louder than this (cut off)

CONTAINER_TYPES = {
    "BlendContainer",
    "RandomSequenceContainer",  # Random AND Sequence share this Wwise type
    "SwitchContainer",
    "ActorMixer",
    "PropertyContainer",        # Wwise 2025 name for an Actor-Mixer
}


def log(msg: str) -> None:
    print(f"[bounce] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

@dataclass
class Target:
    id: str
    name: str
    type: str
    path: str
    parent_id: str
    output_bus: str | None                 # original, restored in teardown
    override_output: bool                  # original, restored in teardown
    sources: list[dict] = field(default_factory=list)   # immediate children
    has_infinite_loop: bool = False        # an active descendant loops forever
    looping_sources: list[dict] = field(default_factory=list)
    originals_subfolder: str = ""
    rerouting_descendants: list[dict] = field(default_factory=list)
    own_volume: float = 0.0
    hierarchy_gain: float = 0.0            # Volume + MakeUpGain, target + ancestors
    volume_chain: list[dict] = field(default_factory=list)
    pre_comp_applied: bool = False
    positioning: dict = field(default_factory=dict)   # original, restored in teardown
    positioning_applied: bool = False
    positioning_descendants: list[dict] = field(default_factory=list)


@dataclass
class RunOptions:
    variations: int
    record_length: float | None            # None => auto-stop on idle
    dry_run: bool
    comp_as_makeup: bool = False           # compensate as Make-Up Gain on _COMP
    loop_mode: str = DEFAULT_LOOP_MODE     # "container" | "source"
    xfade: float = 0.0                     # loop crossfade, seconds; 0 = off


# ---------------------------------------------------------------------------
# WAAPI helpers
# ---------------------------------------------------------------------------

def waql(client: WaapiClient, query: str, return_fields: list[str]) -> list[dict]:
    res = client.call(
        "ak.wwise.core.object.get",
        {"waql": query},
        options={"return": return_fields},
    )
    return (res or {}).get("return", [])


def get_selected(client: WaapiClient) -> str | None:
    res = client.call(
        "ak.wwise.ui.getSelectedObjects",
        {},
        options={"return": ["id", "type"]},
    )
    objs = (res or {}).get("objects", [])
    return objs[0]["id"] if objs else None


# Sounds and Random/Sequence containers store looping under different names; a
# container's Loop only applies in Continuous mode. Other types can't loop.
SOUND_LOOP_FIELDS = ["@IsLoopingEnabled", "@IsLoopingInfinite", "@LoopCount"]
CONTAINER_LOOP_FIELDS = [
    "@PlayMechanismStepOrContinuous",        # 0 = Continuous, 1 = Step
    "@PlayMechanismLoop",
    "@PlayMechanismInfiniteOrNumberOfLoops",  # 1 = Infinite, 0 = No. of loops
    "@PlayMechanismLoopCount",
]
PLAY_MODE_CONTINUOUS = 0
TRANSITION_XFADE_AMP = 0                   # PlayMechanismSpecialTransitionsType
LOOP_MODE_INFINITE = 1                     # per getPropertyInfo, not 0


def _loop_info(o: dict) -> dict | None:
    """{"_infinite", "_loop_count"} for an object that loops, else None."""
    if o.get("type") == "Sound":
        if not o.get("@IsLoopingEnabled"):
            return None
        return {"_infinite": bool(o.get("@IsLoopingInfinite")),
                "_loop_count": o.get("@LoopCount")}
    if o.get("type") == "RandomSequenceContainer":
        if not o.get("@PlayMechanismLoop"):
            return None
        if o.get("@PlayMechanismStepOrContinuous") != PLAY_MODE_CONTINUOUS:
            return None                     # Step mode ignores Loop
        return {"_infinite": (o.get("@PlayMechanismInfiniteOrNumberOfLoops")
                              == LOOP_MODE_INFINITE),
                "_loop_count": o.get("@PlayMechanismLoopCount")}
    return None


def resolve_target(client: WaapiClient, target_id: str | None) -> Target:
    if not target_id:
        target_id = get_selected(client)
    if not target_id:
        raise SystemExit("No target given and nothing selected in Wwise.")

    fields = [
        "id", "name", "type", "path", "parent",
        "@OverrideOutput", "@OutputBus", "@Volume",
        "@OverridePositioning", *(f"@{p}" for p in POSITIONING_CAPTURE_VALUES),
    ]
    rows = waql(client, f'$ "{target_id}"', fields)
    if not rows:
        raise SystemExit(f"Target {target_id} not found.")
    row = rows[0]
    if row["type"] not in CONTAINER_TYPES:
        raise SystemExit(
            f"Target '{row['name']}' is a {row['type']}; expected one of "
            f"{sorted(CONTAINER_TYPES)}."
        )

    parent = row.get("parent") or {}
    output_bus = row.get("@OutputBus")
    if isinstance(output_bus, dict):
        output_bus = output_bus.get("id")

    tgt = Target(
        id=row["id"],
        name=row["name"],
        type=row["type"],
        path=row["path"],
        parent_id=parent.get("id", ""),
        output_bus=output_bus,
        override_output=bool(row.get("@OverrideOutput")),
    )

    # Every child, loose Sounds included, is captured and then disabled.
    tgt.sources = waql(
        client,
        f'$ "{target_id}" select children',
        ["id", "name", "type", "path"],
    )

    # Only an active infinite loop needs a record length; finite loops and
    # one-shots end on their own. Active = it and every ancestor up to the target
    # are included (excluded objects are silent in the transport).
    subtree = waql(
        client,
        f'$ "{target_id}" select this, descendants',
        ["id", "name", "type", "parent", "@Inclusion",
         *SOUND_LOOP_FIELDS, *CONTAINER_LOOP_FIELDS],
    )
    by_id = {o["id"]: o for o in subtree}

    def _active(oid: str) -> bool:
        o = by_id.get(oid)
        if o is None:                       # above the target
            return True
        if o.get("@Inclusion") is False:
            return False
        if oid == target_id:
            return True
        return _active((o.get("parent") or {}).get("id"))

    tgt.looping_sources = []
    for o in subtree:
        info = _loop_info(o)
        if info is not None:
            tgt.looping_sources.append(
                {**o, **info, "_active": _active(o["id"])})
    tgt.has_infinite_loop = any(
        s["_active"] and s["_infinite"] for s in tgt.looping_sources
    )

    # These bypass the capture bus, so they're missing from the bounce (warned).
    tgt.rerouting_descendants = waql(
        client,
        f'$ "{target_id}" select descendants where @OverrideOutput = true',
        ["id", "name", "type", "@OutputBus"],
    )

    # These keep their own positioning, baked into the bounce (warned, not touched).
    tgt.positioning_descendants = waql(
        client,
        f'$ "{target_id}" select descendants where @OverridePositioning = true',
        ["id", "name", "type", "@EnableAttenuation", "@Attenuation"],
    )

    # Gain to compensate (see VOLUME_COMPENSATION). Work Units/Folders return None.
    tgt.volume_chain = waql(
        client,
        f'$ "{target_id}" select this, ancestors',
        ["name", "type", "@Volume", "@MakeUpGain"],
    )
    tgt.hierarchy_gain = sum(
        (r.get("@Volume") or 0.0) + (r.get("@MakeUpGain") or 0.0)
        for r in tgt.volume_chain
    )
    tgt.own_volume = row.get("@Volume") or 0.0

    # Snapshot for teardown.
    tgt.positioning = {
        p: row.get(f"@{p}")
        for p in ("OverridePositioning", *POSITIONING_CAPTURE_VALUES)
    }

    # Takes land in the same Originals subfolder as the sources they replace.
    tgt.originals_subfolder = _derive_originals_subfolder(client, target_id)
    return tgt


def _derive_originals_subfolder(client: WaapiClient, target_id: str) -> str:
    rows = waql(
        client,
        f'$ "{target_id}" select descendants where type = "Sound"',
        ["id", "sound:originalWavFilePath"],
    )
    for r in rows:
        p = r.get("sound:originalWavFilePath")
        if p:
            # .../Originals/SFX/<subfolder>/<file>.wav  ->  <subfolder>
            m = re.search(r"[/\\]Originals[/\\]SFX[/\\](.*)[/\\][^/\\]+$", p)
            if m:
                return m.group(1).replace("\\", "/")
    return ""  # Originals/SFX root


# ---------------------------------------------------------------------------
# Capture rig  (pre-made dedicated bus + Recorder ShareSet)
# ---------------------------------------------------------------------------

@dataclass
class CaptureRig:
    bus_id: str
    shareset_id: str


def build_capture_rig(client: WaapiClient, tgt: Target) -> CaptureRig:
    """Reroute the target to the capture bus, isolating it from the wider mix."""
    bus_rows = waql(
        client,
        f'$ from type Bus where name = "{CAPTURE_BUS_NAME}"',
        ["id", "name", "path"],
    )
    if not bus_rows:
        raise SystemExit(
            f"Capture bus '{CAPTURE_BUS_NAME}' not found.\n"
            "Create it once (see README 'One-time setup'): an Audio Bus under the "
            "Master Audio Bus, with the Recorder ShareSet as its only effect."
        )
    # Names needn't be unique: say which one is used.
    if len(bus_rows) > 1:
        chosen = bus_rows[0].get("path", bus_rows[0]["id"])
        others = ", ".join(b.get("path", b["id"]) for b in bus_rows[1:])
        log(f"WARNING: {len(bus_rows)} buses named '{CAPTURE_BUS_NAME}' exist; "
            f"using {chosen} (others: {others}). Rename or remove the extras so "
            "the capture bus is unambiguous.")
    bus_id = bus_rows[0]["id"]

    shareset = _find_recorder_shareset(client)
    if not shareset:
        raise SystemExit(
            f"Recorder ShareSet '{RECORDER_SHARESET_NAME}' not found.\n"
            "Create it once (see README 'One-time setup'): a Wwise Recorder "
            "ShareSet under Effects, then rerun."
        )

    client.call("ak.wwise.core.object.setProperty",
                {"object": tgt.id, "property": "OverrideOutput", "value": True})
    client.call("ak.wwise.core.object.setReference",
                {"object": tgt.id, "reference": "OutputBus", "value": bus_id})
    log("Routed target -> capture bus")

    return CaptureRig(bus_id=bus_id, shareset_id=shareset)


def _find_recorder_shareset(client: WaapiClient) -> str | None:
    """Recorder ShareSet id by name; warns if the name is ambiguous."""
    rows = waql(client,
                f'$ from type Effect where name = "{RECORDER_SHARESET_NAME}"',
                ["id", "name", "path"])
    if not rows:
        return None
    if len(rows) > 1:
        chosen = rows[0].get("path", rows[0]["id"])
        others = ", ".join(r.get("path", r["id"]) for r in rows[1:])
        log(f"WARNING: {len(rows)} effects named '{RECORDER_SHARESET_NAME}' exist; "
            f"using {chosen} (others: {others}). Rename or remove the extras so "
            "the Recorder ShareSet is unambiguous.")
    return rows[0]["id"]


def _arm_recorder(client: WaapiClient, rig: CaptureRig) -> None:
    client.call("ak.wwise.core.object.setProperty",
                {"object": rig.bus_id, "property": BUS_BYPASS_PROPERTY,
                 "value": False})


def _flush_recorder(client: WaapiClient, rig: CaptureRig) -> None:
    """Bypassing the bus effect finalizes the current take's file."""
    client.call("ak.wwise.core.object.setProperty",
                {"object": rig.bus_id, "property": BUS_BYPASS_PROPERTY,
                 "value": True})


def _set_recorder_output(client: WaapiClient, rig: CaptureRig, out_path: str) -> None:
    client.call("ak.wwise.core.object.setProperty", {
        "object": rig.shareset_id,
        "property": RECORDER_FILE_PROPERTY,
        "value": out_path,
    })


# ---------------------------------------------------------------------------
# Transport playback  ->  one finalized WAV per take
# ---------------------------------------------------------------------------

def capture_takes(client: WaapiClient, tgt: Target, rig: CaptureRig,
                  opts: RunOptions) -> list[str]:
    os.makedirs(SCRATCH_DIR, exist_ok=True)
    safe = _safe_name(tgt.name)

    transport = client.call("ak.wwise.core.transport.create", {"object": tgt.id})
    transport_id = transport["transport"]
    take_files: list[str] = []
    try:
        for i in range(1, opts.variations + 1):
            # A single take becomes a Sound named after the stem: no "_01".
            stem = (f"{safe}{COMP_SUFFIX}" if opts.variations == 1
                    else f"{safe}{COMP_SUFFIX}_{i:02d}")
            out = os.path.join(SCRATCH_DIR, f"{stem}.wav")
            if os.path.exists(out):
                os.remove(out)
            _set_recorder_output(client, rig, out)
            _arm_recorder(client, rig)

            log(f"Take {i}/{opts.variations} -> {os.path.basename(out)}")
            client.call("ak.wwise.core.transport.executeAction",
                        {"transport": transport_id, "action": "play"})
            _wait_for_take(client, transport_id, opts)
            client.call("ak.wwise.core.transport.executeAction",
                        {"transport": transport_id, "action": "stop"})

            _flush_recorder(client, rig)
            time.sleep(INTER_TAKE_PAUSE)

            if os.path.exists(out):
                take_files.append(out)
                _warn_if_truncated(out, i)
            else:
                log(f"  WARNING: no file written for take {i} (see VERIFY-LIVE).")
    finally:
        client.call("ak.wwise.core.transport.destroy",
                    {"transport": transport_id})
    return take_files


def _wait_for_take(client: WaapiClient, transport_id: str, opts: RunOptions) -> None:
    """Record until the transport goes idle (plus IDLE_TAIL) or the cap is hit:
    record_length when set, else AUTO_MAX_DURATION."""
    cap = opts.record_length if opts.record_length is not None else AUTO_MAX_DURATION
    start = time.monotonic()
    while time.monotonic() - start < WARMUP_TIMEOUT:
        if _state(client, transport_id) == "playing":
            break
        time.sleep(TRANSPORT_POLL)
    play_start = time.monotonic()
    reached_idle = False
    while time.monotonic() - play_start < cap:
        if _state(client, transport_id) != "playing":
            reached_idle = True
            break
        time.sleep(TRANSPORT_POLL)
    if reached_idle:
        time.sleep(IDLE_TAIL)


def _state(client: WaapiClient, transport_id: str) -> str:
    res = client.call("ak.wwise.core.transport.getState",
                      {"transport": transport_id})
    return (res or {}).get("state", "")


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

def import_takes(client: WaapiClient, tgt: Target, take_files: list[str]) -> str:
    """Import into "<Name>_COMP" (a single take: a Sound under the target).
    Returns the comp object's id."""
    single = len(take_files) == 1
    comp = f"{_safe_name(tgt.name)}{COMP_SUFFIX}"
    subfolder = tgt.originals_subfolder or _safe_name(tgt.name)
    imports = []
    for wav in take_files:
        stem = os.path.splitext(os.path.basename(wav))[0]
        if single:
            comp = stem
        imports.append({
            "audioFile": wav,
            "objectPath": (
                f"{tgt.path}\\<Sound SFX>{stem}" if single else
                f"{tgt.path}\\<Random Container>{comp}\\<Sound SFX>{stem}"
            ),
            "originalsSubFolder": subfolder,
        })
    client.call("ak.wwise.core.audio.import", {
        "importOperation": "createNew",
        "default": {"importLanguage": "SFX"},
        "imports": imports,
    })
    if single:
        log(f"Imported 1 take as '{comp}' under the target")
    else:
        log(f"Imported {len(take_files)} takes into '{comp}'")
    rows = waql(client, f'$ "{tgt.id}" select children where name = "{comp}"', ["id"])
    return rows[0]["id"] if rows else ""


# ---------------------------------------------------------------------------
# Looping  (infinite-loop bounces only)
# ---------------------------------------------------------------------------

def max_xfade(loop_length: float) -> float:
    """Longest crossfade a take supports: it overlaps both ends, so half."""
    return max(0.0, loop_length / 2.0)


def _wav_duration(path: str) -> float:
    """WAV length in seconds from the RIFF chunks (`wave` rejects float WAVs)."""
    import struct
    with open(path, "rb") as f:
        if f.read(12)[8:12] != b"WAVE":
            raise ValueError("not a WAV file")
        byte_rate = data_len = None
        while byte_rate is None or data_len is None:
            head = f.read(8)
            if len(head) < 8:
                break
            cid, size = head[:4], struct.unpack("<I", head[4:])[0]
            if cid == b"fmt ":
                byte_rate = struct.unpack("<I", f.read(size)[8:12])[0]
                if size % 2:
                    f.read(1)
            elif cid == b"data":
                data_len = size
            else:
                f.seek(size + (size % 2), 1)
    if not byte_rate or data_len is None:
        raise ValueError("missing fmt/data chunk")
    return data_len / byte_rate


def _set(client: WaapiClient, obj: str, prop: str, value) -> None:
    client.call("ak.wwise.core.object.setProperty",
                {"object": obj, "property": prop, "value": value})


def apply_loop_settings(client: WaapiClient, comp_id: str, tgt: Target,
                        opts: RunOptions, take_files: list[str]) -> None:
    """Make the bounce loop as opts.loop_mode says (see DEFAULT_LOOP_MODE)."""
    if not tgt.has_infinite_loop or not comp_id:
        return

    durations = {}
    for f in take_files:
        try:
            durations[os.path.splitext(os.path.basename(f))[0]] = _wav_duration(f)
        except Exception as e:
            log(f"  (could not read the length of {os.path.basename(f)}: {e})")

    mode = opts.loop_mode
    if mode == "container" and len(take_files) == 1:
        log("Looping: a single take has no container to loop -- "
            "looping the take itself instead")
        mode = "source"

    xfade = opts.xfade
    if xfade > 0 and durations:
        limit = max_xfade(min(durations.values()))
        if xfade > limit:
            log(f"  WARNING: a {xfade:g}s crossfade doesn't fit the shortest take "
                f"({min(durations.values()):.3f}s after trimming); using "
                f"{limit:.3f}s")
            xfade = limit

    takes = waql(
        client,
        f'$ "{comp_id}" select this, descendants where type = "Sound"',
        ["id", "name"],
    )

    if mode == "container":
        for take in takes:
            _set(client, take["id"], "IsLoopingEnabled", False)
        for prop, value in (
                ("PlayMechanismStepOrContinuous", PLAY_MODE_CONTINUOUS),
                ("PlayMechanismLoop", True),
                ("PlayMechanismInfiniteOrNumberOfLoops", LOOP_MODE_INFINITE),
                ("PlayMechanismSpecialTransitions", xfade > 0)):
            _set(client, comp_id, prop, value)
        if xfade > 0:
            _set(client, comp_id, "PlayMechanismSpecialTransitionsType",
                 TRANSITION_XFADE_AMP)
            _set(client, comp_id, "PlayMechanismSpecialTransitionsValue",
                 round(xfade, 3))
        log("Looping: the comp container loops infinitely (Continuous)"
            + (f" with a {xfade:g}s crossfade" if xfade > 0 else ""))
        return

    # "source"
    for take in takes:
        _set(client, take["id"], "IsLoopingEnabled", True)
        _set(client, take["id"], "IsLoopingInfinite", True)
    if xfade > 0:
        # Loop points half a crossfade in from each end. Seconds, but
        # CrossfadeDuration is in ms.
        sources = waql(
            client,
            f'$ "{comp_id}" select this, descendants '
            f'where type = "AudioFileSource"',
            ["id", "name", "parent"],
        )
        for src in sources:
            parent = (src.get("parent") or {}).get("name", "")
            length = durations.get(src["name"], durations.get(parent))
            if length is None:
                log(f"  WARNING: no take length for '{src['name']}'; "
                    f"left without a loop crossfade")
                continue
            xf = min(xfade, max_xfade(length))
            for prop, value in (("OverrideWavLoop", True),
                                ("LoopBegin", round(xf / 2, 5)),
                                ("LoopEnd", round(length - xf / 2, 5)),
                                ("CrossfadeDuration", round(xf * 1000, 3))):
                _set(client, src["id"], prop, value)
    log(f"Looping: set {len(takes)} take(s) to loop infinitely"
        + (f" with a {xfade:g}s loop crossfade" if xfade > 0 else ""))


# ---------------------------------------------------------------------------
# Hierarchy voice-gain compensation  (see VOLUME_COMPENSATION in CONFIG)
# ---------------------------------------------------------------------------

def _compensation(tgt: Target) -> float:
    """dB that cancels the baked-in hierarchy gain."""
    return -tgt.hierarchy_gain


def apply_positioning_neutralization(client: WaapiClient, tgt: Target) -> None:
    """Flatten the target's positioning for the capture. The override goes on
    first so the values land on the target itself, and positioning_applied is set
    right after, so a later failure still gets a full restore."""
    if not NEUTRALIZE_POSITIONING or not tgt.positioning:
        return
    client.call("ak.wwise.core.object.setProperty",
                {"object": tgt.id, "property": "OverridePositioning",
                 "value": True})
    tgt.positioning_applied = True
    for prop, value in POSITIONING_CAPTURE_VALUES.items():
        try:
            client.call("ak.wwise.core.object.setProperty",
                        {"object": tgt.id, "property": prop, "value": value})
        except Exception as e:
            # Not every type/version has every property.
            log(f"WARNING: could not set {prop} for the capture: {e}")
    was = ", ".join(f"{p}={tgt.positioning.get(p)}" for p in tgt.positioning)
    log(f"Positioning neutralized for capture (was {was})")


def apply_pre_bounce_compensation(client: WaapiClient, tgt: Target,
                                  opts: "RunOptions") -> None:
    """"pre" mode: boost the target's Voice Volume (teardown restores it)."""
    comp = _compensation(tgt)
    if opts.comp_as_makeup or VOLUME_COMPENSATION != "pre" or abs(comp) < 1e-6:
        return
    client.call("ak.wwise.core.object.setProperty",
                {"object": tgt.id, "property": "Volume",
                 "value": tgt.own_volume + comp})
    tgt.pre_comp_applied = True
    log(f"Pre-bounce compensation: target Volume {tgt.own_volume:+.2f} -> "
        f"{tgt.own_volume + comp:+.2f} dB")


def apply_post_import_compensation(client: WaapiClient, comp_id: str,
                                   tgt: Target, opts: "RunOptions") -> None:
    """Compensate on _COMP: Make-Up Gain if comp_as_makeup, else Voice Volume in
    "post" mode."""
    comp = _compensation(tgt)
    if abs(comp) < 1e-6 or not comp_id:
        return
    if opts.comp_as_makeup:
        client.call("ak.wwise.core.object.setProperty",
                    {"object": comp_id, "property": "MakeUpGain", "value": comp})
        log(f"Post-import compensation: {_safe_name(tgt.name)}{COMP_SUFFIX} "
            f"Make-Up Gain = {comp:+.2f} dB")
        return
    if VOLUME_COMPENSATION != "post":
        return
    client.call("ak.wwise.core.object.setProperty",
                {"object": comp_id, "property": "Volume", "value": comp})
    log(f"Post-import compensation: {_safe_name(tgt.name)}{COMP_SUFFIX} "
        f"Voice Volume = {comp:+.2f} dB")


# ---------------------------------------------------------------------------
# Disable originals
# ---------------------------------------------------------------------------

def disable_sources(client: WaapiClient, tgt: Target) -> None:
    """Move the sources into an excluded PRECOMP_NAME container inside the target.
    A container, because a Folder can't nest inside one."""
    if not tgt.sources:
        log("No source layers to disable.")
        return

    precomp = client.call("ak.wwise.core.object.create", {
        "parent": tgt.id,
        "type": "BlendContainer",
        "name": PRECOMP_NAME,
        "onNameConflict": "merge",
    })
    precomp_id = precomp["id"]

    for src in tgt.sources:
        client.call("ak.wwise.core.object.move",
                    {"object": src["id"], "parent": precomp_id})
        log(f"Moved source '{src['name']}' -> {PRECOMP_NAME}")

    # Inclusion is hierarchical: this excludes everything inside.
    client.call("ak.wwise.core.object.setProperty",
                {"object": precomp_id, "property": "Inclusion", "value": False})
    log(f"Set {PRECOMP_NAME} Inclusion = false")


# ---------------------------------------------------------------------------
# Teardown
# ---------------------------------------------------------------------------

def teardown(client: WaapiClient, tgt: Target, rig: CaptureRig | None) -> None:
    if tgt is not None and tgt.pre_comp_applied:
        try:
            client.call("ak.wwise.core.object.setProperty",
                        {"object": tgt.id, "property": "Volume",
                         "value": tgt.own_volume})
            log(f"Restored target Voice Volume ({tgt.own_volume:+.2f} dB)")
        except Exception as e:
            log(f"WARNING: could not restore target Voice Volume: {e}")
    # Values first, while the override is still on; the override flag last.
    if tgt is not None and tgt.positioning_applied:
        for prop in list(POSITIONING_CAPTURE_VALUES) + ["OverridePositioning"]:
            try:
                client.call("ak.wwise.core.object.setProperty",
                            {"object": tgt.id, "property": prop,
                             "value": tgt.positioning[prop]})
            except Exception as e:
                log(f"WARNING: could not restore {prop}: {e}")
        log("Restored target positioning")
    if rig is None:
        return
    # Bus first, while overriding; then the original override flag.
    try:
        if tgt.output_bus:
            client.call("ak.wwise.core.object.setReference",
                        {"object": tgt.id, "reference": "OutputBus",
                         "value": tgt.output_bus})
        client.call("ak.wwise.core.object.setProperty",
                    {"object": tgt.id, "property": "OverrideOutput",
                     "value": tgt.override_output})
        log("Restored target routing")
    except Exception as e:
        log(f"WARNING: could not fully restore routing: {e}")
    # Leave the capture bus effect un-bypassed (its idle state).
    try:
        client.call("ak.wwise.core.object.setProperty",
                    {"object": rig.bus_id, "property": BUS_BYPASS_PROPERTY,
                     "value": False})
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_") or "Container"


def _read_wav16(path: str):
    """(params, array('h')); the array is None unless the WAV is 16-bit."""
    with wave.open(path, "rb") as w:
        params = w.getparams()
        frames = w.readframes(w.getnframes())
    if params.sampwidth != 2:
        return params, None
    a = array.array("h")
    a.frombytes(frames)
    return params, a


def _peak_db(samples) -> float:
    peak = max((abs(v) for v in samples), default=0)
    return -99.0 if peak <= 0 else 20.0 * math.log10(peak / 32768.0)


def _db_to_sample(db: float) -> int:
    return int(10.0 ** (db / 20.0) * 32768.0)


def _end_level_db(path: str, ms: int = 10) -> float:
    """Peak dBFS of the last `ms`."""
    params, a = _read_wav16(path)
    if not a:
        return -99.0
    ch = params.nchannels
    k = min(len(a) // ch, max(1, int(params.framerate * ms / 1000)))
    return _peak_db(a[len(a) - k * ch:])


def _warn_if_truncated(path: str, take: int) -> None:
    """Warn when a take was still sounding when the recording stopped."""
    try:
        end_db = _end_level_db(path)
    except Exception:
        return
    if end_db > TRUNCATION_WARN_DB:
        log(f"  WARNING: take {take} ends at {end_db:.1f} dBFS -- still sounding "
            f"when the recording stopped. Raise IDLE_TAIL (currently "
            f"{IDLE_TAIL}s) or the record length.")


def _trim_wavs(files: list[str]) -> None:
    """Best-effort silence trim (see TRIM_*). 16-bit only."""
    for f in files:
        try:
            _trim_one(f)
        except Exception as e:
            log(f"  (trim skipped for {os.path.basename(f)}: {e})")


def _trim_one(path: str) -> None:
    params, a = _read_wav16(path)
    if a is None:
        log(f"  (trim skipped for {os.path.basename(path)}: "
            f"{params.sampwidth * 8}-bit, only 16-bit is handled)")
        return
    ch, sr = params.nchannels, params.framerate
    n = len(a) // ch
    if n == 0:
        return

    lead_thresh = _db_to_sample(TRIM_LEAD_DB)
    tail_thresh = _db_to_sample(TRIM_TAIL_DB)
    first = 0
    while first < n and max(abs(a[first * ch + c]) for c in range(ch)) < lead_thresh:
        first += 1
    if first >= n:                      # all silent
        return
    last = n - 1
    while last > first and max(abs(a[last * ch + c]) for c in range(ch)) < tail_thresh:
        last -= 1

    first = max(0, first - int(sr * TRIM_LEAD_PREROLL_MS / 1000))
    last = min(n - 1, last + int(sr * TRIM_TAIL_HOLD_MS / 1000))
    sliced = a[first * ch:(last + 1) * ch]

    # Ends in audible signal: fade out rather than click.
    ends_hot = max(abs(sliced[len(sliced) - ch + c]) for c in range(ch)) >= tail_thresh
    if first == 0 and last == n - 1 and not ends_hot:
        return
    if ends_hot:
        k = min(len(sliced) // ch, max(1, int(sr * TRIM_FADE_MS / 1000)))
        base = len(sliced) - k * ch
        for i in range(k):
            gain = 1.0 - (i + 1) / k
            for c in range(ch):
                sliced[base + i * ch + c] = int(sliced[base + i * ch + c] * gain)

    with wave.open(path, "wb") as w:
        w.setparams(params)
        w.writeframes(sliced.tobytes())


# ---------------------------------------------------------------------------
# UI  (CLI args only with --no-gui)
# ---------------------------------------------------------------------------

def prompt_options(tgt: Target, args) -> RunOptions:
    if args.no_gui:
        rec_len = args.record_length
        if tgt.has_infinite_loop and rec_len is None:
            raise SystemExit(
                "Target has an infinitely-looping source; pass --record-length "
                "SECONDS"
            )
        xfade = max(0.0, args.xfade) if tgt.has_infinite_loop else 0.0
        if xfade > max_xfade(rec_len or 0.0):
            raise SystemExit(
                f"--xfade {xfade:g}s is too long for a {rec_len:g}s record "
                f"length (max {max_xfade(rec_len):g}s)")
        return RunOptions(args.variations, rec_len, args.dry_run,
                          args.comp_makeup, args.loop_mode, xfade)

    import tkinter as tk
    from tkinter import ttk

    result: dict = {}
    root = tk.Toplevel(_TK_ROOT)
    root.title("Bounce Layers")
    root.resizable(False, False)

    frm = ttk.Frame(root, padding=16)
    frm.grid()
    ttk.Label(frm, text=f"Target:  {tgt.name}  ({tgt.type})").grid(
        column=0, row=0, columnspan=2, sticky="w", pady=(0, 8))

    ttk.Label(frm, text="Variations:").grid(column=0, row=1, sticky="w")
    var_n = tk.StringVar(value=str(args.variations))
    ttk.Entry(frm, textvariable=var_n, width=8).grid(column=1, row=1, sticky="w")

    rec_var = tk.StringVar(value=str(args.record_length or 3.0))
    if tgt.has_infinite_loop:
        ttk.Label(frm, text="Record length (s):\n(infinite-loop cap)").grid(
            column=0, row=2, sticky="w")
        ttk.Entry(frm, textvariable=rec_var, width=8).grid(
            column=1, row=2, sticky="w")

    loop_mode = tk.StringVar(value=args.loop_mode)
    xfade_on = tk.BooleanVar(value=args.xfade > 0)
    xfade_var = tk.StringVar(value=f"{args.xfade if args.xfade > 0 else DEFAULT_XFADE:g}")
    xfade_hint = tk.StringVar()
    if tgt.has_infinite_loop:
        lf = ttk.LabelFrame(frm, text="Bounced loop", padding=(8, 4))
        lf.grid(column=0, row=3, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Radiobutton(lf, text="Container loops (takes play through, Continuous)",
                        variable=loop_mode, value="container").grid(
                            column=0, row=0, columnspan=3, sticky="w")
        ttk.Radiobutton(lf, text="Sources loop (each take loops on its own)",
                        variable=loop_mode, value="source").grid(
                            column=0, row=1, columnspan=3, sticky="w")
        ttk.Checkbutton(lf, text="Crossfade (s):", variable=xfade_on).grid(
            column=0, row=2, sticky="w", pady=(4, 0))
        xf_entry = ttk.Entry(lf, textvariable=xfade_var, width=8)
        xf_entry.grid(column=1, row=2, sticky="w", pady=(4, 0))
        ttk.Label(lf, textvariable=xfade_hint, foreground="#666").grid(
            column=2, row=2, sticky="w", padx=(6, 0), pady=(4, 0))

        def _refresh(*_):
            xf_entry.configure(state="normal" if xfade_on.get() else "disabled")
            try:
                xfade_hint.set(f"max {max_xfade(float(rec_var.get())):g}s")
            except ValueError:
                xfade_hint.set("")
        for v in (rec_var, xfade_on):
            v.trace_add("write", _refresh)
        _refresh()

    dry = tk.BooleanVar(value=args.dry_run)
    ttk.Checkbutton(frm, text="Test Run (don't collect originals)", variable=dry).grid(
        column=0, row=4, columnspan=2, sticky="w", pady=(8, 0))

    # Only offered when there's inherited gain.
    comp = _compensation(tgt)
    makeup = tk.BooleanVar(value=args.comp_makeup)
    if VOLUME_COMPENSATION != "off" and abs(comp) > 1e-6:
        ttk.Checkbutton(
            frm,
            text=(f"Post-bounce gain compensation "
                  f"({comp:+.2f} dB)"),
            variable=makeup,
        ).grid(column=0, row=5, columnspan=2, sticky="w", pady=(4, 0))

    if tgt.rerouting_descendants:
        names = "\n".join(f"  • {d['name']}" for d in tgt.rerouting_descendants[:6])
        more = ("\n  …" if len(tgt.rerouting_descendants) > 6 else "")
        warn = tk.Label(
            frm, justify="left", fg="#b00",
            text=(f"⚠ {len(tgt.rerouting_descendants)} descendant(s) override their "
                  f"Output Bus and\nwon't be captured (they route elsewhere):\n"
                  f"{names}{more}"))
        warn.grid(column=0, row=6, columnspan=2, sticky="w", pady=(8, 0))

    if NEUTRALIZE_POSITIONING and tgt.positioning_descendants:
        names = "\n".join(f"  • {d['name']}"
                          for d in tgt.positioning_descendants[:6])
        more = ("\n  …" if len(tgt.positioning_descendants) > 6 else "")
        pos_warn = tk.Label(
            frm, justify="left", fg="#b00",
            text=(f"⚠ {len(tgt.positioning_descendants)} descendant(s) override "
                  f"their own Positioning,\nso their attenuation/spatialization IS "
                  f"baked into the bounce:\n{names}{more}"))
        pos_warn.grid(column=0, row=7, columnspan=2, sticky="w", pady=(8, 0))

    def ok():
        try:
            variations = max(1, int(var_n.get()))
            rec_len = float(rec_var.get()) if tgt.has_infinite_loop else None
            xfade = (float(xfade_var.get())
                     if tgt.has_infinite_loop and xfade_on.get() else 0.0)
        except ValueError:
            showerror("Bounce Layers", "Variations, record length and crossfade "
                      "must be numbers.", parent=root)
            return
        if rec_len is not None and rec_len <= 0:
            showerror("Bounce Layers", "Record length must be above 0.",
                      parent=root)
            return
        if xfade < 0 or (rec_len is not None and xfade > max_xfade(rec_len)):
            showerror("Bounce Layers",
                      f"A {xfade:g}s crossfade doesn't fit a {rec_len:g}s loop: "
                      f"it overlaps both ends of each take, so it can be at most "
                      f"half the record length ({max_xfade(rec_len):g}s).",
                      parent=root)
            return
        result["variations"] = variations
        result["record_length"] = rec_len
        result["loop_mode"] = loop_mode.get()
        result["xfade"] = xfade
        result["dry_run"] = dry.get()
        result["comp_as_makeup"] = makeup.get()
        root.destroy()

    def cancel():
        # Empty result -> SystemExit below (Tk swallows raises in callbacks).
        root.destroy()

    btns = ttk.Frame(frm)
    btns.grid(column=0, row=8, columnspan=2, sticky="ew", pady=(12, 0))
    ttk.Button(btns, text="?", width=3,
               command=lambda: _show_help(root, tgt)).grid(
                   column=0, row=0, sticky="w")
    ttk.Frame(btns).grid(column=1, row=0)          # spacer
    btns.columnconfigure(1, weight=1)
    ttk.Button(btns, text="Bounce", command=ok).grid(column=2, row=0, padx=4)
    ttk.Button(btns, text="Cancel", command=cancel).grid(column=3, row=0, padx=4)
    root.bind("<Return>", lambda e: ok())
    root.protocol("WM_DELETE_WINDOW", cancel)
    # A dialog hidden behind Wwise leaves the process (and the command) stuck.
    root.attributes("-topmost", True)
    root.lift()
    root.focus_force()
    root.after(600, lambda: root.attributes("-topmost", False))
    _TK_ROOT.wait_window(root)

    if not result:
        raise SystemExit("Cancelled.")
    return RunOptions(result["variations"], result["record_length"],
                      result["dry_run"], result.get("comp_as_makeup", False),
                      result.get("loop_mode", DEFAULT_LOOP_MODE),
                      result.get("xfade", 0.0))


# ---------------------------------------------------------------------------
# Help window ("?" button)
# ---------------------------------------------------------------------------

def _show_help(parent, tgt: Target) -> None:
    import tkinter as tk
    from tkinter import ttk

    win = tk.Toplevel(parent)
    win.title("Bounce Layers — How it works")
    win.transient(parent)
    win.resizable(True, True)

    frm = ttk.Frame(win, padding=12)
    frm.grid(sticky="nsew")
    win.rowconfigure(0, weight=1)
    win.columnconfigure(0, weight=1)
    frm.rowconfigure(0, weight=1)
    frm.columnconfigure(0, weight=1)

    txt = tk.Text(frm, wrap="word", width=76, height=30,
                  padx=10, pady=8, relief="flat")
    sb = ttk.Scrollbar(frm, orient="vertical", command=txt.yview)
    txt.configure(yscrollcommand=sb.set)
    txt.grid(column=0, row=0, sticky="nsew")
    sb.grid(column=1, row=0, sticky="ns")

    txt.tag_configure("h1", font=("Segoe UI", 12, "bold"), spacing3=6,
                      spacing1=10)
    txt.tag_configure("h2", font=("Segoe UI", 10, "bold"), spacing3=3,
                      spacing1=8)
    txt.tag_configure("body", font=("Segoe UI", 9), spacing3=3)
    txt.tag_configure("bul", font=("Segoe UI", 9), lmargin1=16, lmargin2=30,
                      spacing3=3)

    def h1(s): txt.insert("end", s + "\n", "h1")
    def h2(s): txt.insert("end", s + "\n", "h2")
    def p(s):  txt.insert("end", s + "\n", "body")
    def b(s):  txt.insert("end", "•  " + s + "\n", "bul")

    h1("Bounce Layers")
    p("Flatten a multi-layered sound (e.g. a Blend of Random containers) into "
      "a single container of N variations. "
      "The tool captures the container's LIVE "
      "output through the Wwise Recorder, re-imports the takes, and disables the "
      "originals.")

    h2("What it does, step by step")
    b("Temporarily reroutes the target's Output Bus to a dedicated capture bus "
      "(\"" + CAPTURE_BUS_NAME + "\"), so "
      "the layers are summed protected from adjustments in the mix structure.")
    b("Temporarily overrides the target's Positioning and flattens it "
      "(attenuation and 3D spatialization off) so the bounce is captured dry, "
      "then restores it exactly. The Attenuation ShareSet itself is never "
      "changed. Descendants that override their OWN positioning are left alone, "
      "so their attenuation does get baked in — the dialog warns when there "
      "are any.")
    b("Transport triggers the target N times.")
    b(f"Imports the takes into a new Random container \"<Name>{COMP_SUFFIX}\" "
      f"under the target (takes named \"<Name>{COMP_SUFFIX}_01\", _02, …). "
      f"A single variation skips the container: the take is imported as a Sound "
      f"named \"<Name>{COMP_SUFFIX}\" directly under the target.")
    b(f"Groups the original source layers into a disabled \"{PRECOMP_NAME}\" "
      f"container inside the target. ")
    b("Restores the target's routing and volume")

    h2("User Inputs:")
    h2("Variations")
    b("How many takes to record. Each play samples the existing Random/Blend "
      "logic, so repeats are possible.")
    h2("Record length (shown only for infinite loops)")
    b("Set a fixed duration per take, so the bounce can loop infinitely like "
      "the source. "
      "This option is not shown when bouncing one-shots and finite loops.")
    h2("Bounced loop (shown only for infinite loops)")
    b(f"Container loops: the \"<Name>{COMP_SUFFIX}\" Random container is set to "
      "Continuous and loops infinitely, picking a new take each time; the takes "
      "themselves don't loop. The crossfade becomes an Xfade (amp) transition "
      "between takes.")
    b("Sources loop: each take loops on its own and the container stays in "
      "Step mode. The crossfade becomes the source's loop crossfade, with the "
      "loop points set half a crossfade in from each end of the take.")
    b("A single variation has no container, so it always loops the take.")
    b("The crossfade overlaps both ends of a take, so it can be at most half the "
      "record length. If silence trimming leaves a take shorter than that, the "
      "crossfade is shortened to fit and the log says so.")
    h2("Test Run")
    b("Capture and import the takes but skip the collection of the original containers. Recommended "
      "for a test pass, so you can audition the result before committing.")
    h2("Gain Compensation")
    b("Gain adjustments inherited from the container hierarchy cannot be avoided. "
      "Without compensation, the bounce would become louder or quieter than the source it is intending to mirror. "
      "By default, compensation is applied PRE-bounce (temporarily boosting the "
      "target's Voice Volume during capture); however, this can clip if the source "
      "files are already loud/maximized. Enable this option to skip the "
      "pre-bounce boost and instead add Make-Up Gain to the "
      f"\"<Name>{COMP_SUFFIX}\" container POST-bounce. This option is only shown when the target "
      "actually inherits gain modification.")

    if tgt.rerouting_descendants:
        h2("Output-bus override warning")
        b("One or more descendants override their own Output Bus, so they route "
          "elsewhere and WON'T be captured in the bounce. Clear those overrides "
          "first if you want them included.")

    txt.configure(state="disabled")
    ttk.Button(frm, text="Close", command=win.destroy).grid(
        column=0, row=1, columnspan=2, pady=(10, 0))
    win.bind("<Escape>", lambda e: win.destroy())
    win.lift()
    win.focus_force()
    win.grab_set()


# ---------------------------------------------------------------------------
# Single-instance guard
# ---------------------------------------------------------------------------
# A Windows named mutex: released by the OS when the process dies, so a killed
# run leaves no stale lock.

_SINGLE_INSTANCE_MUTEX = "BounceLayers_SingleInstance_v1"


def _acquire_single_instance():
    """Handle if we're the only instance, None if another holds the lock. Fails
    open (truthy) off Windows or on error."""
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [
            wintypes.LPCVOID, wintypes.BOOL, wintypes.LPCWSTR]
        ERROR_ALREADY_EXISTS = 183
        handle = kernel32.CreateMutexW(None, False, _SINGLE_INSTANCE_MUTEX)
        if not handle:
            return True
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return None
        return handle                       # held for the process lifetime
    except Exception:
        return True


def _notify_already_running(no_gui: bool) -> None:
    msg = ("Bounce Layers is already running.\n\n"
           "Finish or close that run first. If nothing is visibly open, a "
           "previous run may be stuck behind the Wwise window or orphaned — "
           "look for a 'Bounce Layers' dialog (Alt+Tab), or end any stray "
           "python.exe / pythonw.exe in Task Manager.")
    log("Another instance already holds the single-instance lock; aborting.")
    if no_gui:
        return
    try:
        from tkinter import messagebox
        _TK_ROOT.attributes("-topmost", True)
        messagebox.showwarning("Bounce Layers — already running", msg)
        _TK_ROOT.attributes("-topmost", False)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="Bounce a multi-layer Wwise "
                                             "container into a baked Random container.")
    ap.add_argument("target", nargs="?", help="Target object GUID {id}. "
                    "If omitted, uses the current Wwise selection.")
    ap.add_argument("-n", "--variations", type=int, default=DEFAULT_VARIATIONS)
    ap.add_argument("--record-length", type=float, default=None,
                    help="Duration for loops (seconds).")
    ap.add_argument("--dry-run", action="store_true",
                    help="Capture + import but leave the originals in place.")
    ap.add_argument("--comp-makeup", action="store_true",
                    help="Apply gain compensation post-bounce "
                         "(default is pre-bounce).")
    ap.add_argument("--loop-mode", choices=["container", "source"],
                    default=DEFAULT_LOOP_MODE,
                    help="For infinite loops: loop the _COMP container or each "
                         "take.")
    ap.add_argument("--xfade", type=float, default=DEFAULT_XFADE,
                    help="Loop crossfade in seconds for infinite loops "
                         "(0 = off).")
    ap.add_argument("--no-gui", action="store_true",
                    help="Skip the tkinter prompt; use CLI args only.")
    ap.add_argument("--url", default=WAAPI_URL)
    args = ap.parse_args()

    lock = _acquire_single_instance()          # noqa: F841 (held, not used)
    if lock is None:
        _notify_already_running(args.no_gui)
        return 3

    try:
        with WaapiClient(url=args.url) as client:
            return _run(client, args)
    except CannotConnectToWaapiException:
        showerror('Error', 'Could not establish the WAAPI connection. '
                           'Is the Wwise Authoring Tool running?')
        return 2
    except RuntimeError as e:
        showerror('Error', f'{e}')
        return 1
    except Exception as e:
        import traceback
        showerror('Error', f'{e}\n\n{traceback.format_exc()}')
        return 1


def _run(client: WaapiClient, args) -> int:
    """Run the bounce; restore, end the undo group and delete scratch WAVs on
    every exit path."""
    rig = None
    tgt = None
    undo_open = False
    takes: list[str] = []
    rc = 0
    try:
        tgt = resolve_target(client, _clean_guid(args.target))
        log(f"Target: {tgt.name} ({tgt.type}); "
            f"{len(tgt.sources)} source layer(s); "
            f"infinite-loop={tgt.has_infinite_loop}")
        for d in tgt.looping_sources:
            if not d.get("_active"):
                kind = "disabled (excluded) -> ignored"
            elif d["_infinite"]:
                kind = "infinite + active -> needs record-length cap"
            else:
                kind = f"finite ({d['_loop_count']}x) -> plays out"
            log(f"    looping: {d['name']} ({d['type']}) [{kind}]")
        if tgt.rerouting_descendants:
            log("WARNING: these descendants override their Output Bus and will "
                "not be captured. Disable Output Bus Override to include them:")
            for d in tgt.rerouting_descendants:
                bus = (d.get("@OutputBus") or {}).get("name", "?")
                log(f"    - {d['name']} ({d['type']}) -> {bus}")
        if NEUTRALIZE_POSITIONING and tgt.positioning_descendants:
            log("WARNING: these descendants override their own Positioning and "
                "keep their attenuation/spatialization in the bounce. Clear those "
                "overrides to capture them flat:")
            for d in tgt.positioning_descendants:
                att = (d.get("@Attenuation") or {}).get("name", "none")
                log(f"    - {d['name']} ({d['type']}) -> attenuation {att}")

        if VOLUME_COMPENSATION != "off" and abs(tgt.hierarchy_gain) > 1e-6:
            log(f"Hierarchy voice gain (Volume+Make-Up over target+ancestors): "
                f"{tgt.hierarchy_gain:+.2f} dB -> compensating {_compensation(tgt):+.2f} "
                f"dB ({VOLUME_COMPENSATION})")

        opts = prompt_options(tgt, args)
        log(f"Options: variations={opts.variations}, "
            f"record_length={opts.record_length}, dry_run={opts.dry_run}, "
            f"comp_as_makeup={opts.comp_as_makeup}, "
            f"loop_mode={opts.loop_mode}, xfade={opts.xfade}")

        client.call("ak.wwise.core.undo.beginGroup", {})
        undo_open = True
        rig = build_capture_rig(client, tgt)
        apply_positioning_neutralization(client, tgt)
        apply_pre_bounce_compensation(client, tgt, opts)
        takes = capture_takes(client, tgt, rig, opts)
        if not takes:
            raise SystemExit("No takes were captured; aborting before import.")
        _trim_wavs(takes)
        comp_id = import_takes(client, tgt, takes)
        apply_post_import_compensation(client, comp_id, tgt, opts)
        apply_loop_settings(client, comp_id, tgt, opts, takes)

        if opts.dry_run:
            log("Dry run: leaving original sources in place.")
        else:
            disable_sources(client, tgt)
    except SystemExit as e:
        log(f"Stopped: {e}")
        rc = 1
    except Exception as e:
        log(f"ERROR: {e}")
        rc = 1
    finally:
        _safe_teardown(client, tgt, rig)
        for f in takes:
            try:
                os.remove(f)
            except OSError:
                pass
        _end_undo(client, undo_open)
        log("Done." if rc == 0 else "Aborted.")
    return rc


def _end_undo(client, undo_open: bool) -> None:
    if not undo_open:
        return
    try:
        client.call("ak.wwise.core.undo.endGroup",
                    {"displayName": "Bounce Layers"})
    except Exception as e:
        log(f"WARNING: could not end undo group: {e}")


def _safe_teardown(client, tgt, rig) -> None:
    if tgt is not None:
        try:
            teardown(client, tgt, rig)
        except Exception as e:
            log(f"WARNING during teardown: {e}")


def _clean_guid(s: str | None) -> str | None:
    """{GUID} or path, or None (use the selection) when blank or an unsubstituted
    ${...} token."""
    if not s:
        return None
    s = s.strip().strip('"')
    if not s or "${" in s:
        return None
    if re.fullmatch(r"[0-9A-Fa-f\-]{36}", s):
        return "{" + s + "}"
    return s


# Entry point (imports already aborted at the top).
_code = main()
try:
    _TK_ROOT.destroy()
except Exception:
    pass
try:
    sys.stdout.flush()
    sys.stderr.flush()
except Exception:
    pass
# Hard-exit: a lingering background thread would keep the process alive, and
# Wwise waits for it to exit (redirectOutputs).
os._exit(_code)
