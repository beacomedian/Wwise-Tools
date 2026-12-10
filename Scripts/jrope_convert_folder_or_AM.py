'''
 * Name: Convert Folder or AM
 * Author: Jesse Rope
 * AI: Claude Sonnet 4.6
 * Wwise: 2025.1.8
 * Script Version: 1
 * About:
    # From selected Folder or Actor Mixer, convert to the other type.
 * Changelog:
    # 1.0 - Initial Release
 * To Do:
    # Would like to throw a warning when converting a container that has properties that would be lost.
        # Claude was not succeeding in figuring out a way to find non-default property information on the target
    # Probably could use this to convert to all kinds of containers, and paste properties over?
'''

if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import tkinter
from tkinter.messagebox import showinfo, showerror, askyesno
from waapi import WaapiClient, CannotConnectToWaapiException
from jrope_helpers import undo_begin, undo_cancel, undo_end

tk = tkinter.Tk()
tk.withdraw()

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

FOLDER      = 'Folder'
ACTOR_MIXER = 'ActorMixer'

CONVERT_TO = {
    FOLDER:      ACTOR_MIXER,
    ACTOR_MIXER: FOLDER,
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

try:
    with WaapiClient() as client:

        # --- 1. Get the currently selected object ----------------------------
        selected_result = client.call("ak.wwise.ui.getSelectedObjects")
        selected_objects = selected_result.get('objects', [])

        if len(selected_objects) != 1:
            raise RuntimeError(
                'Please select exactly one Folder or ActorMixer object '
                'and run the script again.'
            )

        source_id = selected_objects[0]['id']

        # --- 2. Fetch full details of the source object ----------------------
        #
        # We need:
        #   'id'     - GUID, used for all subsequent calls
        #   'name'   - will become the final name of the new target object
        #   'type'   - determines which type we are converting to
        #   'path'   - used to derive the parent path for object creation
        #
        source = client.call(
            "ak.wwise.core.object.get",
            {"from": {"id": [source_id]}},
            options={"return": ['id', 'name', 'type', 'path']}
        )['return'][0]

        source_name = source['name']
        source_type = source['type']
        source_path = source['path']

        if source_type not in CONVERT_TO:
            raise RuntimeError(
                f'Selected object "{source_name}" is of type "{source_type}". '
                f'This script only works on Folder or ActorMixer objects.'
            )

        target_type = CONVERT_TO[source_type]

        # Derive the parent path by stripping the last path segment.
        # e.g. '\Actor-Mixer Hierarchy\Default Work Unit\MyFolder\MyObject'
        #   -> '\Actor-Mixer Hierarchy\Default Work Unit\MyFolder'
        parent_path = source_path.rsplit('\\', 1)[0]

        undo_begin(client)
        try:
            # --- 3. Fetch the immediate children of the source object --------
            children = client.call(
                "ak.wwise.core.object.get",
                {
                    "from":      {"id": [source_id]},
                    "transform": [{"select": ["children"]}]
                },
                options={"return": ['id', 'name', 'type']}
            ).get('return', [])

            # --- 4. Create the new target object with a temporary name -------
            #
            # The source still exists at this point and owns the real name, so we
            # create the target under a placeholder name to avoid a collision.
            # The rename to the real name happens after the source is deleted.
            #
            temp_name     = f'__converting_{source_name}__'
            create_result = client.call("ak.wwise.core.object.create", {
                "parent":         parent_path,
                "type":           target_type,
                "name":           temp_name,
                "onNameConflict": "rename"
            })
            target_id = create_result['id']

            # --- 5. Move all children into the new target object -------------
            for child in children:
                client.call("ak.wwise.core.object.move", {
                    "object":         child['id'],
                    "parent":         target_id,
                    "onNameConflict": "rename"
                })

            # --- 6. Carry over settings via Wwise's Paste Properties --------
            # Copies only the overridden properties AND their references (Output
            # Bus, Attenuation, ...) as a unit, respecting the override flags --
            # so nothing is silently lost and no spurious overrides are added.
            client.call('ak.wwise.core.object.pasteProperties', {
                'source':  source_id,
                'targets': [target_id]
            })

            # --- 7. Delete the now-empty source, then restore the name ------
            client.call("ak.wwise.core.object.delete", {"object": source_id})
            client.call("ak.wwise.core.object.setName", {
                "object": target_id,
                "value":  source_name
            })

            undo_end(client, 'Convert Containers')
        except Exception:
            undo_cancel(client)
            raise

        # --- 8. Report results ----------------------------------------------
        showinfo(
            'Done!',
            f'Converted "{source_name}" from {source_type} to {target_type}.\n\n'
            f'Moved {len(children)} child object(s).'
        )

except CannotConnectToWaapiException:
    showerror('Error', 'Could not establish the WAAPI connection. Is the Wwise Authoring Tool running?')
except RuntimeError as e:
    showerror('Error', f'{e}')
except Exception as e:
    import traceback
    showerror('Error', f'{e}\n\n{traceback.format_exc()}')
finally:
    tk.destroy()