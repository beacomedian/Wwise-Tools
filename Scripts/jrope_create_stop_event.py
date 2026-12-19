'''
 * Name: Create Stop Events
 * Author: Jesse Rope
 * Wwise: 2025.1.8
 * Script Version: 1.1
 * About:
    # From selected play events, create corresponding stop events, override color, add fade out to targets.
 * Changelog:
    # Initial Release
    # Added checks for removing non-play actions from copied events. Maybe shouldn't have started from an event copy but I was in too deep to start over :D
 * To Do:
    # 
'''

if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import re
import tkinter
from tkinter.messagebox import showinfo, showerror
from waapi import WaapiClient, CannotConnectToWaapiException
from jrope_helpers import undo_cancel

tk = tkinter.Tk()
tk.withdraw()

def make_stop_name(name):
    """
    Given an event name, return the appropriate stop event name.
    - 'Play_Footsteps'   -> 'Stop_Footsteps'
    - 'Footsteps_Play'   -> 'Footsteps_Stop'
    - 'PlayFootsteps'    -> 'StopFootsteps'
    - 'FootstepsPlay'    -> 'FootstepsStop'
    - 'Footsteps_Rustle' -> 'Footsteps_Rustle_stop'
    """
    # Match "play" or "Play" at the START of the name. The lookahead keeps 'play'
    # a whole segment so a name like 'Player' isn't mangled to 'Stoper'.
    if re.match(r'^[Pp]lay(?=[_\s]|$)', name):
        return re.sub(r'^[Pp]lay(?=[_\s]|$)', lambda m: 'Stop' if m.group()[0].isupper() else 'stop', name)

    # Match "play" or "Play" at the END of the name (word boundary aware)
    if re.search(r'[Pp]lay$', name):
        return re.sub(r'[Pp]lay$', lambda m: 'Stop' if m.group()[0].isupper() else 'stop', name)

    # No "play" found at start or end — append "_stop"
    return name + '_stop'


try:
    with WaapiClient() as client:

        selected = client.call('ak.wwise.ui.getSelectedObjects', {}, options={
            'return': ['id', 'name', 'path', 'parent.path', 'type']   # <-- add 'type'
        })

        if not selected or not selected.get('objects'):
            showinfo('Nothing Selected', 'Please select one or more Events in Wwise before running this script.')
            exit(0)

        # Separate the selection into valid events and invalid objects
        events     = [obj for obj in selected['objects'] if obj['type'] == 'Event']
        non_events = [obj for obj in selected['objects'] if obj['type'] != 'Event']

        # Warn about anything that isn't an Event
        if non_events:
            non_event_names = '\n'.join(f'  • {obj["name"]} ({obj["type"]})' for obj in non_events)
            showinfo('Skipped Non-Event Objects', f'The following selected objects are not Events and will be skipped:\n\n{non_event_names}')

        # Stop entirely if nothing valid was selected
        if not events:
            #showerror('Error', 'None of the selected objects are Events. Please select one or more Events and try again.')
            exit(0)

        created_events = []
        name_conflicts = []

        client.call('ak.wwise.core.undo.beginGroup', {})

        try:
            for event in events:   
                original_name = event['name']
                original_id   = event['id']
                parent_path   = event['parent.path']

                stop_name = make_stop_name(original_name)

                copy_result = client.call('ak.wwise.core.object.copy', {
                    'object':         original_id,
                    'parent':         parent_path,
                    'onNameConflict': 'rename'
                })

                if not copy_result or 'id' not in copy_result:
                    showerror('Error', f'Failed to copy event: {original_name}')
                    continue

                new_event_id = copy_result['id']

                # setName has no onNameConflict; if the derived stop name collides
                # with an existing sibling (or another event in this batch), it
                # raises. Handle per-item so one collision doesn't abort the whole
                # run — the copy keeps its auto-renamed name and we note it.
                try:
                    client.call('ak.wwise.core.object.setName', {
                        'object': new_event_id,
                        'value':  stop_name
                    })
                except Exception:
                    actual = client.call('ak.wwise.core.object.get',
                        {'from': {'id': [new_event_id]}},
                        options={'return': ['name']}
                    )['return'][0].get('name', stop_name)
                    name_conflicts.append(f'{stop_name}  ->  kept as "{actual}"')
                    stop_name = actual

                # Set the color of the new event (integer, not string)
                client.call('ak.wwise.core.object.setProperty', {
                    'object':   new_event_id,
                    'property': 'Color',
                    'value':    10
                })
                client.call('ak.wwise.core.object.setProperty', {
                    'object':   new_event_id,
                    'property': 'OverrideColor',
                    'value':    True
                })

                children_result = client.call('ak.wwise.core.object.get', {
                    'from': {'id': [new_event_id]},
                    'transform': [{'select': ['children']}]
                }, options={
                    'return': ['id', 'name', 'type', '@ActionType']
                })

                children = children_result.get('return', [])

                # Split children into play actions to convert, and everything else to delete
                play_actions = [child for child in children if child.get('@ActionType') == 1]
                other_actions = [child for child in children if child.get('@ActionType') != 1]
                
                # No play actions found — delete the copy we just made and skip
                if not play_actions:
                    client.call('ak.wwise.core.object.delete', {
                        'object': new_event_id
                    })
                    showinfo('Skipped', f'"{original_name}" has no Play actions. No stop event was created.')
                    continue
                
                # Delete any non-Play actions from the new event
                for child in other_actions:
                    client.call('ak.wwise.core.object.delete', {
                        'object': child['id']
                    })

                # Convert the Play actions to Stop with Fades
                for child in play_actions:
                    child_id = child['id']

                    client.call('ak.wwise.core.object.setProperty', {
                        'object':   child_id,
                        'property': 'ActionType',
                        'value':    2
                    })

                    client.call('ak.wwise.core.object.setProperty', {
                        'object':   child_id,
                        'property': 'FadeTime',
                        'value':    .2
                    })

                created_events.append(stop_name)

            # All operations succeeded — seal the undo group with a label
            client.call('ak.wwise.core.undo.endGroup', {
                'displayName': 'Create Stop Events'
            })

        except Exception:
            # If anything fails mid-loop, cancel the whole undo group
            # so no half-finished work gets left in the project
            undo_cancel(client)
            raise   # re-raise so the outer except block can show the error dialog

        if created_events:
            names_list = '\n'.join(f'  • {n}' for n in created_events)
            msg = f'Created {len(created_events)} stop event(s):\n\n{names_list}'
            if name_conflicts:
                msg += '\n\nName conflicts (auto-renamed):\n' + \
                       '\n'.join(f'  • {c}' for c in name_conflicts)
            # showinfo('Done!', msg)

except CannotConnectToWaapiException:
    showerror('Error', 'Could not establish the WAAPI connection. Is the Wwise Authoring Tool running?')
except RuntimeError as e:
    showerror('Error', f'{e}')
except Exception as e:
    import traceback
    showerror('Error', f'{e}\n\n{traceback.format_exc()}')
finally:
    tk.destroy()