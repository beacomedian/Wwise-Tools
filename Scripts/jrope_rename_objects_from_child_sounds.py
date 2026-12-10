'''
 * Name: Rename Objects from Child Sounds
 * Author: Jesse Rope
 * AI: Claude Sonnet 4.6
 * Wwise: 2025.1.8
 * Script Version: 1
 * About:
    # From selected objects, rename any containing sounds according to those sounds' base names.
 * Changelog:
    # 1.0 - Initial Release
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

tk = tkinter.Tk()
tk.withdraw()

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def strip_numeric_suffix(name: str) -> str:
    """
    Remove a trailing variant number from a sound name, along with its
    separator character (underscore, hyphen, or space).

    Examples
    --------
    'Transform_Hit_001'      -> 'Transform_Hit'
    'Tether Obj Spawn-002'   -> 'Tether Obj Spawn'
    'Strand Loop1'           -> 'Strand Loop'
    'AOE Loop'               -> 'AOE Loop'   (no suffix, returned unchanged)
    """
    stripped = re.sub(r'[\s_-]?\d+$', '', name).strip()
    # A purely numeric name (e.g. '001') strips to empty; keep the original then.
    return stripped or name


def get_base_name_from_children(children: list) -> str | None:
    """
    Given a list of child object dicts, find the first Sound object and
    return its base name (suffix stripped). Returns None if no Sound children
    are found.
    """
    for child in children:
        if child['type'] == 'Sound':
            return strip_numeric_suffix(child['name'])
    return None


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

try:
    with WaapiClient() as client:

        # --- 1. Get the currently selected objects ----------------------------
        selected_result = client.call("ak.wwise.ui.getSelectedObjects")
        selected_objects = selected_result.get('objects', [])

        if not selected_objects:
            raise RuntimeError('Nothing is selected. Please select one or more container objects and run the script again.')

        # --- 2. For each selected object, fetch its immediate children --------
        #
        # We use a transform to 'select' children of each selected object.
        # Requesting 'type' lets us filter to Sound children only.
        # Requesting 'name' on the children gives us the raw name to strip.
        #
        get_args = {
            "from": {
                "id": [obj['id'] for obj in selected_objects]
            },
            "transform": [
                {"select": ["children"]}
            ]
        }

        # --- 3. Build a map of parent ID -> list of immediate child objects ---
        #
        # The WAAPI 'get' call with a 'children' transform returns each child
        # with a 'parent' field we use to re-associate them, so request it here.
        #
        options_with_parent = {
            "return": ['id', 'name', 'type', 'parent']
        }
        children_result = client.call("ak.wwise.core.object.get", get_args, options=options_with_parent)
        all_children = children_result.get('return', [])

        # Group children by their parent ID.
        from collections import defaultdict
        children_by_parent = defaultdict(list)
        for child in all_children:
            parent_id = child.get('parent', {}).get('id')
            if parent_id:
                children_by_parent[parent_id].append(child)

        # --- 4. Determine which selected objects qualify for renaming ---------
        #
        # A selected object qualifies only if it has at least one Sound object
        # as an immediate child. This lets us safely run the script on a broad
        # mixed selection without touching folders, buses, or other containers
        # that don't directly own sounds.
        #
        rename_count = 0
        skipped_count = 0
        failed = []

        undo_begin(client)
        try:
            for obj in selected_objects:
                obj_id = obj['id']
                children = children_by_parent.get(obj_id, [])

                base_name = get_base_name_from_children(children)

                if base_name is None:
                    # No Sound immediate children — skip silently.
                    skipped_count += 1
                    continue

                # --- 5. Rename the container ----------------------------------
                # setName has no onNameConflict, so a collision with a sibling
                # (or two objects deriving the same base name) raises. Handle
                # per-item so one collision doesn't abort the whole batch.
                try:
                    client.call("ak.wwise.core.object.setName", {
                        "object": obj_id,
                        "value":  base_name
                    })
                    rename_count += 1
                except Exception as item_error:
                    failed.append(f'{obj.get("name", obj_id)}  ->  {base_name}: {item_error}')

            if rename_count == 0:
                undo_cancel(client)
            else:
                undo_end(client, 'Rename Objects from Child Sounds')
        except Exception:
            undo_cancel(client)
            raise

        # --- 6. Report results ------------------------------------------------
        if rename_count == 0:
            raise RuntimeError(
                'None of the selected objects were renamed.\n\n'
                'They had no Sound children, or every rename failed:\n'
                + '\n'.join(failed)
            )

        msg = f'Renamed {rename_count} object(s).'
        if skipped_count > 0:
            msg += f'\n\nSkipped {skipped_count} object(s) with no immediate Sound children.'
        if failed:
            msg += '\n\nFailed to rename:\n' + '\n'.join(f'  • {f}' for f in failed)
        showinfo('Done!', msg)

except CannotConnectToWaapiException:
    showerror('Error', 'Could not establish the WAAPI connection. Is the Wwise Authoring Tool running?')
except RuntimeError as e:
    showerror('Error', f'{e}')
except Exception as e:
    import traceback
    showerror('Error', f'{e}\n\n{traceback.format_exc()}')
finally:
    tk.destroy()