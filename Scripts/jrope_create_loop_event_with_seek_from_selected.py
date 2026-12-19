'''
 * Name: Create Play and Stop Events with Seek
 * Author: Jesse Rope
 * AI: Claude Sonnet 4.6
 * Wwise: 2025.1.8
 * Script Version: 1.1
 * About:
    # From selected objects (container type), creates:
    #   - A play event with a Play action and a randomized Seek action
    #   - A matching stop event with a Stop action and fade out
    # Both events are created in the Default Work Unit.
 * Changelog:
    # 1.0 - Initial Release
    # 1.1 - Incorporated stop event creation directly; removed subprocess call
 * To Do:
    # Could use this example to create the events inside a mirrored location in Event hierarchy 
      https://github.com/ak-brodrigue/waapi-python-tools/tree/master/auto-create-events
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

EVENTS_WORK_UNIT = '\\Events\\Default Work Unit'


def make_stop_name(play_event_name):
    """
    Derives a stop event name from a play event name.
    Carried over directly from jrope_create_stop_event.py.

    Examples:
      'play_Footsteps'  -> 'stop_Footsteps'
      'Play_Footsteps'  -> 'Stop_Footsteps'
      'Footsteps_Play'  -> 'Footsteps_Stop'
      'FootstepsPlay'   -> 'FootstepsStop'
      'Footsteps'       -> 'Footsteps_stop'   (no play found, appends)
    """
    # Lookahead keeps 'play' a whole segment so 'Player' isn't mangled to 'Stoper'.
    if re.match(r'^[Pp]lay(?=[_\s]|$)', play_event_name):
        return re.sub(r'^[Pp]lay(?=[_\s]|$)', lambda m: 'Stop' if m.group()[0].isupper() else 'stop', play_event_name)

    if re.search(r'[Pp]lay$', play_event_name):
        return re.sub(r'[Pp]lay$', lambda m: 'Stop' if m.group()[0].isupper() else 'stop', play_event_name)

    return play_event_name + '_stop'


def create_play_event(client, obj):
    """
    Creates a play event for a given source object in the Default Work Unit.
    The event contains:
      - A Play action targeting the source object
      - A Seek action with randomized seek percent (0–90%)
    Returns the new event's name and ID as a tuple, or (None, None) on failure.
    """
    obj_name   = obj['name']
    obj_id     = obj['id']
    event_name = f'play_{obj_name}'

    # --- Create the Event ---
    event_result = client.call('ak.wwise.core.object.create', {
        'name':           event_name,
        'type':           'Event',
        'parent':         EVENTS_WORK_UNIT,
        'onNameConflict': 'rename'
    })

    if not event_result or 'id' not in event_result:
        showerror('Error', f'Failed to create play event for: {obj_name}')
        return None, None

    event_id   = event_result['id']
    event_name = event_result['name']  # capture actual name in case Wwise renamed it

    # --- Play Action ---
    play_action_result = client.call('ak.wwise.core.object.create', {
        'name':           'Play',
        'type':           'Action',
        'parent':         event_id,
        'onNameConflict': 'rename'
    })

    if not play_action_result or 'id' not in play_action_result:
        showerror('Error', f'Failed to create Play action for: {obj_name}')
        client.call('ak.wwise.core.object.delete', {'object': event_id})  # drop the partial event
        return None, None

    play_action_id = play_action_result['id']

    client.call('ak.wwise.core.object.setProperty', {
        'object':   play_action_id,
        'property': 'ActionType',
        'value':    1
    })

    client.call('ak.wwise.core.object.setReference', {
        'object':    play_action_id,
        'reference': 'Target',
        'value':     obj_id
    })

    # --- Seek Action ---
    seek_action_result = client.call('ak.wwise.core.object.create', {
        'name':           'Seek',
        'type':           'Action',
        'parent':         event_id,
        'onNameConflict': 'rename'
    })

    if not seek_action_result or 'id' not in seek_action_result:
        showerror('Error', f'Failed to create Seek action for: {obj_name}')
        client.call('ak.wwise.core.object.delete', {'object': event_id})  # drop the partial event
        return None, None

    seek_action_id = seek_action_result['id']

    client.call('ak.wwise.core.object.setReference', {
        'object':    seek_action_id,
        'reference': 'Target',
        'value':     obj_id
    })

    client.call('ak.wwise.core.object.setProperty', {
        'object':   seek_action_id,
        'property': 'ActionType',
        'value':    36
    })

    client.call('ak.wwise.core.object.setRandomizer', {
        'object':   seek_action_id,
        'property': 'SeekPercent',
        'enabled':  True,
        'min':      0.0,
        'max':      90.0
    })

    return event_name, event_id


def create_stop_event(client, obj, play_event_name):
    """
    Creates a stop event for a given source object in the Default Work Unit.
    The stop event name is derived from the play event name via make_stop_name().
    The event contains a Stop action with a short fade out, and gets a color override.

    Returns the stop event name, or None on failure.
    """
    obj_id          = obj['id']
    obj_name        = obj['name']
    stop_event_name = make_stop_name(play_event_name)

    # --- Create the Event ---
    stop_event_result = client.call('ak.wwise.core.object.create', {
        'name':           stop_event_name,
        'type':           'Event',
        'parent':         EVENTS_WORK_UNIT,
        'onNameConflict': 'rename'
    })

    if not stop_event_result or 'id' not in stop_event_result:
        showerror('Error', f'Failed to create stop event for: {obj_name}')
        return None

    stop_event_id   = stop_event_result['id']
    stop_event_name = stop_event_result['name']  # capture actual name in case Wwise renamed it

    # --- Color override (matches jrope_create_stop_event.py behavior) ---
    client.call('ak.wwise.core.object.setProperty', {
        'object':   stop_event_id,
        'property': 'Color',
        'value':    10
    })

    client.call('ak.wwise.core.object.setProperty', {
        'object':   stop_event_id,
        'property': 'OverrideColor',
        'value':    True
    })

    # --- Stop Action ---
    stop_action_result = client.call('ak.wwise.core.object.create', {
        'name':           'Stop',
        'type':           'Action',
        'parent':         stop_event_id,
        'onNameConflict': 'rename'
    })

    if not stop_action_result or 'id' not in stop_action_result:
        showerror('Error', f'Failed to create Stop action for: {obj_name}')
        client.call('ak.wwise.core.object.delete', {'object': stop_event_id})  # drop the partial event
        return None

    stop_action_id = stop_action_result['id']

    client.call('ak.wwise.core.object.setProperty', {
        'object':   stop_action_id,
        'property': 'ActionType',
        'value':    2   # 2 = Stop
    })

    client.call('ak.wwise.core.object.setProperty', {
        'object':   stop_action_id,
        'property': 'FadeTime',
        'value':    0.2
    })

    client.call('ak.wwise.core.object.setReference', {
        'object':    stop_action_id,
        'reference': 'Target',
        'value':     obj_id
    })

    return stop_event_name


try:
    with WaapiClient() as client:

        selected = client.call('ak.wwise.ui.getSelectedObjects', {}, options={
            'return': ['id', 'name', 'path', 'type']
        })

        if not selected or not selected.get('objects'):
            showinfo('Nothing Selected', 'Please select one or more objects in Wwise before running this script.')
            exit(0)

        # ------------------------------------------------------------------
        # Filter to valid container/sound types only.
        # We define the allowed types explicitly so the script never
        # accidentally creates events for buses, work units, or other
        # objects that don't make sense as event targets.
        # ------------------------------------------------------------------
        VALID_TYPES = {
            'BlendContainer',
            'SwitchContainer',
            'Sound',
            'RandomSequenceContainer'
        }

        all_objects   = selected['objects']
        objects       = [obj for obj in all_objects if obj['type'] in VALID_TYPES]
        skipped       = [obj for obj in all_objects if obj['type'] not in VALID_TYPES]

        # Warn about skipped types but don't stop — valid objects still get processed.
        if skipped:
            skipped_list = '\n'.join(f'  • {obj["name"]} ({obj["type"]})' for obj in skipped)
            showinfo('Skipped Invalid Types', f'The following objects are not a supported type and will be skipped:\n\n{skipped_list}')

        # Nothing valid at all — exit cleanly.
        if not objects:
            showinfo('Nothing to Process', 'None of the selected objects are a supported type.\n\nSupported types:\n' +
                     '\n'.join(f'  • {t}' for t in sorted(VALID_TYPES)))
            exit(0)

        created_play_names = []
        # ... rest of your code continues unchanged
        created_stop_names = []

        client.call('ak.wwise.core.undo.beginGroup', {})

        try:
            for obj in objects:
                # create_play_event now returns both the name AND the id.
                # We need the actual name (not just f'play_{obj["name"]}') because
                # Wwise may have renamed it on conflict — and make_stop_name()
                # needs to see the real name to derive the right stop name.
                play_event_name, play_event_id = create_play_event(client, obj)

                if play_event_name is None:
                    continue

                stop_event_name = create_stop_event(client, obj, play_event_name)

                created_play_names.append(play_event_name)
                if stop_event_name:
                    created_stop_names.append(stop_event_name)

            client.call('ak.wwise.core.undo.endGroup', {
                'displayName': 'Create Play and Stop Events'
            })

        except Exception:
            undo_cancel(client)
            raise

    if created_play_names:
        play_list = '\n'.join(f'  • {n}' for n in created_play_names)
        stop_list = '\n'.join(f'  • {n}' for n in created_stop_names)
        showinfo('Done!', f'Created {len(created_play_names)} play event(s):\n\n{play_list}\n\nAnd {len(created_stop_names)} stop event(s):\n\n{stop_list}')

except CannotConnectToWaapiException:
    showerror('Error', 'Could not establish the WAAPI connection. Is the Wwise Authoring Tool running?')
except RuntimeError as e:
    showerror('Error', f'{e}')
except Exception as e:
    import traceback
    showerror('Error', f'{e}\n\n{traceback.format_exc()}')
finally:
    tk.destroy()