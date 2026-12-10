'''
 * Name: Remove Sounds from Selected Containers
 * Author: Jesse Rope
 * Wwise: 2025.1.8
 * Script Version: 1.0
 * About:
    # Removes all sound sources from selected objects and their descendents. Useful for copying around hierarchy for templates.
 * Changelog:
    # Initial Release
 * To Do:
    # I've had occasional weirdness with renaming. That's probably not the most robust setup.
'''


if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import sys
import tkinter
from tkinter.messagebox import showinfo, showerror, askyesno

from waapi import WaapiClient, CannotConnectToWaapiException
from jrope_helpers import name_from_guid, selected_guids, undo_begin, undo_cancel, undo_end

tk = tkinter.Tk()
tk.withdraw()

def get_sound_objects(client, container_id):
    result = client.call(
        "ak.wwise.core.object.get",
        {"waql": f'from object "{container_id}" select descendants where type = "Sound"'},
        options={"return": ["id", "name"]}
    )
    return result.get("return", [])


try:
    target_guids = selected_guids()

    if len(target_guids) == 0:
        showinfo('Info', 'No objects were selected')
        exit(0)

    with WaapiClient() as client:

        # --- 1. Collect the Sound descendants across ALL selected containers ---
        sound_objects = []
        seen_ids = set()
        for container_id in target_guids:
            if name_from_guid(client, container_id) is None:
                raise RuntimeError(f'Could not find object with ID: {container_id}')
            for obj in get_sound_objects(client, container_id):
                # De-dupe in case selected containers nest inside one another.
                if obj['id'] not in seen_ids:
                    seen_ids.add(obj['id'])
                    sound_objects.append(obj)

        if not sound_objects:
            showinfo('Info', 'No Sound objects were found under the selection.')
            exit(0)

        # --- 2. Confirm before this destructive, non-trivial delete -----------
        if not askyesno(
            'Remove Sounds?',
            f'This will permanently delete {len(sound_objects)} Sound object(s) '
            f'from the selection.\n\nContinue?'
        ):
            exit(0)

        # --- 3. Delete, best-effort, inside a single undo group ---------------
        deleted = 0
        failed = []
        undo_begin(client)
        try:
            for obj in sound_objects:
                try:
                    client.call("ak.wwise.core.object.delete", {"object": obj["id"]})
                    deleted += 1
                except Exception as item_error:
                    failed.append(f'{obj.get("name", obj["id"])}: {item_error}')

            if deleted == 0:
                undo_cancel(client)
            else:
                undo_end(client, 'Remove Sound Objects')
        except Exception:
            undo_cancel(client)
            raise

        # --- 4. Report --------------------------------------------------------
        msg = f'Removed {deleted} Sound object(s).'
        if failed:
            msg += '\n\nFailed to remove:\n' + '\n'.join(f'  • {f}' for f in failed)
        #showinfo('Done!', msg)

except CannotConnectToWaapiException:
    showerror('Error', 'Could not establish the WAAPI connection. Is the Wwise Authoring Tool running?')
except RuntimeError as e:
    showerror('Error', f'{e}')
except Exception as e:
    import traceback
    showerror('Error', f'{e}\n\n{traceback.format_exc()}')
finally:
    tk.destroy()
