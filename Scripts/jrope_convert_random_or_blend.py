'''
 * Name: Convert Random or Blend Container
 * Author: Jesse Rope
 * AI: Claude Opus 4.8
 * Wwise: 2025.1.8
 * Script Version: 1.0
 * About:
    # From one or more selected Random/Sequence or Blend Containers, convert each
    # to the other type. WAAPI has no in-place "change type" call, so this creates a new
    # container of the target type, moves the children over, deletes the original,
    # and restores the name. Overridden properties AND their references (Output Bus,
    # Attenuation, Conversion, etc.) are carried over via Wwise's Paste Properties,
    # which respects the override flags that gate each reference.
    #
    # Notes:
    #   - A Sequence container is also a RandomSequenceContainer; converting one
    #     produces a Random-mode container (the WAAPI create default).
    #   - Blend Tracks are lost converting Blend -> Random 
    #   - Property randomizers are not carried over (setRandomizer is separate).
    #   - Parent Switch Container: switch assignments are restored. Per-child
    #     Play/Stop behavior (Continue to play, fades, ...) is not exposed by WAAPI,
    #     so any non-default values are read from the saved .wwu and reported for
    #     manual re-entry.
    #   - Parent Blend Container: blend track assignments are restored with their
    #     original order, edges and fade shapes. A crossfade shared with a
    #     neighbour can't be fully restored over WAAPI (adding an assignment resets
    #     the neighbour's facing edge), so the report lists the original values.
    #   - Parent Random/Sequence Container: the playlist is restored in its
    #     original order, including repeated entries.
    #   - Event Actions (and anything else referencing the container) are
    #     re-pointed to the new one; their fades, seeks, delays etc. are untouched.
 * Changelog:
    # 1.0 - Initial Release
    # 1.1 - Convert all valid selected containers, not just the first
    # 1.2 - Use pasteProperties for correct override-aware settings carryover
    # 1.3 - Restore parent Switch assignments, Blend Track assignments, playlist
    #       and event action targets;
    #       warn about anything that can't be restored
 * To Do:
    #
'''

if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import tkinter
import xml.etree.ElementTree as ET
from tkinter.messagebox import showinfo, showerror
from waapi import WaapiClient, CannotConnectToWaapiException
from jrope_helpers import selected_guids, undo_begin, undo_cancel, undo_end

tk = tkinter.Tk()
tk.withdraw()

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

RANDOM_SEQUENCE = 'RandomSequenceContainer'
BLEND           = 'BlendContainer'
SWITCH          = 'SwitchContainer'

PLAYLIST_SLOT = 'PlaylistSlot'

CONVERT_TO = {
    RANDOM_SEQUENCE: BLEND,
    BLEND:           RANDOM_SEQUENCE,
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def read_switch_child_behavior(wwu_path: str, switch_id: str, child_id: str) -> dict:
    """
    Per-child Play/Stop behavior of a Switch Container child, as of the last save.

    WAAPI does not expose these (they live in the switch container's
    GroupingBehavior list, not on the child), so read them from the .wwu. The
    XML omits properties at their default, so an empty dict means all defaults.
    """
    try:
        root = ET.parse(wwu_path).getroot()
    except (OSError, ET.ParseError):
        return {}

    switch = root.find(f".//SwitchContainer[@ID='{switch_id}']")
    if switch is None:
        return {}

    for behavior in switch.iterfind('GroupingInfo/GroupingBehaviorList/GroupingBehavior'):
        item = behavior.find('ItemRef')
        if item is None or item.get('ID') != child_id:
            continue
        values = {}
        for prop in behavior.iterfind('PropertyList/Property'):
            value = prop.get('Value')
            if value is None:
                value = prop.findtext('ValueList/Value')
            values[prop.get('Name')] = value
        return values
    return {}


def capture_parent_links(client, source_id: str) -> dict:
    """
    Record how the source is wired into its parent before it gets deleted.

    Deleting the source drops its switch assignments, blend track assignments and
    playlist entries in the parent. These are restored over WAAPI afterwards;
    what can't be (switch Play/Stop behavior) is returned as warnings.
    """
    parent = client.call(
        'ak.wwise.core.object.get',
        {'from': {'id': [source_id]}, 'transform': [{'select': ['parent']}]},
        options={'return': ['id', 'name', 'type', 'filePath']}
    )['return'][0]

    links = {'switch_ids': [], 'blend_tracks': [], 'playlist': None, 'warnings': []}

    if parent['type'] == SWITCH:
        assignments = client.call(
            'ak.wwise.core.switchContainer.getAssignments', {'id': parent['id']}
        )['return']
        links['switch_ids'] = [a['stateOrSwitch'] for a in assignments
                               if a['child'] == source_id]

        behavior = read_switch_child_behavior(parent['filePath'], parent['id'], source_id)
        if behavior:
            settings = ', '.join(f'{k}={v}' for k, v in behavior.items())
            links['warnings'].append(
                f'Re-set Play/Stop behavior in "{parent["name"]}" '
                f'(as of last save): {settings}'
            )

    elif parent['type'] == BLEND:
        tracks = client.call(
            'ak.wwise.core.object.get',
            {'waql': f'$ "{parent["id"]}" select blendTracks'},
            options={'return': ['id', 'name']}
        )['return']
        siblings = client.call(
            'ak.wwise.core.object.get',
            {'waql': f'$ "{parent["id"]}" select children'},
            options={'return': ['id', 'name']}
        )['return']
        child_names = {s['id']: s['name'] for s in siblings}
        for track in tracks:
            assignments = client.call(
                'ak.wwise.core.blendContainer.getAssignments', {'object': track['id']}
            )['return']
            # Snapshot the whole track, not just the source, so edges the restore
            # disturbs on the neighbours can be reported with their original values.
            if any(a['child'] == source_id for a in assignments):
                links['blend_tracks'].append({
                    'track_id':    track['id'],
                    'track_name':  track['name'],
                    'snapshot':    assignments,
                    'child_names': child_names,
                })

    elif parent['type'] == RANDOM_SEQUENCE:
        # Kept in Random mode too — the playlist persists and returns if the
        # parent is switched back to Sequence.
        order = get_playlist(client, parent['id'])
        if source_id in order:
            links['playlist'] = {'parent_id': parent['id'], 'parent_name': parent['name'],
                                 'order': order}

    return links


def capture_references(client, source_id: str) -> list:
    """
    Every (object, reference name) pointing at the source, e.g. event Actions'
    Target. Deleting the source nulls these references but leaves the referring
    objects and all their other settings (fades, seeks, delays, randomizers)
    intact, so re-pointing the reference is a complete restore.
    """
    referrers = client.call(
        'ak.wwise.core.object.get',
        {'waql': f'$ "{source_id}" select referencesTo'},
        options={'return': ['id', 'name', 'type', 'parent.name']}
    )['return']

    found = []
    for referrer in referrers:
        names = client.call(
            'ak.wwise.core.object.getPropertyAndReferenceNames', {'object': referrer['id']}
        )['return']
        values = client.call(
            'ak.wwise.core.object.get',
            {'from': {'id': [referrer['id']]}},
            options={'return': [f'@{n}' for n in names]}
        )['return'][0]
        # An Action has no name of its own; label it by its Event.
        label = referrer['name'] or referrer.get('parent.name', '')
        for name in names:
            value = values.get(f'@{name}')
            if isinstance(value, dict) and value.get('id') == source_id:
                found.append({'object': referrer['id'], 'reference': name,
                              'type': referrer['type'], 'label': label})
    return found


def restore_references(client, target_id: str, references: list) -> list:
    """Point each captured reference at the target. Returns warnings for failures."""
    warnings = []
    for ref in references:
        try:
            client.call('ak.wwise.core.object.setReference', {
                'object':    ref['object'],
                'reference': ref['reference'],
                'value':     target_id
            })
        except Exception as e:
            warnings.append(f'Could not re-point {ref["type"]} in "{ref["label"]}" '
                            f'({ref["reference"]}): {e}')
    return warnings


def get_playlist(client, container_id: str) -> list:
    """Child ids in playlist order (duplicates kept). Each playlist entry is a
    PlaylistSlot inner object whose PlaylistObject reference is the child."""
    slots = client.call(
        'ak.wwise.core.object.get',
        {'from': {'id': [container_id]}},
        options={'return': ['@Playlist']}
    )['return'][0].get('@Playlist') or []
    if not slots:
        return []
    resolved = client.call(
        'ak.wwise.core.object.get',
        {'from': {'id': [s['id'] for s in slots]}},
        options={'return': ['id', '@PlaylistObject']}
    )['return']
    child_of_slot = {r['id']: r['@PlaylistObject']['id'] for r in resolved}
    return [child_of_slot[s['id']] for s in slots]


def restore_playlist(client, source_id: str, target_id: str, playlist: dict) -> list:
    """Rewrite the parent's whole playlist in its original order, with the target
    in each of the source's slots. Returns warnings."""
    if not playlist:
        return []
    wanted = [target_id if c == source_id else c for c in playlist['order']]
    try:
        client.call('ak.wwise.core.object.set', {
            'objects': [{
                'object':    playlist['parent_id'],
                '@Playlist': [{'type': PLAYLIST_SLOT, 'name': '', '@PlaylistObject': c}
                              for c in wanted]
            }],
            'listMode': 'replaceAll'
        })
        if get_playlist(client, playlist['parent_id']) == wanted:
            return []
    except Exception as e:
        return [f'Could not restore playlist of "{playlist["parent_name"]}": {e}']
    return [f'Playlist of "{playlist["parent_name"]}" differs from the original — check it.']


def restore_switch_assignments(client, target_id: str, switch_ids: list) -> list:
    """Re-assign the converted container to its switches. Returns warnings for failures."""
    warnings = []
    for switch_id in switch_ids:
        try:
            client.call('ak.wwise.core.switchContainer.addAssignment', {
                'child':         target_id,
                'stateOrSwitch': switch_id
            })
        except Exception as e:
            warnings.append(f'Could not restore switch assignment {switch_id}: {e}')
    return warnings


EDGE_SIDES     = ('left', 'right')
EDGE_TOLERANCE = 1e-6


def describe_edge_drift(wanted: list, actual: list, names: dict) -> list:
    """One line per edge whose position or fade shape differs from the snapshot."""
    actual_by_child = {a['child']: a for a in actual}
    lines = []
    for want in wanted:
        name = names.get(want['child'], want['child'])
        have = actual_by_child.get(want['child'])
        if have is None:
            lines.append(f'"{name}" is no longer assigned')
            continue
        for side, w, h in zip(EDGE_SIDES, want['edges'], have['edges']):
            if abs(w['edgePosition'] - h['edgePosition']) > EDGE_TOLERANCE:
                lines.append(f'"{name}" {side} edge → {w["edgePosition"]:.4f} '
                             f'(now {h["edgePosition"]:.4f})')
            if (w['fadeMode'], w['fadeShape']) != (h['fadeMode'], h['fadeShape']):
                lines.append(f'"{name}" {side} fade → {w["fadeMode"]}/{w["fadeShape"]} '
                             f'(now {h["fadeMode"]}/{h["fadeShape"]})')
    return lines


def restore_blend_tracks(client, source_id: str, target_id: str, blend_tracks: list) -> list:
    """
    Re-assign the target to each blend track at the source's index, with its edges.

    This cannot fully restore a crossfade the source shared with a neighbour:
    addAssignment keeps the added child's own edges but resets the neighbour's
    facing edge to the pair's midpoint, and WAAPI has no call to edit an existing
    assignment (re-adding the neighbour just resets the target's edge instead).
    So any drift is reported with the original values for manual correction.
    Returns warnings.
    """
    warnings = []
    for track in blend_tracks:
        track_id = track['track_id']
        wanted = [{**a, 'child': target_id if a['child'] == source_id else a['child']}
                  for a in track['snapshot']]
        target = next(a for a in wanted if a['child'] == target_id)
        names  = {**track['child_names'], target_id: track['child_names'].get(source_id)}
        try:
            client.call('ak.wwise.core.blendContainer.addAssignment', {
                'object': track_id,
                'child':  target_id,
                'index':  target['index'],
                'edges':  target['edges']
            })
            actual = client.call(
                'ak.wwise.core.blendContainer.getAssignments', {'object': track_id}
            )['return']
            drift = describe_edge_drift(wanted, actual, names)
            if drift:
                warnings.append(f'Fix crossfades on Blend Track "{track["track_name"]}":'
                                + ''.join(f'\n        {d}' for d in drift))
        except Exception as e:
            warnings.append(f'Could not restore Blend Track "{track["track_name"]}": {e}')
    return warnings


def convert_container(client, source_id: str) -> dict:
    """
    Convert one Random/Sequence <-> Blend container in place.

    WAAPI has no in-place type change, so this creates a new container of the
    target type, moves the children over, copies settings, deletes the source,
    and restores the name. Returns a small result dict for the summary report.
    """

    source = client.call(
        'ak.wwise.core.object.get',
        {'from': {'id': [source_id]}},
        options={'return': ['id', 'name', 'type', 'path']}
    )['return'][0]

    source_name = source['name']
    source_type = source['type']
    source_path = source['path']

    if source_type not in CONVERT_TO:
        raise RuntimeError(
            f'"{source_name}" is a {source_type}, not a Random/Sequence or '
            f'Blend Container.'
        )

    target_type = CONVERT_TO[source_type]
    parent_path = source_path.rsplit('\\', 1)[0]

    # Fetch immediate children.
    children = client.call(
        'ak.wwise.core.object.get',
        {
            'from':      {'id': [source_id]},
            'transform': [{'select': ['children']}]
        },
        options={'return': ['id', 'name', 'type']}
    ).get('return', [])

    # Must happen before the delete — deleting the source drops these links.
    parent_links = capture_parent_links(client, source_id)
    references   = capture_references(client, source_id)

    # Create the new target under a temporary name. The source still owns the
    # real name, so create under a placeholder to dodge a collision; the rename
    # happens after the source is gone.
    temp_name = f'__converting_{source_name}__'
    target_id = client.call('ak.wwise.core.object.create', {
        'parent':         parent_path,
        'type':           target_type,
        'name':           temp_name,
        'onNameConflict': 'rename'
    })['id']

    # Move all children into the target.
    for child in children:
        client.call('ak.wwise.core.object.move', {
            'object':         child['id'],
            'parent':         target_id,
            'onNameConflict': 'rename'
        })

    # Carry over settings via Wwise's "Paste Properties" operation. This copies
    # only the overridden properties AND their references (Output Bus, Attenuation,
    # Conversion) as a coherent unit -- respecting the override flags (OverrideOutput,
    # OverridePositioning, ...) that gate each reference. Manually iterating and
    # setting properties instead would add spurious overrides and drop gated
    # references, which is exactly what this replaced. Properties not valid on the
    # target type are skipped automatically.
    client.call('ak.wwise.core.object.pasteProperties', {
        'source':  source_id,
        'targets': [target_id]
    })

    # Delete the now-empty source and restore the original name.
    client.call('ak.wwise.core.object.delete', {'object': source_id})
    client.call('ak.wwise.core.object.setName', {
        'object': target_id,
        'value':  source_name
    })

    warnings = parent_links['warnings']
    warnings += restore_switch_assignments(client, target_id, parent_links['switch_ids'])
    warnings += restore_blend_tracks(client, source_id, target_id, parent_links['blend_tracks'])
    warnings += restore_playlist(client, source_id, target_id, parent_links['playlist'])
    warnings += restore_references(client, target_id, references)

    return {
        'name':              source_name,
        'source_type':       source_type,
        'target_type':       target_type,
        'child_count':       len(children),
        'switches_restored': len(parent_links['switch_ids']),
        'tracks_restored':   len(parent_links['blend_tracks']),
        'playlist_restored': parent_links['playlist'] is not None,
        'references':        references,
        'warnings':          warnings,
    }

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

try:
    with WaapiClient() as client:

        # --- 1. Get all selected objects -------------------------------------
        source_ids = selected_guids()
        if not source_ids:
            raise RuntimeError(
                'Please select one or more Random/Sequence or Blend Containers '
                'and run the script again.'
            )

        # --- 2. Convert each, best-effort, in a single undo group ------------
        undo_begin(client)
        try:
            converted = []
            errors    = []
            for source_id in source_ids:
                try:
                    converted.append(convert_container(client, source_id))
                except Exception as e:
                    errors.append(str(e))

            if not converted:
                # Nothing succeeded — don't leave an empty undo step behind.
                undo_cancel(client)
            else:
                undo_end(client, 'Convert Random/Blend Container(s)')
        except Exception:
            undo_cancel(client)
            raise

        # --- 3. Report -------------------------------------------------------
        lines = []
        for r in converted:
            line = (f'• "{r["name"]}": {r["source_type"]} → '
                    f'{r["target_type"]} ({r["child_count"]} child object(s))')
            if r['source_type'] == BLEND:
                line += '\n    Blend Tracks not carried over.'
            if r['switches_restored']:
                line += f'\n    Restored {r["switches_restored"]} switch assignment(s).'
            if r['tracks_restored']:
                line += f'\n    Restored {r["tracks_restored"]} blend track assignment(s).'
            if r['playlist_restored']:
                line += '\n    Restored parent playlist.'
            if r['references']:
                labels = sorted({ref['label'] for ref in r['references']})
                line += (f'\n    Re-pointed {len(r["references"])} reference(s): '
                         + ', '.join(labels))
            for warning in r['warnings']:
                line += f'\n    ⚠ {warning}'
            lines.append(line)

        if errors:
            lines.append('')
            lines.append('Skipped:')
            lines.extend(f'• {e}' for e in errors)

        header = f'Converted {len(converted)} of {len(source_ids)} selected object(s).\n\n'
        if converted:
            showinfo('Done!', header + '\n'.join(lines))
        else:
            showerror('Nothing converted', '\n'.join(lines) or 'No valid containers selected.')

except CannotConnectToWaapiException:
    showerror('Error', 'Could not establish the WAAPI connection. Is the Wwise Authoring Tool running?')
except RuntimeError as e:
    showerror('Error', f'{e}')
except Exception as e:
    import traceback
    showerror('Error', f'{e}\n\n{traceback.format_exc()}')
finally:
    tk.destroy()
