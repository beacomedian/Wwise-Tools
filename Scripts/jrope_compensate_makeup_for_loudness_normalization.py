'''
 * Script Name: jrope_compensate_makeup_for_loudness_normalization.py
 * Script Author: Jesse Rope
 * AI: Claude Opus 5.5
 * Wwise Version: 2025.1.8
 * Script Version: 1.1
 * About:
    # Loudness Normalization moves every source to its target, which throws away the mix. Run this
    # on containers that inherit normalization from further up the hierarchy: it offsets each
    # selected container's Make-Up Gain or Voice Volume (your choice) so that, on average, its
    # contents play at the level they did before normalization was enabled.
    #
    # For every unique source file under the container (copies of one file in several child
    # containers count once) the gain normalization applies is target - loudness, using the
    # normalization each source inherits. The container's gain moves by minus the average of
    # those gains: average -23, normalized to -20 -> -3 dB.
    #
    # The mix is assumed to predate normalization, so running this twice compensates twice.
    #
    # Loudness is Wwise's own measurement of the active source (current language for VO), either
    # Integrated or Momentary Max. The level only holds if that matches the type Wwise normalizes
    # by, so the choice defaults to the inherited type and a mismatch is flagged.
    #
    # Sources that are not normalized count as no change. Excluded objects and sources without a
    # measurement (plugins, missing files) are left out of the average.
    #
    # Terminal preview (read-only): python jrope_compensate_makeup_for_loudness_normalization.py
    #     --print [--type integrated|momentary] [--property makeup|volume] {GUID} ...
 * Changelog:
    # 1.0 - Initial Release
    # 1.1 - Compensate against normalization inherited from a parent; no longer enables it
    # 1.2 - Write the compensation to Make-Up Gain or Voice Volume
 * To Do:
    #
'''

if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import argparse
import collections
import statistics
import sys
import traceback
import tkinter
from dataclasses import dataclass, field
from tkinter import ttk
from tkinter.messagebox import showinfo, showerror

from waapi import WaapiClient, CannotConnectToWaapiException
from jrope_helpers import raise_window, undo_begin, undo_end

CONTAINER_TYPES = ('RandomSequenceContainer', 'SwitchContainer', 'BlendContainer', 'PropertyContainer', 'ActorMixer')

# LoudnessNormalizationType enum (ak.wwise.core.object.getPropertyInfo)
INTEGRATED = 0
MOMENTARY_MAX = 1
LOUDNESS_KEY = {INTEGRATED: 'integrated', MOMENTARY_MAX: 'momentaryMax'}
TYPE_LABEL = {INTEGRATED: 'Integrated', MOMENTARY_MAX: 'Momentary Max'}

@dataclass(frozen=True)
class GainProperty:
    name: str
    label: str
    minimum: float
    maximum: float


MAKEUP_GAIN = GainProperty('MakeUpGain', 'Make-Up Gain', -96.0, 96.0)
VOICE_VOLUME = GainProperty('Volume', 'Voice Volume', -200.0, 200.0)
GAIN_PROPERTIES = (MAKEUP_GAIN, VOICE_VOLUME)


def gain_property_named(name):
    return next(p for p in GAIN_PROPERTIES if p.name == name)

UNDO_NAME = 'Compensate Gain for Loudness Normalization'

NODE_QUERY = '$ "{root}" select descendants where ' + ' or '.join(f'type = "{t}"' for t in ('Sound',) + CONTAINER_TYPES)
NODE_RETURN = ['id', 'type', 'parent.id', '@Inclusion', '@IsVoice',
               'activeSource.type', 'activeSource.originalFilePath', 'activeSource.loudness',
               '@@EnableLoudnessNormalization', '@@LoudnessNormalizationType', '@@LoudnessNormalizationTarget']
CONTAINER_RETURN = ['id', 'name', 'type'] + [f'@{p.name}' for p in GAIN_PROPERTIES]


@dataclass(frozen=True)
class Normalization:
    enabled: bool
    type: int
    target: float

    @staticmethod
    def effective_of(row):
        '''The normalization Wwise applies to this object, inherited from the nearest override.'''
        return Normalization(bool(row['@@EnableLoudnessNormalization']),
                             int(row['@@LoudnessNormalizationType']),
                             float(row['@@LoudnessNormalizationTarget']))

    def label(self):
        return f'{TYPE_LABEL[self.type]} {self.target:g}' if self.enabled else 'off'


@dataclass
class SourceCopy:
    file_key: str
    loudness: dict
    normalization: Normalization


@dataclass
class Container:
    id: str
    name: str
    gains: dict
    copies: list = field(default_factory=list)
    descendant_ids: set = field(default_factory=set)
    excluded: int = 0
    unmeasured: int = 0
    has_voice: bool = False
    nested_in: str = None


@dataclass
class Plan:
    container: Container
    gain_property: GainProperty
    current: float
    normalized_to: str = ''
    unique_sources: int = 0
    average_loudness: float = None
    change: float = 0.0
    new_value: float = None
    notes: list = field(default_factory=list)

    @property
    def applicable(self):
        return self.new_value is not None


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------

def _get(client, waql, returns):
    result = client.call('ak.wwise.core.object.get', {'waql': waql}, options={'return': returns})
    if result is None:
        # waapi-client logs the error and returns None; carrying on would look like an empty container
        raise RuntimeError(f'Wwise rejected the query:\n{waql}')
    return result['return']


def _is_excluded(node_id, container_id, nodes):
    '''True if the Sound or anything between it and the container is excluded.'''
    while node_id and node_id != container_id and node_id in nodes:
        if nodes[node_id].get('@Inclusion') is False:
            return True
        node_id = nodes[node_id].get('parent.id')
    return False


def fetch_container(client, row):
    gains = {p.name: float(row.get(f'@{p.name}') or 0.0) for p in GAIN_PROPERTIES}
    container = Container(row['id'], row['name'], gains)
    nodes = {node['id']: node for node in _get(client, NODE_QUERY.format(root=container.id), NODE_RETURN)}
    container.descendant_ids = set(nodes)
    for node in nodes.values():
        if node['type'] != 'Sound':
            continue
        if _is_excluded(node['id'], container.id, nodes):
            container.excluded += 1
            continue
        path = node.get('activeSource.originalFilePath')
        loudness = node.get('activeSource.loudness')
        if node.get('activeSource.type') != 'AudioFileSource' or not path or not loudness:
            container.unmeasured += 1
            continue
        container.has_voice |= bool(node.get('@IsVoice'))
        container.copies.append(SourceCopy(path.replace('/', '\\').lower(), loudness, Normalization.effective_of(node)))
    return container


def fetch_containers(client, guids):
    '''(containers, skipped) for the selection; skipped lists (name, reason) for non-container objects.'''
    containers, skipped = [], []
    for guid in guids:
        rows = _get(client, f'$ "{guid}"', CONTAINER_RETURN)
        if not rows:
            skipped.append((guid, 'not found'))
            continue
        row = rows[0]
        if row['type'] not in CONTAINER_TYPES:
            skipped.append((row['name'], f'{row["type"]} is not a container'))
            continue
        containers.append(fetch_container(client, row))
    for inner in containers:
        outer = next((c for c in containers if inner.id in c.descendant_ids), None)
        if outer:
            inner.nested_in = outer.name
    return containers, skipped


def current_language_name(client):
    info = client.call('ak.wwise.core.getProjectInfo', {}) or {}
    return next((lang['name'] for lang in info.get('languages', []) if lang['id'] == info.get('currentLanguageId')), '?')


# ---------------------------------------------------------------------------
# Compute
# ---------------------------------------------------------------------------

def _plural(count, noun):
    return f'{count} {noun}' + ('' if count == 1 else 's')


def inherited_type(containers):
    '''The normalization type most of the selection inherits; Integrated when nothing is normalized.'''
    types = collections.Counter(copy.normalization.type for c in containers for copy in c.copies if copy.normalization.enabled)
    return types.most_common(1)[0][0] if types else INTEGRATED


def plan_container(container, measure, gain_property):
    '''Value of `gain_property` that holds `container`'s average level now that its sources are normalized.'''
    plan = Plan(container, gain_property, container.gains[gain_property.name])
    if container.nested_in:
        plan.notes.append(f'skipped: inside selected {container.nested_in}, which already accounts for it')
        return plan

    gains_by_file, loudness_by_file = {}, {}
    settings, off_files, mismatched_types, unmeasured_files = set(), set(), set(), set()
    for copy in container.copies:
        norm = copy.normalization
        loudness = copy.loudness.get(LOUDNESS_KEY[measure])
        if not norm.enabled:
            gain = 0.0
            off_files.add(copy.file_key)
        elif loudness is None:
            unmeasured_files.add(copy.file_key)
            continue
        else:
            gain = norm.target - loudness
            settings.add(norm)
            if norm.type != measure:
                mismatched_types.add(norm.type)
        gains_by_file.setdefault(copy.file_key, []).append(gain)
        loudness_by_file[copy.file_key] = loudness

    plan.unique_sources = len(gains_by_file)
    plan.normalized_to = next(iter(settings)).label() if len(settings) == 1 else ('mixed' if settings else 'off')
    if not gains_by_file:
        plan.notes.append('skipped: no measurable sources')
        return plan
    if not settings:
        plan.notes.append('skipped: normalization is not enabled for these sources')
        return plan

    # A file reused under different normalization settings: average its copies, then count it once
    average_gain = statistics.fmean(statistics.fmean(g) for g in gains_by_file.values())
    measured = [value for value in loudness_by_file.values() if value is not None]
    plan.average_loudness = statistics.fmean(measured) if measured else None

    new_value = round(plan.current - average_gain, 1)
    if not gain_property.minimum <= new_value <= gain_property.maximum:
        plan.notes.append(f'clamped from {new_value:+.1f}')
        new_value = min(gain_property.maximum, max(gain_property.minimum, new_value))
    plan.new_value = new_value
    plan.change = round(new_value - plan.current, 1)

    if mismatched_types:
        plan.notes.append(f'Wwise normalizes by {"/".join(TYPE_LABEL[t] for t in sorted(mismatched_types))}, '
                          f'so measuring by {TYPE_LABEL[measure]} will not hold the level')
    for prop in GAIN_PROPERTIES:
        if plan.change and abs(container.gains[prop.name] - plan.change) < 0.05:
            plan.notes.append(f'current {prop.label} already equals the change: compensated before?')
    if off_files:
        plan.notes.append(f'{_plural(len(off_files), "source")} not normalized (counted as no change)')
    if container.excluded:
        plan.notes.append(f'{_plural(container.excluded, "excluded Sound")} ignored')
    if container.unmeasured or unmeasured_files:
        plan.notes.append(f'{_plural(container.unmeasured + len(unmeasured_files), "unmeasured source")} ignored')
    return plan


def plan_all(containers, measure, gain_property):
    return [plan_container(container, measure, gain_property) for container in containers]


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------

def apply_plans(client, plans):
    '''Write every applicable plan in one undo group. Returns (applied, failures).'''
    applied, failures = 0, []
    undo_begin(client)
    try:
        for plan in (p for p in plans if p.applicable):
            name = plan.gain_property.name
            args = {'object': plan.container.id, 'property': name, 'value': plan.new_value}
            if client.call('ak.wwise.core.object.setProperty', args) is None:
                failures.append(f'{plan.container.name}: Wwise refused {name} = {plan.new_value}')
            else:
                applied += 1
    finally:
        undo_end(client, UNDO_NAME)
    return applied, failures


# ---------------------------------------------------------------------------
# Presentation
# ---------------------------------------------------------------------------

COLUMNS = (('container', 'Container', 260), ('normalized', 'Normalized to', 120), ('sources', 'Unique sources', 95),
           ('loudness', 'Avg loudness', 95), ('current', 'Current', 130), ('change', 'Change', 70),
           ('new', 'New', 120), ('notes', 'Notes', 480))


def plan_row(plan):
    def db(value):
        return '' if value is None else f'{value:+.1f}'

    return (plan.container.name, plan.normalized_to, plan.unique_sources,
            '' if plan.average_loudness is None else f'{plan.average_loudness:.1f}',
            db(plan.current), db(plan.change if plan.applicable else None), db(plan.new_value),
            '; '.join(plan.notes))


def header_text(containers, language):
    text = ('Offsets each container\'s Make-Up Gain or Voice Volume by -(average normalization gain) over its '
            'unique source files, using the normalization each source inherits, so the contents keep their '
            'pre-normalization level on average. Assumes the current mix was made without normalization.')
    if any(c.has_voice for c in containers):
        text += f'\nVO sources are measured in the current language: {language}.'
    return text


def show_message(kind, message):
    root = tkinter.Tk()
    root.withdraw()
    root.attributes('-topmost', True)
    raise_window(root)
    try:
        (showerror if kind == 'error' else showinfo)(UNDO_NAME, message, parent=root)
    finally:
        root.destroy()


def run_dialog(client, containers, skipped, language):
    root = tkinter.Tk()
    root.title(UNDO_NAME)
    root.attributes('-topmost', True)
    raise_window(root)

    measure_var = tkinter.IntVar(value=inherited_type(containers))
    property_var = tkinter.StringVar(value=MAKEUP_GAIN.name)
    status_var = tkinter.StringVar()
    state = {'plans': []}

    ttk.Label(root, text=header_text(containers, language), wraplength=1200, justify='left').pack(fill='x', padx=12, pady=(12, 6))

    options = ttk.Frame(root)
    options.pack(fill='x', padx=12)
    ttk.Label(options, text='Measure loudness by:').grid(row=0, column=0, sticky='w')
    for column, measure in enumerate((INTEGRATED, MOMENTARY_MAX), start=1):
        ttk.Radiobutton(options, text=TYPE_LABEL[measure], variable=measure_var, value=measure).grid(row=0, column=column, sticky='w', padx=6)
    ttk.Label(options, text='Write compensation to:').grid(row=1, column=0, sticky='w', pady=(4, 0))
    for column, prop in enumerate(GAIN_PROPERTIES, start=1):
        ttk.Radiobutton(options, text=prop.label, variable=property_var, value=prop.name).grid(row=1, column=column, sticky='w', padx=6, pady=(4, 0))

    tree_frame = ttk.Frame(root)
    tree_frame.pack(fill='both', expand=True, padx=12, pady=8)
    tree = ttk.Treeview(tree_frame, columns=[c[0] for c in COLUMNS], show='headings', height=min(20, max(6, len(containers))))
    for key, title, width in COLUMNS:
        tree.heading(key, text=title)
        tree.column(key, width=width, anchor='w' if key in ('container', 'normalized', 'notes') else 'e', stretch=key == 'notes')
    scroll = ttk.Scrollbar(tree_frame, orient='vertical', command=tree.yview)
    tree.configure(yscrollcommand=scroll.set)
    tree.pack(side='left', fill='both', expand=True)
    scroll.pack(side='right', fill='y')

    if skipped:
        ttk.Label(root, text='Not containers, ignored: ' + ', '.join(f'{name} ({why})' for name, why in skipped),
                  wraplength=1200, justify='left').pack(fill='x', padx=12)

    buttons = ttk.Frame(root)
    buttons.pack(fill='x', padx=12, pady=(0, 12))
    ttk.Label(buttons, textvariable=status_var).pack(side='left')
    apply_button = ttk.Button(buttons, text='Apply')
    ttk.Button(buttons, text='Cancel', command=root.destroy).pack(side='right')
    apply_button.pack(side='right', padx=6)

    def refresh(*_):
        gain_property = gain_property_named(property_var.get())
        tree.heading('current', text=f'Current {gain_property.label}')
        tree.heading('new', text=f'New {gain_property.label}')
        tree.delete(*tree.get_children())
        state['plans'] = plan_all(containers, measure_var.get(), gain_property)
        for plan in state['plans']:
            tree.insert('', 'end', values=plan_row(plan))
        count = sum(p.applicable for p in state['plans'])
        status_var.set(f'{count} of {len(state["plans"])} containers will be changed.')
        apply_button.state(['!disabled'] if count else ['disabled'])

    def apply():
        applied, failures = apply_plans(client, state['plans'])
        root.destroy()
        message = f'Updated {_plural(applied, "container")}. Undo with Ctrl+Z ("{UNDO_NAME}").'
        if failures:
            show_message('error', message + '\n\nFailed:\n' + '\n'.join(failures))
        else:
            show_message('info', message)

    apply_button.configure(command=apply)
    measure_var.trace_add('write', refresh)
    property_var.trace_add('write', refresh)
    refresh()
    root.mainloop()


def print_plans(containers, skipped, measure, gain_property, language):
    print(header_text(containers, language))
    print(f'Measured by {TYPE_LABEL[measure]}, written to {gain_property.label}\n')
    plans = plan_all(containers, measure, gain_property)
    rows = [[title for _, title, _ in COLUMNS]] + [[str(v) for v in plan_row(p)] for p in plans]
    widths = [max(len(row[i]) for row in rows) for i in range(len(COLUMNS) - 1)]
    for row in rows:
        print('  '.join(cell.ljust(width) for cell, width in zip(row, widths)) + '  ' + row[-1])
    for name, why in skipped:
        print(f'ignored {name}: {why}')


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(description=UNDO_NAME)
    parser.add_argument('guids', nargs='*', help='selected container GUIDs (Wwise passes ${id})')
    parser.add_argument('--print', dest='print_only', action='store_true', help='terminal preview, changes nothing')
    parser.add_argument('--type', choices=('integrated', 'momentary'), help='--print: measurement (default: inherited type)')
    parser.add_argument('--property', choices=('makeup', 'volume'), default='makeup', help='--print: property to write')
    return parser.parse_known_args()[0]


def main():
    args = parse_args()
    if args.print_only:
        with WaapiClient() as client:
            containers, skipped = fetch_containers(client, args.guids)
            if not containers:
                print('No containers selected.')
                return 1
            measure = {'integrated': INTEGRATED, 'momentary': MOMENTARY_MAX}.get(args.type, inherited_type(containers))
            gain_property = {'makeup': MAKEUP_GAIN, 'volume': VOICE_VOLUME}[args.property]
            print_plans(containers, skipped, measure, gain_property, current_language_name(client))
        return 0

    try:
        with WaapiClient() as client:
            containers, skipped = fetch_containers(client, args.guids)
            if not containers:
                show_message('error', 'Select one or more containers (Random/Sequence, Switch, Blend, or Actor-Mixer).')
                return 1
            run_dialog(client, containers, skipped, current_language_name(client))
    except CannotConnectToWaapiException:
        show_message('error', 'Could not establish the WAAPI connection. Is the Wwise Authoring Tool running?')
    except Exception as e:
        show_message('error', f'{e}\n\n{traceback.format_exc()}')
    return 0


sys.exit(main())
