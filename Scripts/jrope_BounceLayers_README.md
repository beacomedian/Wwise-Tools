# Bounce Layers

Flattens a multi-layer container (e.g. a Blend of Random containers) into one Random
container of N baked takes. It reroutes the target to a capture bus with a Wwise
Recorder, plays it N times, re-imports the takes, and disables the originals.

Requirements and install are in the [repo README](../README.md).

## One-time setup

With Wwise open, run:
```
python "<YourProject>\Scripts\jrope_BounceLayers_setup.py"
```
This creates the `BounceLayers_CaptureBus` Audio Bus and the `BounceLayers_Recorder`
ShareSet, and puts the Recorder on the bus. **Then save and restart Wwise**: a bus
made over WAAPI records nothing until the project reloads.

By hand instead: a Wwise Recorder ShareSet named `BounceLayers_Recorder`, and an
Audio Bus under Master Audio Bus named `BounceLayers_CaptureBus` with that ShareSet
as its only effect. Both are found by name, so they can live anywhere.

## Usage

Right-click a container → **JROPE ▸ Bounce Layers to Single Layer**. The dialog:

- **Variations**: number of takes.
- **Record length**: only for active infinite loops (a looping Sound, or a
  Random/Sequence container set to Continuous + Infinite), which never end on their
  own.
- **Bounced loop**: only for infinite loops.
  - *Container loops*: `_COMP` is set to Continuous + Infinite, takes don't loop.
    Crossfade = Xfade (amp) transition.
  - *Sources loop*: each take loops, `_COMP` stays in Step mode. Crossfade = the
    source loop crossfade, with loop points half a crossfade in from each end.
  - *Crossfade*: optional, at most half the record length. It's shortened to fit
    if trimming makes a take shorter. A single take always uses *Sources loop*.
- **Test Run**: import the takes but leave the originals in place.
- **Post-bounce gain compensation**: shown when the target inherits gain (see
  below).
- **?**: help window.

The log appears in the Wwise log. The whole run is one undo step.

Command line (no GUID = current selection):
```
python jrope_BounceLayers.py "{GUID}" -n 8 --dry-run
python jrope_BounceLayers.py --no-gui -n 6 --record-length 4 --loop-mode source --xfade 0.5
```
Other flags: `--comp-makeup`, `--url`.

## Result

- `<Name>_COMP` Random container under the target, holding `<Name>_COMP_01…NN`.
  A single take is imported as a Sound instead.
- The originals moved into a disabled `preComp` container inside the target
  (skipped in Test Run).

## Behaviour

- **Gain compensation.** Voice Volume + Make-Up Gain on the target and its
  ancestors is baked into the takes and applied again on playback. The tool cancels
  it. Set `VOLUME_COMPENSATION`:
  - `"pre"` (default): boost the target's Voice Volume during capture. This can
    clip.
  - `"post"`: set `_COMP` Voice Volume afterwards instead.
  - `"off"`: no compensation.

  The dialog checkbox (`--comp-makeup`) overrides this for one run and applies the
  compensation as Make-Up Gain on `_COMP`.
- **Positioning.** The target's attenuation and 3D spatialization are switched off
  during capture, then restored. Descendants that override positioning keep
  theirs, and the dialog warns about them.
- **Output bus overrides.** Descendants that override their Output Bus bypass the
  capture and are missing from the bounce. The dialog warns about them.
- **Trimming.** Leading and trailing silence is trimmed from each take (16-bit
  WAVs only).
- **Limits.** RTPC-driven blends bake at their current value. Takes sample the
  Random/Blend logic, so repeats can happen.

## Config (top of the script)

| Constant | Default | |
|---|---|---|
| `COMP_SUFFIX` | `"_COMP"` | Comp container and take name suffix |
| `PRECOMP_NAME` | `"preComp"` | Disabled container holding the originals |
| `DEFAULT_VARIATIONS` | `5` | Default variations |
| `DEFAULT_LOOP_MODE` | `"container"` | `"container"` or `"source"` |
| `DEFAULT_XFADE` | `0.5` | Loop crossfade in seconds (0 = off) |
| `VOLUME_COMPENSATION` | `"pre"` | `"pre"`, `"post"` or `"off"` |
| `NEUTRALIZE_POSITIONING` | `True` | Flatten positioning during capture |
| `CAPTURE_BUS_NAME` / `RECORDER_SHARESET_NAME` | see setup | Must match what you created |

## If it won't launch

Wwise waits for the script to exit before it will run the command again, so a stuck
process makes the menu item do nothing. A second launch is refused while one is
running. First look for a hidden **Bounce Layers** window (Alt+Tab) and close it.
Otherwise:
```powershell
Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
  Where-Object { $_.CommandLine -match 'jrope_BounceLayers' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
```
If WAAPI itself stops responding, quit Wwise fully (check Task Manager) and
relaunch.
