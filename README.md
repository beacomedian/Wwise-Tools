# Wwise Tools
Scripts, Plugins, and other misc tools for Audiokinetic Wwise.

The repo is laid out the way the tools install into a Wwise project: copy `Add-ons/` and
`Scripts/` into your project root and they're ready to use.

```
<YourWwiseProject>/
  Add-ons/Commands/jrope.json            right-click menu entries (JROPE submenu)
  Scripts/jrope_*.py                     the tools
  Scripts/jrope_helpers.py               shared helpers used by the tools
  Scripts/pre_soundbank_generation/      optional SoundBank-generation hook
```

## Requirements
- Wwise Authoring (built and tested on **2025.1.8**) with WAAPI enabled:
  *Project → User Preferences → Enable Wwise Authoring API* (default port 8080).
- `jrope_helpers.py` depends only on `waapi-client`, and its function names don't overlap the community `waapi_helpers` package, so both can live in the same `Scripts/` folder.
- Python 3 on `PATH` as `python`, plus the WAAPI client:
  ```
  python -m pip install waapi-client
  ```

## Install
1. Copy `Add-ons/` and `Scripts/` into your Wwise project root, merging with any existing folders.
2. Restart Wwise (or type `> Reload` in the Search box to reload command add-ons).
3. Right-click an object: the tools appear under **JROPE**, enabled only for the object
   types each one works on.

Scripts are read fresh on every run; only changes to `jrope.json` need a reload.

## Tools

### Containers & hierarchy
| Menu item | Script | What it does |
|---|---|---|
| Bounce Layers to Single Layer | `jrope_BounceLayers.py` | Records a multi-layer container through the Wwise Recorder and replaces it with a single Random container of N baked variations. Needs one-time setup: see [Scripts/jrope_BounceLayers_README.md](Scripts/jrope_BounceLayers_README.md). |
| Create Random Containers from Selected Sounds | `jrope_create_random_containers_from_sounds.py` | Parents the selected Sounds into new Random containers, grouped by base name. |
| Rename Selected Containers from Child Sounds | `jrope_rename_objects_from_child_sounds.py` | Renames each selected container after the base name of the Sounds inside it. |
| Convert Random <-> Blend Container | `jrope_convert_random_or_blend.py` | Converts each selected container to the other type, retaining children, overridden properties and references, and parent switch assignments. Blend Tracks and randomizers are not carried over. |
| Convert Folder <-> AM | `jrope_convert_folder_or_AM.py` | Converts the selected Virtual Folder or Actor-Mixer to the other type, retaining children. |
| Remove Sounds From Selected Structure & Children | `jrope_remove_sounds_from_selected_containers.py` | Deletes every Sound under the selection, leaving the container structure to reuse as a template. |
| Duplicate Selected Structure as Empty Template | `jrope_duplicate_structure_as_template.py` | Copies the selection to a destination you type or paste (path or GUID) with every Sound removed. Containers keep their properties, RTPCs, States and references; selected Work Units and Folders, and any Work Units nested in the copy, become virtual Folders, so no new `.wwu` files are created. One undo step; a failed run undoes itself. Music Tracks keep their sources. |
| Create Containers from Clipboard and Link to Matching Events | `jrope_bulk_create_containers_in_location_from_clipboard.py` | For each Event name on the clipboard, creates a Blend container under the selection and adds a Play action targeting it to the matching Event. |
| Compensate Gain for Loudness Normalization | `jrope_compensate_makeup_for_loudness_normalization.py` | Offsets Make-Up Gain or Voice Volume by the average normalization gain of the sources below, so enabling loudness normalization doesn't change the mix. Not idempotent: run it once. |

### Events
| Menu item | Script | What it does |
|---|---|---|
| Create Stop Event for Selected Event | `jrope_create_stop_event.py` | Creates a matching Stop Event, with a fade-out, for each selected Play Event. |
| Create Loop Events with Seek from Selected Item | `jrope_create_loop_event_with_seek_from_selected.py` | Creates a Play Event with a randomized Seek and a matching Stop Event with a fade-out, in `\Events\Default Work Unit`. |
| Create Events from Clipboard | `jrope_bulk_create_events_in_location_from_clipboard.py` | Creates one Event per clipboard line under the selected folder or Work Unit; asks whether to skip or number duplicates. |

### SoundBanks & Project
| Menu item | Script | What it does |
|---|---|---|
| List Unused Originals Files | `jrope_list_unused_originals.py` | Read-only report of files under `Originals` that nothing references, and references whose file is missing, grouped by folder. Writes to `Scripts/jrope_unused_originals_reports/`. To stop files being reported, paste their lines (with their `[folder]` line, or the folder line alone for a whole folder) into `unused_originals_whitelist.txt` in that folder; whitelisted files are listed separately and never moved. |
| Move Unused Originals From Report | `jrope_move_unused_originals.py` | Asks for a report from the tool above and moves every file still listed under UNUSED, plus its `.akd`, into `Originals\_unused\`, recreating the folder it came from, then removes any folders the move left empty. Delete a line from the report first to keep that file; files in the whitelist are always left in place, even if an older report lists them. Refuses a report from a different project, leaves alone any file the project has started using since the report was written, and adds `_1` rather than overwrite a name already in `_unused`. Logs what it did next to the reports. |

### SoundBank generation hook
`Scripts/pre_soundbank_generation/jrope_hide_akd.py` sets the Windows hidden attribute on every
`.akd` analysis file under the project's `Originals` folder. It's intended to run before soundbank
generation. Call it inside your own pre-soundbank generation script or add it to the pre-generation step in *Project Settings → SoundBanks*, for example:
```
python "$(WwiseProjectPath)\Scripts\pre_soundbank_generation\jrope_hide_akd.py"
```
