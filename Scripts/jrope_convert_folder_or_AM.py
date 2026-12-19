'''
 * Name: Convert Folder or AM
 * Author: Jesse Rope
 * AI: Claude Sonnet 4.6
 * Wwise: 2025.1.8
 * Script Version: 1.1
 * About:
    # From selected Folder or Actor Mixer, convert to the other type.
 * Changelog:
    # 1.1 - Works with Wwise 2025 Property Containers; keeps Folder colour,
    #       Inclusion and Notes; warns before settings a Folder can't hold are lost
    # 1.0 - Initial Release
 * To Do:
    # Probably could use this to convert to all kinds of containers, and paste properties over?
'''

if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import tkinter
import xml.etree.ElementTree as ElementTree
from tkinter.messagebox import showinfo, showerror, askyesno
from waapi import WaapiClient, CannotConnectToWaapiException
from jrope_helpers import undo_begin, undo_cancel, undo_end

tk = tkinter.Tk()
tk.withdraw()

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

FOLDER      = 'Folder'
ACTOR_MIXER = 'ActorMixer'   # created under this name: every Wwise version accepts it

# Wwise 2025 reports Actor-Mixers as 'PropertyContainer' (same class; 'ActorMixer'
# is kept as an alias), so both names convert to a Folder.
CONVERT_TO = {
    FOLDER:              ACTOR_MIXER,
    ACTOR_MIXER:         FOLDER,
    'PropertyContainer': FOLDER,
}

# Everything a Folder can hold; anything else set on a Property Container is lost.
FOLDER_PROPERTIES = {'Color', 'OverrideColor', 'Inclusion'}

# Lists a Folder can't hold either. Empty or missing = nothing set.
LIST_SETTINGS = {'@RTPC': 'RTPCs', '@Effects': 'Effects', '@Metadata': 'Metadata',
                 'stateGroups': 'State Groups'}

# Saved on every Property Container, so not a sign of anything set: Notes (carried
# over), and Output Bus/Conversion refs (only count with their override on, which
# the live check covers).
XML_ALWAYS_PRESENT = {'Comment', 'ChildrenList'}
XML_DEFAULT_REFERENCES = {'OutputBus', 'Conversion'}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _enabled(info, values):
    '''Whether every "Enable" dependency of a property is met, e.g. Output Bus
    only counts while OverrideOutput is on.'''
    for dep in info.get('dependencies', []):
        if dep.get('action') != 'Enable' or not dep.get('property'):
            continue
        value = values.get('@' + dep['property'])
        allowed = [v['value'] for cond in dep.get('conditions', [])
                   for v in (cond.get('restriction') or {}).get('values', [])]
        if (value not in allowed) if allowed else not value:
            return False
    return True


def _is_empty_reference(value):
    return isinstance(value, dict) and value.get('id', '').strip('{}0-') == ''


def lost_settings(client, object_id):
    '''Settings on a Property Container that a Folder can't hold: active
    properties that differ from their default, references, and RTPC/Effect/
    Metadata/State lists. Returns (display lines, names covered).'''
    names = client.call('ak.wwise.core.object.getPropertyAndReferenceNames',
                        {'object': object_id}).get('return', [])
    values = client.call('ak.wwise.core.object.get',
                         {'from': {'id': [object_id]}},
                         options={'return': [f'@{n}' for n in names]
                                  + list(LIST_SETTINGS)})['return'][0]
    lost, covered = [], set()
    for name in names:
        if name in FOLDER_PROPERTIES:
            continue
        info = client.call('ak.wwise.core.object.getPropertyInfo',
                           {'object': object_id, 'property': name}) or {}
        value = values.get(f'@{name}')
        if isinstance(value, dict):         # a reference; its default is empty
            if _is_empty_reference(value):
                continue
        elif 'default' not in info or value == info['default']:
            continue
        if not _enabled(info, values):
            continue
        label = (info.get('display') or {}).get('name') or name
        shown = value.get('name', '') if isinstance(value, dict) else value
        lost.append(f'{label}: {shown}')
        covered.add(name)
    for key, label in LIST_SETTINGS.items():
        if values.get(key):
            lost.append(f'{label} ({len(values[key])})')
            covered.add(key.lstrip('@'))
    return lost, covered


def unlisted_saved_data(client, object_id, covered):
    '''Blanket check on the object's saved .wwu XML: names of anything stored
    there that a Folder can't hold and lost_settings() didn't list (randomizers,
    inactive or per-platform values, ...). Returns (names, saved, dirty): saved is
    False when the object isn't in the file yet; dirty when the Work Unit has
    unsaved changes the file doesn't reflect.'''
    row = client.call('ak.wwise.core.object.get', {'from': {'id': [object_id]}},
                      options={'return': ['filePath', 'workunit']})['return'][0]
    dirty = False
    workunit = (row.get('workunit') or {}).get('id')
    if workunit:
        wu = client.call('ak.wwise.core.object.get', {'from': {'id': [workunit]}},
                         options={'return': ['workunitIsDirty']})
        dirty = bool(wu and wu['return'][0].get('workunitIsDirty'))
    try:
        root = ElementTree.parse(row['filePath']).getroot()
    except Exception:
        return [], False, dirty
    element = next((e for e in root.iter() if e.get('ID') == object_id), None)
    if element is None:
        return [], False, dirty

    extra = []
    for part in element:
        if part.tag in XML_ALWAYS_PRESENT:
            continue
        if part.tag == 'PropertyList':
            for prop in part:
                name = prop.get('Name', '?')
                if prop.find('ModifierList') is not None:
                    extra.append(f'{name} randomizer')
                elif name not in covered and name not in FOLDER_PROPERTIES:
                    extra.append(name)
        elif part.tag == 'ReferenceList':
            for ref in part:
                name = ref.get('Name', '?')
                if name not in covered and name not in XML_DEFAULT_REFERENCES:
                    extra.append(name)
        elif part.tag == 'ObjectLists':
            for lst in part:
                name = lst.get('Name', '?')
                if name not in covered:
                    extra.append(name)
        elif part.tag == 'StateInfo':
            if 'stateGroups' not in covered:
                extra.append('States')
        else:
            extra.append(part.tag)
    return extra, True, dirty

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
                'Please select exactly one Folder or Actor-Mixer (Property Container) '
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
            options={"return": ['id', 'name', 'type', 'path', 'notes']}
        )['return'][0]

        source_name = source['name']
        source_type = source['type']
        source_path = source['path']

        if source_type not in CONVERT_TO:
            raise RuntimeError(
                f'Selected object "{source_name}" is of type "{source_type}". '
                f'This script only works on Folder or Actor-Mixer (Property Container) objects.'
            )

        target_type = CONVERT_TO[source_type]

        # Derive the parent path by stripping the last path segment.
        # e.g. '\Actor-Mixer Hierarchy\Default Work Unit\MyFolder\MyObject'
        #   -> '\Actor-Mixer Hierarchy\Default Work Unit\MyFolder'
        parent_path = source_path.rsplit('\\', 1)[0]

        # Warn before throwing away settings a Folder can't hold.
        if target_type == FOLDER:
            lost, covered = lost_settings(client, source_id)
            extra, saved, dirty = unlisted_saved_data(client, source_id, covered)
            if extra:
                lost.append('Other saved data: ' + ', '.join(extra))
            if lost:
                shown = '\n'.join(f'  • {l}' for l in lost[:20])
                more = f'\n  … and {len(lost) - 20} more' if len(lost) > 20 else ''
                note = ''
                if dirty or not saved:
                    note = ('\n\n(Its Work Unit has unsaved changes, so "Other saved '
                            'data" reflects the last save.)' if saved else
                            '\n\n(Not saved yet, so only live settings were checked.)')
                if not askyesno(
                        'Settings will be lost',
                        f'A Folder can\'t hold these settings on "{source_name}":'
                        f'\n\n{shown}{more}{note}\n\nConvert anyway?'):
                    raise SystemExit(0)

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
            # Wwise refuses a Folder as a paste source, so its few properties
            # (Color, OverrideColor, Inclusion) are copied one by one instead.
            if source_type != FOLDER:
                client.call('ak.wwise.core.object.pasteProperties', {
                    'source':  source_id,
                    'targets': [target_id]
                })
            else:
                names = client.call(
                    'ak.wwise.core.object.getPropertyAndReferenceNames',
                    {'object': source_id}
                ).get('return', [])
                values = client.call(
                    'ak.wwise.core.object.get',
                    {'from': {'id': [source_id]}},
                    options={'return': [f'@{n}' for n in names]}
                )['return'][0]
                for name in names:
                    value = values.get(f'@{name}')
                    if value is not None and not isinstance(value, dict):
                        client.call('ak.wwise.core.object.setProperty', {
                            'object':   target_id,
                            'property': name,
                            'value':    value
                        })

            # Notes aren't a property, so neither path above carries them.
            if source.get('notes'):
                client.call('ak.wwise.core.object.setNotes', {
                    'object': target_id,
                    'value':  source['notes']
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