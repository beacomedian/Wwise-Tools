'''
 * Name: Duplicate Structure as Empty Template
 * Author: Jesse Rope
 * AI: Claude
 * Wwise: 2025.1.8
 * Script Version: 1.1
 * About:
    # Duplicates the selected structure to a destination of your choice with every Sound removed and every
    # Work Unit recreated as a virtual Folder. The result is an empty template that lives inside existing
    # Work Units, so it creates no new .wwu files to name and add to source control.
    # Selected Folders and Work Units are rebuilt (name, notes, colour); everything else is a deep WAAPI copy,
    # so containers keep their properties, RTPCs, states and references. Work Units nested inside a copied
    # container (e.g. under an Actor-Mixer) are then swapped for Folders in the copy, deepest first.
 * Changelog:
    # 1.0 - Initial Release
    # 1.1 - Work Units nested under containers are converted to Folders instead of aborting
 * To Do:
    # Only Sound objects are stripped. Music Tracks keep their sources.
'''

if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import tkinter
from tkinter.messagebox import showinfo, showerror

from waapi import WaapiClient, CannotConnectToWaapiException
from jrope_helpers import (parent_guid_of, raise_window, selected_guids, undo_begin,
                           undo_cancel, undo_end, undo_last)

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


def create_folder_like(client, source, parent_id, name=None):
    args = {'parent': parent_id, 'type': 'Folder', 'name': name or source['name'], 'onNameConflict': 'rename'}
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


def replicate(client, source, parent_id, made, deep_copies):
    """Rebuilds `source` under `parent_id` and returns the new top object.
    Every object created goes in `made`; deep-copied roots also go in `deep_copies`."""
    if source['type'] in STRUCTURAL_TYPES:
        folder = create_folder_like(client, source, parent_id)
        made.append(folder['id'])
        for child in query(client, f'from object "{source["id"]}" select children'):
            replicate(client, child, folder['id'], made, deep_copies)
        return folder

    copy = client.call('ak.wwise.core.object.copy',
                       {'object': source['id'], 'parent': parent_id, 'onNameConflict': 'rename'})
    made.append(copy['id'])
    deep_copies.append(copy['id'])
    flatten_work_units(client, source['id'], copy['id'])
    return copy


def original_work_units(client, source_id, copy_id):
    """Maps each copied Work Unit's id to its source object, so the Folder replacing it gets the original
    name (the copy may have been renamed to dodge a .wwu file-name clash). A copy has the same shape as its
    source, so the two descendant lists line up; if they somehow don't, the copy's own name is used."""
    select = 'select descendants'
    source = query(client, f'from object "{source_id}" {select}')
    copied = query(client, f'from object "{copy_id}" {select}')
    if [o['type'] for o in source] != [o['type'] for o in copied]:
        return {}
    return {c['id']: s for s, c in zip(source, copied) if c['type'] == 'WorkUnit'}


def flatten_work_units(client, source_id, copy_id):
    """Replaces every Work Unit inside a fresh deep copy with a Folder holding the same children.

    Deepest first: by the time a Work Unit is converted, every Work Unit below it is already a Folder, so
    its children are only ever moved into a Folder as non-Work-Units. The copied Work Units are deleted
    before the project is saved, so no .wwu file is left behind."""
    originals = original_work_units(client, source_id, copy_id)
    work_units = query(client, f'from object "{copy_id}" select descendants where type = "WorkUnit"')
    work_units.sort(key=lambda o: o['path'].count('\\'), reverse=True)

    for wu in work_units:
        original = originals.get(wu['id'], wu)
        # Temporary name: the Work Unit still occupies the real one until it is deleted.
        folder = create_folder_like(client, original, parent_guid_of(client, wu['id']),
                                    name=f'{original["name"]}__template_tmp')
        for child in query(client, f'from object "{wu["id"]}" select children'):
            client.call('ak.wwise.core.object.move',
                        {'object': child['id'], 'parent': folder['id'], 'onNameConflict': 'fail'})
        client.call('ak.wwise.core.object.delete', {'object': wu['id']})
        client.call('ak.wwise.core.object.setName', {'object': folder['id'], 'value': original['name']})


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

        created, made, deep_copies = [], [], []
        undo_begin(client)
        try:
            for obj in selection:
                created.append(replicate(client, obj, destination['id'], made, deep_copies))
            removed = strip_sounds(client, deep_copies)
        except Exception:
            # cancelGroup does not revert anything, so close the group and undo it to leave no half-built copy.
            if made:
                undo_end(client, 'Duplicate Structure as Template (failed)')
                undo_last(client)
            else:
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
