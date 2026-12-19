'''
 * Name: Create Blend Containers from Clipboard
 * Author: Jesse Rope
 * AI: Claude
 * Wwise: 2025.1.8
 * Script Version: 1.0
 * About:
    # Reads newline-separated event names from the clipboard, finds the matching
    # Events in the Events hierarchy, and for each one creates a Blend Container
    # under the selected Actor-Mixer object plus a Play action in the event that
    # targets the new container.
    #
    # Container name = event name with "Play_" removed and all underscores
    # replaced by spaces, e.g. "Play_Footstep_Grass" -> "Footstep Grass".
    # JROPE uses this workflow to create new UI actions from a spreadsheet
 * Changelog:
    # 1.0 - Initial Release
 * To Do:
    #
'''

if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import tkinter
from tkinter.messagebox import showinfo, showerror, askyesno
from collections import defaultdict
from waapi import WaapiClient, CannotConnectToWaapiException
from jrope_helpers import guid_from_path, undo_cancel

# Types that can legitimately parent a Blend Container in the Actor-Mixer Hierarchy.
VALID_PARENT_TYPES = {
    'WorkUnit', 'Folder', 'ActorMixer', 'PropertyContainer',  # Wwise 2025 name
    'BlendContainer', 'RandomSequenceContainer', 'SwitchContainer',
}

# Wwise Action Type enum value for "Play". If the actions come out as the wrong
# type, this integer is the thing to change -- you can confirm it by inspecting
# an existing Play action's @ActionType.
PLAY_ACTION_TYPE = 1

PLAY_PREFIX = 'Play_'


def derive_container_name(event_name):
    '''Strip a leading "Play_" (any case) and turn underscores into spaces.'''
    name = event_name
    if name.lower().startswith(PLAY_PREFIX.lower()):
        name = name[len(PLAY_PREFIX):]
    return name.replace('_', ' ').strip()


tk = tkinter.Tk()
tk.withdraw()

try:
    # --- Read and clean the clipboard ---------------------------------------
    try:
        clipboard = tk.clipboard_get()
    except tkinter.TclError:
        clipboard = ''

    seen = set()
    names = []
    for line in clipboard.splitlines():
        name = line.strip()
        key = name.lower()
        if name and key not in seen:
            seen.add(key)
            names.append(name)

    if not names:
        showinfo('Nothing to do',
                 'The clipboard has no usable event names.\n\n'
                 'Copy your list of event names (one per line) and try again.')
        exit(0)

    with WaapiClient() as client:

        # --- Find and validate the destination (the right-clicked object) ---
        selection = client.call(
            'ak.wwise.ui.getSelectedObjects',
            options={'return': ['id', 'name', 'type', 'path']}
        )
        selected = selection.get('objects', [])

        if len(selected) != 1:
            showerror('Selection error',
                      f'Select exactly one Actor-Mixer parent first '
                      f'(you currently have {len(selected)} selected).')
            exit(0)

        parent = selected[0]
        if parent['type'] not in VALID_PARENT_TYPES:
            showerror('Selection error',
                      f'"{parent["name"]}" is a {parent["type"]}.\n\n'
                      f'Please select a container, Actor-Mixer, Folder, or Work Unit '
                      f'in the Actor-Mixer Hierarchy.')
            exit(0)

        # --- Build a name -> Event lookup over the Events hierarchy ----------
        # One WAQL query, then a dict, beats one query per name.
        events_root = guid_from_path(client, '\\Events')
        found = client.call('ak.wwise.core.object.get', {
            'waql': f'from object "{events_root}" select descendants where type = "Event"'
        }, options={'return': ['id', 'name']})

        events_by_name = defaultdict(list)
        for obj in found.get('return', []):
            events_by_name[obj['name'].lower()].append(obj)

        # --- Resolve each clipboard name to a single event ------------------
        resolved = []    # list of (event, container_name)
        missing = []     # name matched no event
        ambiguous = []   # name matched more than one event
        unnamed = []     # derived container name came out empty

        for name in names:
            matches = events_by_name.get(name.lower(), [])
            if not matches:
                missing.append(name)
                continue
            if len(matches) > 1:
                ambiguous.append(name)
                continue

            event = matches[0]
            # Derive from the event's *actual* name, not the clipboard text, so
            # any casing difference doesn't sneak into the container name.
            container_name = derive_container_name(event['name'])
            if not container_name:
                unnamed.append(name)
                continue

            resolved.append((event, container_name))

        if not resolved:
            showinfo('Nothing to do',
                     'None of the clipboard names matched a single event in the '
                     'Events hierarchy, so there is nothing to create.')
            exit(0)

        # --- Confirm before creating ----------------------------------------
        skip_count = len(missing) + len(ambiguous) + len(unnamed)
        message = (f'Create {len(resolved)} Blend Container(s) under:\n'
                   f'{parent["path"]}\n\n'
                   f'and add a Play action to each matching event.')
        if skip_count:
            message += f'\n\n{skip_count} name(s) will be skipped (details after).'
        message += '\n\nProceed?'

        if not askyesno('Create blend containers?', message):
            exit(0)

        # --- Create everything inside a single undo group -------------------
        client.call('ak.wwise.core.undo.beginGroup')
        created = []   # list of (event name, container name)
        failed = []
        try:
            for event, container_name in resolved:
                try:
                    # 1) The Blend Container under the selected parent.
                    bc = client.call('ak.wwise.core.object.create', {
                        'parent': parent['id'],
                        'type': 'BlendContainer',
                        'name': container_name,
                        'onNameConflict': 'rename',
                    })

                    # 2) A Play action inside the event. Actions are unnamed in
                    #    Wwise, so name is left blank.
                    action = client.call('ak.wwise.core.object.create', {
                        'parent': event['id'],
                        'type': 'Action',
                        'name': '',
                        'onNameConflict': 'merge',
                        '@ActionType': PLAY_ACTION_TYPE,
                    })

                    # 3) Point the action at the container. The target is a
                    #    reference (a pointer to another object), so it is set
                    #    with setReference -- not setProperty, which is for
                    #    value-type settings.
                    client.call('ak.wwise.core.object.setReference', {
                        'object': action['id'],
                        'reference': 'Target',
                        'value': bc['id'],
                    })

                    # Capture the name Wwise actually used for the container.
                    created.append((event['name'], bc['name']))
                except Exception as item_error:
                    failed.append(f'{event["name"]}  ->  {item_error}')
        except Exception:
            undo_cancel(client)
            raise
        else:
            if created:
                client.call('ak.wwise.core.undo.endGroup',
                            {'displayName': 'Create Blend Containers and Play Actions'})
            else:
                undo_cancel(client)

        # --- Report ---------------------------------------------------------
        report = [f'Created {len(created)} Blend Container(s) under '
                  f'{parent["name"]}, each wired to a Play action.']

        renamed = [f'{ev}  ->  {cn}' for ev, cn in created
                   if cn != derive_container_name(ev)]
        if renamed:
            report.append('\nContainer renamed due to a name conflict:\n'
                          + '\n'.join(renamed))
        if missing:
            report.append('\nNo matching event found:\n' + '\n'.join(missing))
        if ambiguous:
            report.append('\nName matched more than one event (skipped):\n'
                          + '\n'.join(ambiguous))
        if unnamed:
            report.append('\nContainer name was empty after stripping (skipped):\n'
                          + '\n'.join(unnamed))
        if failed:
            report.append('\nFailed:\n' + '\n'.join(failed))

        showinfo('Done', '\n'.join(report))

except CannotConnectToWaapiException:
    showerror('Error', 'Could not establish the WAAPI connection. Is the Wwise Authoring Tool running?')
except RuntimeError as e:
    showerror('Error', f'{e}')
except Exception as e:
    import traceback

    showerror('Error', f'{e}\n\n{traceback.format_exc()}')
finally:

    tk.destroy()