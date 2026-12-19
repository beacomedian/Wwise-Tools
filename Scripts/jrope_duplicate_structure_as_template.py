'''
 * Name: Duplicate Structure as Empty Template
 * Author: Jesse Rope
 * AI: Claude
 * Wwise: 2025.1.8
 * Script Version: 1.2
 * About:
    # Duplicates the selected structure to a destination of your choice with every Sound removed. By default
    # every Work Unit is recreated as a virtual Folder, so the template lives inside existing Work Units and
    # creates no new .wwu files to name and add to source control (see WORK_UNIT_MODE below).
    # Selected Folders and Work Units are rebuilt (name, notes, colour). Containers are deep WAAPI copies, so
    # they keep their properties, RTPCs, states and references. A container with a Work Unit somewhere inside
    # it is rebuilt one level at a time instead (new object + Paste Properties + notes, Switch assignments
    # restored), because copying it would copy the Work Unit too.
    #
    # Undo: in Folder mode the whole duplicate is one undo step. Creating or deleting a Work Unit clears
    # Wwise's undo history, so Work Unit mode can't be undone; it asks before it starts.
 * Changelog:
    # 1.0 - Initial Release
    # 1.1 - Work Units nested under containers are converted to Folders instead of aborting
    # 1.2 - One undo step for the whole duplicate (nested Work Units are no longer copied then deleted,
    #       which cleared the undo history). WORK_UNIT_MODE setting to copy Work Units as Work Units.
 * To Do:
    # Only Sound objects are stripped. Music Tracks keep their sources.
    # Rebuilt Sequence Containers (only those with a Work Unit inside) lose their playlist.
'''

if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import tkinter
from tkinter.messagebox import askyesno, showinfo, showerror

from waapi import WaapiClient, CannotConnectToWaapiException
from jrope_helpers import raise_window, selected_guids, undo_begin, undo_cancel, undo_end

# --- User config ---------------------------------------------------------------------------------------
# What each Work Unit in the selection becomes in the copy:
#   'folder'   - a virtual Folder with the same name (no new .wwu files). The duplicate is one undo step.
#   'workunit' - a new Work Unit, its name incremented to stay unique (Foo -> Foo_01). Wwise clears its
#                undo history whenever a Work Unit is created, so this can't be undone; it asks first.
WORK_UNIT_MODE = 'folder'
# ---------------------------------------------------------------------------------------------------------

# Objects that only group things. They are rebuilt as Folders rather than copied, because a deep copy
# of either would drag any nested Work Units along with it.
STRUCTURAL_TYPES = {'WorkUnit', 'Folder'}
STRIPPED_TYPE = 'Sound'
OBJECT_FIELDS = ['id', 'name', 'type', 'path', 'notes', '@Color', '@OverrideColor']

tk = tkinter.Tk()
tk.withdraw()
tk.attributes('-topmost', True)


def query(client, waql):
    result = client.call('ak.wwise.core.object.get', {'waql': waql}, options={'return': OBJECT_FIELDS})
    return (result or {}).get('return', [])


def get_info(client, guid_or_path):
    key = 'path' if guid_or_path.startswith('\\') else 'id'
    result = client.call('ak.wwise.core.object.get', {'from': {key: [guid_or_path]}},
                         options={'return': OBJECT_FIELDS})
    objects = (result or {}).get('return', [])
    return objects[0] if objects else None


def is_inside(path, ancestor_path):
    return path == ancestor_path or path.startswith(ancestor_path + '\\')


def drop_nested(selection):
    """A selected object inside another selected object is already covered by its ancestor's copy."""
    return [obj for obj in selection
            if not any(other is not obj and is_inside(obj['path'], other['path']) for other in selection)]


def ask_destination(initial_path):
    """Modal entry prefilled with a path. Returns the stripped text, or None on cancel."""
    window = tkinter.Toplevel(tk)
    window.title('Duplicate Structure as Template')
    window.resizable(True, False)
    result = {'value': None}

    tkinter.Label(window, justify='left', text=(
        'Destination path or GUID for the template copy.\n'
        'Must be a Work Unit or Folder if the selection contains Work Units or Folders.\n'
        'Tip: right-click an object in Wwise > Copy path(s) to clipboard.'
    )).pack(padx=10, pady=(10, 4), anchor='w')

    entry = tkinter.Entry(window, width=90)
    entry.insert(0, initial_path)
    entry.pack(padx=10, pady=4, fill='x')

    def accept(_event=None):
        result['value'] = entry.get().strip()
        window.destroy()

    buttons = tkinter.Frame(window)
    buttons.pack(padx=10, pady=(4, 10), anchor='e')
    tkinter.Button(buttons, text='Duplicate', width=10, command=accept).pack(side='left', padx=4)
    tkinter.Button(buttons, text='Cancel', width=10, command=window.destroy).pack(side='left')

    window.bind('<Return>', accept)
    window.bind('<Escape>', lambda _e: window.destroy())
    entry.focus_set()
    entry.select_range(0, 'end')
    raise_window(window)
    window.grab_set()
    tk.wait_window(window)
    return result['value'] or None


def create_folder_like(client, source, parent_id, object_type='Folder'):
    args = {'parent': parent_id, 'type': object_type, 'name': source['name'], 'onNameConflict': 'rename'}
    if source.get('notes'):
        args['notes'] = source['notes']
    folder = client.call('ak.wwise.core.object.create', args)
    for prop in ('OverrideColor', 'Color'):
        value = source.get(f'@{prop}')
        if value is None:
            continue
        try:
            client.call('ak.wwise.core.object.setProperty',
                        {'object': folder['id'], 'property': prop, 'value': value})
        except Exception:
            pass  # colour is cosmetic; not worth failing the whole duplicate over
    return folder


def contains_work_unit(client, source):
    return bool(query(client, f'from object "{source["id"]}" select descendants where type = "WorkUnit"'))


def replicate(client, source, parent_id, made, deep_copies):
    """Rebuilds `source` under `parent_id` and returns the new top object.
    Every object created goes in `made`; deep-copied roots also go in `deep_copies`."""
    if source['type'] in STRUCTURAL_TYPES:
        as_work_unit = source['type'] == 'WorkUnit' and WORK_UNIT_MODE == 'workunit'
        new = create_folder_like(client, source, parent_id, 'WorkUnit' if as_work_unit else 'Folder')
        made.append(new['id'])
        for child in query(client, f'from object "{source["id"]}" select children'):
            replicate(client, child, new['id'], made, deep_copies)
        return new

    if WORK_UNIT_MODE == 'folder' and contains_work_unit(client, source):
        return rebuild_container(client, source, parent_id, made, deep_copies)

    copy = client.call('ak.wwise.core.object.copy',
                       {'object': source['id'], 'parent': parent_id, 'onNameConflict': 'rename'})
    made.append(copy['id'])
    deep_copies.append(copy['id'])
    return copy


def rebuild_container(client, source, parent_id, made, deep_copies):
    """Copies one container without its children (a deep copy would bring a nested Work Unit along),
    then replicates the children into it. Sounds are left out rather than copied and stripped."""
    new = client.call('ak.wwise.core.object.create', {'parent': parent_id, 'type': source['type'],
                                                       'name': source['name'], 'onNameConflict': 'rename'})
    made.append(new['id'])
    client.call('ak.wwise.core.object.pasteProperties', {'source': source['id'], 'targets': [new['id']]})
    if source.get('notes'):
        client.call('ak.wwise.core.object.setNotes', {'object': new['id'], 'value': source['notes']})

    copies = {}
    for child in query(client, f'from object "{source["id"]}" select children'):
        if child['type'] != STRIPPED_TYPE:
            copies[child['id']] = replicate(client, child, new['id'], made, deep_copies)['id']

    if source['type'] == 'SwitchContainer':
        assignments = client.call('ak.wwise.core.switchContainer.getAssignments', {'id': source['id']}) or {}
        for assignment in assignments.get('return', []):
            if assignment['child'] in copies:
                client.call('ak.wwise.core.switchContainer.addAssignment',
                            {'child': copies[assignment['child']],
                             'stateOrSwitch': assignment['stateOrSwitch']})
    return new


def strip_sounds(client, roots):
    removed = 0
    for root in roots:
        for sound in query(client, f'from object "{root}" select descendants where type = "{STRIPPED_TYPE}"'):
            client.call('ak.wwise.core.object.delete', {'object': sound['id']})
            removed += 1
    return removed


try:
    target_guids = selected_guids()
    if not target_guids:
        showinfo('Info', 'No objects were selected')
        exit(0)

    with WaapiClient() as client:
        selection = []
        for guid in target_guids:
            obj = get_info(client, guid)
            if obj is None:
                raise RuntimeError(f'Could not find object with ID: {guid}')
            selection.append(obj)
        selection = drop_nested(selection)

        default_destination = selection[0]['path'].rsplit('\\', 1)[0]
        destination_input = ask_destination(default_destination)
        if destination_input is None:
            exit(0)

        destination = get_info(client, destination_input)
        if destination is None:
            raise RuntimeError(f'Destination not found: {destination_input}')
        for obj in selection:
            if is_inside(destination['path'], obj['path']):
                raise RuntimeError(f'Destination {destination["path"]} is inside the selection '
                                   f'({obj["path"]}); pick somewhere outside it.')

        creates_work_units = WORK_UNIT_MODE == 'workunit' and any(
            obj['type'] == 'WorkUnit' or contains_work_unit(client, obj) for obj in selection)
        if creates_work_units:
            raise_window(tk)
            if not askyesno('Duplicate Structure as Template',
                            'The selection contains Work Units, and WORK_UNIT_MODE is set to copy them as new '
                            'Work Units (names get an incrementing number).\n\n'
                            'Wwise clears its undo history when a Work Unit is created, so this duplicate '
                            "can't be undone. Continue?"):
                exit(0)

        created, made, deep_copies = [], [], []
        undo_begin(client)
        try:
            for obj in selection:
                created.append(replicate(client, obj, destination['id'], made, deep_copies))
            removed = strip_sounds(client, deep_copies)
        except Exception:
            if creates_work_units:
                # Undo can't reach past a Work Unit creation: delete what was built instead.
                for obj_id in made:  # children of an already deleted object just fail
                    client.call('ak.wwise.core.object.delete', {'object': obj_id})
            undo_cancel(client)
            raise
        undo_end(client, 'Duplicate Structure as Template')

        names = '\n'.join(f'  • {obj["name"]}' for obj in created)
        showinfo('Done!', f'Duplicated into {destination["path"]}:\n{names}\n\n'
                          f'Removed {removed} Sound object(s) from the copy.')

except CannotConnectToWaapiException:
    showerror('Error', 'Could not establish the WAAPI connection. Is the Wwise Authoring Tool running?')
except RuntimeError as e:
    showerror('Error', f'{e}')
except Exception as e:
    import traceback
    showerror('Error', f'{e}\n\n{traceback.format_exc()}')
finally:
    tk.destroy()
