'''
 * Name: Create Random Containers from Selected Sounds
 * Author: Jesse Rope
 * AI: Claude Sonnet 4.6
 * Wwise: 2025.1.8
 * Script Version: 1.1
 * About:
    # For selected objects, parent in new random container according to base name.
    # The variant number can end the name (Hit_01) or be followed by a suffix
    # (Hit_01_JROPE); the container keeps the suffix (Hit_JROPE).
 * Changelog:
    # 1.0 - Initial Release
    # 1.1 - Variant numbers followed by a suffix are recognised.
 * To Do:
    # 
'''


if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import tkinter
from tkinter.messagebox import showinfo, showerror
from waapi import WaapiClient, CannotConnectToWaapiException
from jrope_helpers import undo_begin, undo_cancel, undo_end

import re
from collections import defaultdict

tk = tkinter.Tk()
tk.withdraw()

# ---------------------------------------------------------------------------
# Functions
# ---------------------------------------------------------------------------

# A trailing variant number, with or without a separator before it.
TRAILING_NUMBER = re.compile(r'[\s_-]?\d+$')
# The last number in the name, between separators and followed by a suffix
# with no digits in it: 'Impact_01_JROPE'.
NUMBER_BEFORE_SUFFIX = re.compile(r'^(?P<base>.*)[\s_-]\d+(?P<suffix>[\s_-][^\d]*)$')


def strip_numeric_suffix(name: str) -> str:
    """
    Remove the variant number from a sound name, along with its separator
    character (underscore, hyphen, or space). Text after the number is kept.

    Examples
    --------
    'Transform_Hit_001'      -> 'Transform_Hit'
    'Tether Obj Spawn-002'   -> 'Tether Obj Spawn'
    'Strand Loop1'           -> 'Strand Loop'
    'Glass_Impact_01_JROPE'  -> 'Glass_Impact_JROPE'
    'AOE Loop'               -> 'AOE Loop'   (no number, returned unchanged)
    """
    if TRAILING_NUMBER.search(name):
        return TRAILING_NUMBER.sub('', name).strip()
    match = NUMBER_BEFORE_SUFFIX.match(name)
    if match:
        return (match['base'] + match['suffix']).strip()
    return name.strip()


def group_sounds_by_base_name(sound_objects: list) -> dict:
    """
    Given a list of Wwise object dicts (each with 'id', 'name', 'path'),
    return a dict mapping each base name to the list of objects that share it.
    Sounds whose base name is unique (i.e. no variants) are excluded,
    because they don't need a container.
    """
    groups = defaultdict(list)

    for obj in sound_objects:
        base = strip_numeric_suffix(obj['name'])
        groups[base].append(obj)

    # Only keep groups with more than one member — a lone sound needs no container.
    return {base: members for base, members in groups.items() if len(members) > 1}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

try:
    with WaapiClient() as client:

        # --- 1. Get the currently selected objects ----------------------------
        selected_result = client.call("ak.wwise.ui.getSelectedObjects")
        selected_objects = selected_result.get('objects', [])

        if not selected_objects:
            raise RuntimeError('Nothing is selected. Please select one or more Sound SFX objects and run the script again.')

        # --- 2. Fetch full details for each selected object -------------------
        #
        # We need:
        #   'id'     - the GUID, used to move objects and set properties
        #   'name'   - the display name, used to compute the base group name
        #   'path'   - the full Wwise path, so we know which parent to create
        #              the new container under
        #   'type'   - so we can warn if the user accidentally selected a
        #              non-Sound object
        #
        get_args = {
            "from": {
                "id": [obj['id'] for obj in selected_objects]
            }
        }
        options = {
            "return": ['id', 'name', 'path', 'type']
        }
        details_result = client.call("ak.wwise.core.object.get", get_args, options=options)
        all_objects = details_result.get('return', [])

        # Filter to Sound objects only and warn about anything else.
        sounds = [obj for obj in all_objects if obj['type'] == 'Sound']
        skipped = [obj for obj in all_objects if obj['type'] != 'Sound']

        if skipped:
            skipped_names = ', '.join(obj['name'] for obj in skipped)
            print(f'Warning: skipping {len(skipped)} non-Sound object(s): {skipped_names}')

        if not sounds:
            raise RuntimeError('No Sound SFX objects found in the selection.')

        # --- 3. Group sounds by their base name -------------------------------
        groups = group_sounds_by_base_name(sounds)

        if not groups:
            raise RuntimeError(
                'No groups of two or more sounds share a common base name. '
                'Nothing to do.'
            )

        # --- 4. Determine the parent path for each group ----------------------
        #
        # All members of a group should live under the same parent already
        # (they were in the same container or hierarchy level before).
        # We derive the parent by stripping the last segment from the path
        # of the first member in each group.
        #
        # e.g.  '\Actor-Mixer Hierarchy\Default Work Unit\MyFolder\Hit_001'
        #        -> '\Actor-Mixer Hierarchy\Default Work Unit\MyFolder'
        #
        def get_parent_path(wwise_path: str) -> str:
            return wwise_path.rsplit('\\', 1)[0]

        # --- 5. Create one Random Container per group and move sounds into it -
        created_containers = []
        failed = []

        undo_begin(client)
        try:
            for base_name, members in groups.items():
                try:
                    parent_path = get_parent_path(members[0]['path'])

                    # Create the Random Container under the shared parent.
                    create_args = {
                        "parent": parent_path,
                        "type": "RandomSequenceContainer",
                        "name": base_name,
                        "onNameConflict": "rename"   # 'rename' auto-appends a number
                                                      # if the name already exists,
                                                      # so we never silently overwrite.
                    }
                    create_result = client.call("ak.wwise.core.object.create", create_args)
                    new_container_id = create_result['id']

                    # Move each member sound into the new container.
                    for sound in members:
                        move_args = {
                            "object":      sound['id'],
                            "parent":      new_container_id,
                            "onNameConflict": "rename"
                        }
                        client.call("ak.wwise.core.object.move", move_args)

                    # Capture the name Wwise actually used (may be renamed on conflict).
                    created_containers.append(create_result.get('name', base_name))
                except Exception as item_error:
                    failed.append(f'{base_name}  ->  {item_error}')

            if not created_containers:
                # Nothing succeeded -- don't leave an empty undo step behind.
                undo_cancel(client)
            else:
                undo_end(client, 'Create Random Containers')
        except Exception:
            undo_cancel(client)
            raise

        # --- 6. Report results ------------------------------------------------
        if not created_containers:
            raise RuntimeError(
                'No Random Containers were created.\n\n'
                + '\n'.join(failed)
            )

        summary = '\n'.join(f'  • {name}' for name in created_containers)
        message = f'Created {len(created_containers)} Random Container(s):\n\n{summary}'
        if failed:
            message += '\n\nSkipped:\n' + '\n'.join(f'  • {f}' for f in failed)
        # showinfo('Done!', message)

except CannotConnectToWaapiException:
    showerror('Error', 'Could not establish the WAAPI connection. Is the Wwise Authoring Tool running?')
except RuntimeError as e:
    showerror('Error', f'{e}')
except Exception as e:
    import traceback
    showerror('Error', f'{e}\n\n{traceback.format_exc()}')
finally:
    tk.destroy()