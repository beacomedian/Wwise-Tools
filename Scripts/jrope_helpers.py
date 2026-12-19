'''
 * Name: jrope_helpers
 * Author: Jesse Rope
 * Wwise: 2025.1.8
 * About:
    # Small shared helpers for the jrope_ scripts. Depends only on waapi-client.
    # Names deliberately differ from the community `waapi_helpers` package so
    # both can live side by side in one project's Scripts folder.
'''

import os
import sys
from glob import glob
from xml.etree import ElementTree

_OBJECT_GET = 'ak.wwise.core.object.get'


def selected_guids():
    '''GUIDs Wwise passes on the command line for the right-clicked selection.'''
    return sys.argv[1:]


# --- Undo groups -------------------------------------------------------------

def undo_begin(client):
    client.call('ak.wwise.core.undo.beginGroup')


def undo_end(client, display_name):
    client.call('ak.wwise.core.undo.endGroup', {'displayName': display_name})


def undo_cancel(client):
    '''Close the open undo group and revert everything done inside it.

    Without 'undo': True, cancelGroup only drops the group and leaves the
    changes in the project (Wwise 2025.1).'''
    if client.call('ak.wwise.core.undo.cancelGroup', {'undo': True}) is None:
        # Older Wwise without the 'undo' argument rejects the call (waapi-client
        # returns None): still close the group, though nothing is reverted.
        client.call('ak.wwise.core.undo.cancelGroup')


def undo_last(client):
    '''Undo the most recent undo step, as Ctrl+Z would.'''
    client.call('ak.wwise.ui.commands.execute', {'command': 'Undo'})


# --- Queries -----------------------------------------------------------------

def _as_list(value):
    return [value] if isinstance(value, str) else list(value)


def _from_clause(guid_or_path):
    key = 'path' if guid_or_path.startswith('\\') else 'id'
    return {key: [guid_or_path]}


def query_object(client, guid_or_path, properties=('id',)):
    '''
    Return a tuple of the requested property values for one object, addressed by
    GUID or by Wwise path (leading backslash). Missing object -> tuple of None.
    '''
    props = _as_list(properties)
    ret = client.call(_OBJECT_GET, {'from': _from_clause(guid_or_path)},
                      options={'return': props})
    objects = (ret or {}).get('return') or []
    if not objects:
        return tuple(None for _ in props)
    return tuple(objects[0].get(p) for p in props)


def guid_from_path(client, path):
    guid, = query_object(client, path, ['id'])
    return guid


def parent_guid_of(client, guid_or_path):
    '''GUID of the object's parent, or None if the object doesn't exist.'''
    ret = client.call(_OBJECT_GET,
                      {'from': _from_clause(guid_or_path), 'transform': [{'select': ['parent']}]},
                      options={'return': ['id']})
    objects = (ret or {}).get('return') or []
    return objects[0]['id'] if objects else None


def name_from_guid(client, guid):
    name, = query_object(client, guid, ['name'])
    return name


def iter_descendants(client, starts, properties=('id',), types='any'):
    '''
    Depth-first walk below each start (GUID or path), yielding a tuple of the
    requested properties for every descendant whose type is in `types`
    ('any' yields everything).
    '''
    wanted = _as_list(properties)
    fetch = wanted + [p for p in ('id', 'type') if p not in wanted]
    type_filter = None if types == 'any' else set(_as_list(types))

    def walk(start):
        query = {'from': _from_clause(start), 'transform': [{'select': ['children']}]}
        ret = client.call(_OBJECT_GET, query, options={'return': fetch})
        for obj in (ret or {}).get('return') or []:
            if type_filter is None or obj.get('type') in type_filter:
                yield tuple(obj.get(p) for p in wanted)
            yield from walk(obj['id'])

    for start in _as_list(starts):
        yield from walk(start)


# --- Originals -----------------------------------------------------------------

# Folder inside Originals that jrope_move_unused_originals.py parks unused files in.
# jrope_list_unused_originals.py never scans it.
UNUSED_ORIGINALS_DIR = '_unused'

def normalize_path(path):
    return os.path.normcase(os.path.normpath(os.path.realpath(path)))


def find_originals_dir(client):
    '''
    The project's Originals folder, normalized. Asks WAAPI first and falls back
    to the .wproj's Originals setting next to the Default Work Unit.
    '''
    try:
        info = client.call('ak.wwise.core.getProjectInfo') or {}
        originals = (info.get('directories') or {}).get('originals')
        if originals and os.path.isdir(originals):
            return normalize_path(originals)
    except Exception:
        pass

    default_wu_path, = query_object(
        client, '\\Actor-Mixer Hierarchy\\Default Work Unit', 'filePath')
    if not default_wu_path:
        raise RuntimeError('Could not locate the project folder')
    wproj_dir = os.path.join(os.path.dirname(default_wu_path), '..')
    wproj_files = glob(os.path.join(wproj_dir, '*.wproj'))
    if not wproj_files:
        raise RuntimeError('Could not find a .wproj file')

    originals_rel_path = 'Originals'
    root = ElementTree.parse(wproj_files[0]).getroot()
    for entry in root.iter('MiscSettingEntry'):
        if entry.get('Name') == 'Originals' and entry.text:
            originals_rel_path = entry.text.strip()

    originals_dir = normalize_path(os.path.join(wproj_dir, originals_rel_path))
    if not os.path.isdir(originals_dir):
        raise RuntimeError(f'Originals folder does not exist: {originals_dir}')
    return originals_dir


def referenced_original_paths(client):
    '''
    Normalized path of every original file an AudioFileSource anywhere in the
    project points at. Falls back to walking the two hierarchies if WAQL fails.
    '''
    referenced = set()
    try:
        result = client.call(
            _OBJECT_GET,
            {'waql': 'from type AudioFileSource'},
            options={'return': ['originalFilePath', 'originalWavFilePath']}
        ) or {}
        for obj in result.get('return', []):
            path = obj.get('originalFilePath') or obj.get('originalWavFilePath')
            if path:
                referenced.add(normalize_path(path))
    except Exception:
        referenced.clear()

    if referenced:
        return referenced

    for _, wav_path in iter_descendants(
            client,
            ['\\Actor-Mixer Hierarchy', '\\Interactive Music Hierarchy'],
            properties=['id', 'originalWavFilePath'],
            types=['AudioFileSource']):
        if wav_path:
            referenced.add(normalize_path(wav_path))
    return referenced


def original_usage_key(path, originals_dir):
    '''
    Key under which a normalized original counts as used. Under
    Originals\\Voices\\<lang>\\ the language folder is dropped: WAAPI reports one
    language's path, and that reference covers every language's copy.
    '''
    voices_dir = normalize_path(os.path.join(originals_dir, 'Voices'))
    if not path.startswith(voices_dir + os.sep):
        return path
    parts = path[len(voices_dir) + 1:].split(os.sep, 1)
    if len(parts) < 2:
        return path
    return os.path.join(voices_dir, parts[1])


# Whitelist of unused originals to leave alone, kept next to the reports.
WHITELIST_NAME = 'unused_originals_whitelist.txt'

WHITELIST_TEMPLATE = '''\
# Unused originals whitelist: files and folders listed here are never reported
# as UNUSED (so "Move Unused Originals From Report" never moves them).
#
# Paste lines straight from a report:
#   - a [folder] line followed by file lines under it: just those files
#   - a [folder] line with nothing under it: everything in that folder
#   - a path relative to Originals also works, e.g. SFX\\Foo\\Bar.wav
# Lines starting with # are ignored.

'''


def load_whitelist(path, create=True):
    '''(files, folders) to ignore, as casefolded paths relative to Originals.
    Shared by the list and move unused-originals tools. A missing file whitelists
    nothing; with create=True it is written with instructions.'''
    if not os.path.exists(path):
        if create:
            with open(path, 'w', encoding='utf-8') as f:
                f.write(WHITELIST_TEMPLATE)
        return set(), set()

    files, folders = set(), set()
    header, header_has_files = None, False

    def close_header():
        if header is not None and not header_has_files:
            folders.add(header)

    with open(path, encoding='utf-8-sig') as f:
        for raw in f:
            stripped = raw.strip()
            if not stripped or stripped.startswith('#'):
                continue
            if stripped.startswith('[') and stripped.endswith(']'):
                close_header()
                folder = stripped[1:-1].strip().strip('\\/')
                header = '' if folder in ('', '.') else os.path.normpath(folder).casefold()
                header_has_files = False
                continue
            name = os.path.normpath(stripped.split('\t')[0].strip())
            if header is not None and os.sep not in name:
                # A bare file name belongs to the [folder] line above it.
                files.add(os.path.join(header, name).casefold() if header else name.casefold())
                header_has_files = True
            else:
                files.add(name.casefold())          # a path relative to Originals
        close_header()
    return files, folders


def is_whitelisted(relative, files, folders):
    relative = relative.casefold()
    if relative in files:
        return True
    return any(folder == '' or relative.startswith(folder + os.sep) for folder in folders)


# --- Script plumbing ---------------------------------------------------------

def make_file_logger(log_path):
    '''
    Return log(message) that appends to `log_path`. Scripts launched by Wwise
    with redirectOutputs must not print(): a full stdout pipe deadlocks Wwise.
    Write failures are swallowed so logging never breaks the actual work.
    '''
    try:
        directory = os.path.dirname(log_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
    except OSError:
        pass

    def log(message=''):
        try:
            with open(log_path, 'a', encoding='utf-8') as handle:
                handle.write(str(message) + '\n')
        except OSError:
            pass

    return log


def raise_window(window):
    '''Bring a Tk window in front of Wwise so a dialog never hides behind it.'''
    try:
        window.lift()
        window.attributes('-topmost', True)
        window.after(300, lambda: window.attributes('-topmost', False))
        window.focus_force()
    except Exception:
        pass
