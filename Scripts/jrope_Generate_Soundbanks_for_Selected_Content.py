'''
 * Name: Generate SoundBanks for Selection
 * Author: Jesse Rope
 * AI: Claude (Anthropic)
 * Wwise: 2025.1.8
 * Script Version: 1.2
 * About:
    # Generates ONLY the SoundBanks linked to the current selection, on the
    # active platform (defaults to Windows), and always rebuilds the Init bank.
    #
    # The selection is classified per object by where it lives:
    #   - Events tree (an Event, an Event Work Unit, or a folder of Events):
    #       the Events contained beneath it are collected directly, recursing
    #       through every child Work Unit and folder.
    #   - Playable hierarchy (Actor-Mixer objects: containers, Sounds, etc.):
    #       the Events whose actions target that object or any sub-object are
    #       found. If nothing in the subtree is referenced, the script walks UP
    #       to the closest referenced parent and uses that as the source.
    #
    # Each resulting Event's Work Unit is matched to the SoundBank(s) whose
    # inclusion list contains it, and only those banks are generated.
 * Changelog:
    # 1.0 - Initial Release
    # 1.1 - Default platform -> Windows; accept WorkUnit as a container; when a
    #       playable object/subtree has no referencing Event, walk up to the
    #       closest referenced parent instead of skipping it.
    # 1.2 - Events-tree selections (Events, Event Work Units, folders) now
    #       collect their contained Events directly, recursing through ALL child
    #       Work Units. Selection is classified per object by hierarchy instead
    #       of a strict events-or-containers split.
 * To Do:
    #
'''

if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import tkinter
from tkinter.messagebox import showinfo, showerror, askyesno
from waapi import WaapiClient, CannotConnectToWaapiException

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Wwise 2022.1's WAAPI does not expose the *active* authoring platform, so we
# default to the platform named below. Change it here if your project's PC
# platform is named differently; the script validates this against the
# project's real platform list before generating.
PLATFORM = 'Windows'

# Playable-hierarchy object types we accept when a selection is NOT in the
# Events tree. Add interactive-music container types here
# (e.g. 'MusicSwitchContainer', 'MusicPlaylistContainer') if you ever target them.
CONTAINER_TYPES = {
    'ActorMixer',
    'PropertyContainer',    # Wwise 2025 name for an Actor-Mixer
    'BlendContainer',
    'RandomSequenceContainer',
    'SwitchContainer',
    'Sound',
    'Folder',
    'WorkUnit',
}

# Safety cap on how far up the hierarchy the parent-walk fallback will climb.
MAX_PARENT_WALK = 64


# ---------------------------------------------------------------------------
# Small WAAPI helpers (kept local so the script is self-contained)
# ---------------------------------------------------------------------------

def get_selected_objects(client):
    '''Currently selected objects, each with id / name / type / path.'''
    res = client.call('ak.wwise.ui.getSelectedObjects', {},
                      options={'return': ['id', 'name', 'type', 'path']})
    return (res or {}).get('objects', [])


def waql(client, query, return_fields):
    '''Run a WAQL query; return the list of matching objects.'''
    res = client.call('ak.wwise.core.object.get', {'waql': query},
                      options={'return': return_fields})
    return (res or {}).get('return', [])


def get_by_ids(client, ids, return_fields, transform=None):
    '''Structured get for a batch of object ids (optionally transformed).'''
    args = {'from': {'id': list(ids)}}
    if transform:
        args['transform'] = transform
    res = client.call('ak.wwise.core.object.get', args,
                      options={'return': return_fields})
    return (res or {}).get('return', [])


def ref_id(value):
    '''Pull an object id out of a WAAPI reference value (nested dict or flat str).'''
    if isinstance(value, dict):
        return value.get('id')
    if isinstance(value, str):
        return value
    return None


def ref_name(value):
    '''Pull a display name out of a WAAPI reference value, if present.'''
    if isinstance(value, dict):
        return value.get('name')
    if isinstance(value, str):
        return value
    return None


def in_events_tree(path):
    '''True if the object lives anywhere under the \\Events hierarchy.'''
    return path == '\\Events' or path.startswith('\\Events\\')


def classify(obj):
    '''Decide how a selected object should contribute target Events.

      'event'            -> an Event; use it directly
      'events_container' -> a Work Unit / folder in the Events tree; collect the
                            Events beneath it (recursing through child WUs)
      'reference_source' -> a playable object; find the Events that target it
      'unsupported'      -> anything we can't map to Events
    '''
    if obj.get('type') == 'Event':
        return 'event'
    if in_events_tree(obj.get('path') or ''):
        return 'events_container'
    if obj.get('type') in CONTAINER_TYPES:
        return 'reference_source'
    return 'unsupported'


# ---------------------------------------------------------------------------
# Pipeline steps
# ---------------------------------------------------------------------------

def descendant_events(client, container_ids):
    '''Every Event beneath the given Events-tree container(s).

    `descendants` recurses through nested Work Units and folders, so selecting a
    folder that spans several child Work Units gathers the Events from all of them.
    '''
    rows = get_by_ids(
        client, container_ids, ['id', 'type'],
        transform=[{'select': ['descendants']}],
    )
    return {r['id'] for r in rows if r.get('type') == 'Event'}


def self_and_descendants(client, container_ids):
    '''The given objects plus every object beneath them, as an id set.'''
    targets = set(container_ids)
    rows = get_by_ids(
        client, container_ids, ['id'],
        transform=[{'select': ['descendants']}],
    )
    targets.update(r['id'] for r in rows if r.get('id'))
    return targets


def build_reference_map(client):
    '''Map {target_object_id: set(event_ids)} from every Action's @Target.

    Built once (lazily) and reused for the downward search and the parent-walk.
    '''
    actions = waql(client, '$ from type Action', ['id', 'parent', '@Target'])
    ref = {}
    for a in actions:
        tgt = ref_id(a.get('@Target'))
        evt = ref_id(a.get('parent'))  # an Action's parent is its Event
        if tgt and evt:
            ref.setdefault(tgt, set()).add(evt)
    return ref


def closest_referenced_ancestor(client, obj_id, ref):
    '''Walk up via parent links and return (event_ids, ancestor_name) for the
    closest ancestor that an Event targets, or (set(), None) if none exists.
    '''
    current = obj_id
    for _ in range(MAX_PARENT_WALK):
        rows = get_by_ids(client, [current], ['id', 'parent'])
        if not rows:
            break
        parent = rows[0].get('parent')
        pid = ref_id(parent)
        if not pid:
            break  # reached a hierarchy root with no parent
        if pid in ref:
            return set(ref[pid]), (ref_name(parent) or pid)
        current = pid
    return set(), None


def resolve_events_for_object(client, obj_id, ref):
    '''Events linked to a playable obj via its own subtree; if none, fall back
    to the closest referenced parent. Returns (event_ids, fallback_name_or_None).
    A non-None name means the upward fallback was used.
    '''
    downward = self_and_descendants(client, [obj_id])
    events = set()
    for oid in downward:
        events |= ref.get(oid, set())
    if events:
        return events, None  # direct / descendant hit; no walk needed
    return closest_referenced_ancestor(client, obj_id, ref)


def work_units_for(client, event_ids):
    '''Map {work_unit_id: work_unit_name} for the owning WUs of these events.'''
    rows = get_by_ids(client, event_ids, ['id', 'name', 'workunit'])
    units = {}
    for row in rows:
        wu = row.get('workunit')
        if isinstance(wu, dict) and wu.get('id'):
            units[wu['id']] = wu.get('name', wu['id'])
        else:  # fallback if the API returns flat dotted keys
            wid = row.get('workunit.id')
            if wid:
                units[wid] = row.get('workunit.name', wid)
    return units


def soundbank_index(client):
    '''Every SoundBank with the set of object ids in its inclusion list.'''
    banks = waql(client, '$ from type SoundBank', ['id', 'name'])
    index = []
    for b in banks:
        inc = client.call('ak.wwise.core.soundbank.getInclusions',
                          {'soundbank': b['id']})
        included = set()
        for i in (inc or {}).get('inclusions', []):
            oid = ref_id(i.get('object'))
            if oid:
                included.add(oid)
        index.append({'name': b['name'], 'objects': included})
    return index


def resolve_platform(client, preferred):
    '''Confirm `preferred` exists in the project; tolerate case differences.'''
    try:
        info = client.call('ak.wwise.core.getProjectInfo')
    except Exception:
        return preferred  # project info unavailable; trust the configured name
    names = [p.get('name') for p in (info or {}).get('platforms', [])]
    if not names or preferred in names:
        return preferred
    for n in names:
        if n and n.lower() == preferred.lower():
            return n
    raise RuntimeError(
        f'Platform "{preferred}" was not found in this project.\n'
        f'Available platforms: {", ".join(names)}'
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

tk = tkinter.Tk()
tk.withdraw()

try:
    with WaapiClient() as client:

        # 1. Read the selection --------------------------------------------
        selection = get_selected_objects(client)
        if not selection:
            raise RuntimeError(
                'Nothing is selected. Select Events, Event Work Units/folders, '
                'or playable containers and try again.'
            )

        # 2. Resolve target Events, classifying each selected object -------
        target_events = set()
        fallbacks = []    # (selected_name, ancestor_name) when the walk-up was used
        unresolved = []   # playable objects with no Event link anywhere up the tree
        ignored = []      # unsupported objects, or Events-tree folders with no Events
        ref = None        # reference map, built lazily only if needed

        for o in selection:
            kind = classify(o)
            name = o.get('name', o['id'])

            if kind == 'event':
                target_events.add(o['id'])

            elif kind == 'events_container':
                evs = descendant_events(client, [o['id']])
                if evs:
                    target_events |= evs
                else:
                    ignored.append(name + '  (no Events inside)')

            elif kind == 'reference_source':
                if ref is None:
                    ref = build_reference_map(client)
                evts, fallback_src = resolve_events_for_object(client, o['id'], ref)
                if evts:
                    target_events |= evts
                    if fallback_src:
                        fallbacks.append((name, fallback_src))
                else:
                    unresolved.append(name)

            else:
                ignored.append(name + '  (unsupported type)')

        if not target_events:
            showinfo('Nothing to do',
                     'Could not resolve any target Events from the selection.')
            exit(0)

        # 3. Events -> owning Event Work Units -----------------------------
        units = work_units_for(client, target_events)
        if not units:
            raise RuntimeError('Could not resolve the Work Unit(s) for the target Events.')

        # 4. Work Units -> the SoundBanks that include them ----------------
        index = soundbank_index(client)
        banks = set()
        unmatched = []
        for wu_id, wu_name in units.items():
            hits = [b['name'] for b in index if wu_id in b['objects']]
            if hits:
                banks.update(hits)
            else:
                unmatched.append(wu_name)

        if not banks:
            showinfo('Nothing to do',
                     'None of the resolved Work Units are included in any SoundBank.')
            exit(0)

        # 5. Confirm, then generate (banks + Init) on the platform ---------
        platform = resolve_platform(client, PLATFORM)
        bank_list = sorted(banks)

        proceed = askyesno(
            'Generate SoundBanks?',
            'Platform: {}\n\nSoundBanks to generate ({}):\n  {}\n\n'
            'The Init bank will also be rebuilt. Continue?'.format(
                platform, len(bank_list), '\n  '.join(bank_list)
            )
        )
        if not proceed:
            exit(0)

        client.call('ak.wwise.core.soundbank.generate', {
            'soundbanks': [{'name': name} for name in bank_list],
            'platforms': [platform],
            'rebuildInitBank': True,   # always (re)build Init alongside the targets
            'writeToDisk': True,       # required, or no .bnk files are written
        })

        # 6. Report --------------------------------------------------------
        summary = 'Generated {} SoundBank(s) + Init on {}:\n  {}'.format(
            len(bank_list), platform, '\n  '.join(bank_list)
        )
        if fallbacks:
            summary += '\n\nUsed a parent as the export source (no direct Event on the selection):\n  ' + \
                       '\n  '.join('{}  ->  {}'.format(n, s) for n, s in fallbacks)
        if unmatched:
            summary += '\n\nWork Units with no matching SoundBank:\n  ' + \
                       '\n  '.join(sorted(set(unmatched)))
        if unresolved:
            summary += '\n\nPlayable objects with no Event link (skipped):\n  ' + \
                       '\n  '.join(sorted(set(unresolved)))
        if ignored:
            summary += '\n\nSkipped:\n  ' + '\n  '.join(sorted(set(ignored)))
        #showinfo('Done', summary)

except CannotConnectToWaapiException:
    showerror('Error', 'Could not establish the WAAPI connection. Is the Wwise Authoring Tool running?')
except RuntimeError as e:
    showerror('Error', f'{e}')
except Exception as e:
    import traceback

    showerror('Error', f'{e}\n\n{traceback.format_exc()}')
finally:

    tk.destroy()
