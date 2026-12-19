r'''
 * Script Name: Move Unused Originals From Report
 * Script Author: Jesse Rope
 * AI: Claude Opus 5.5
 * Wwise Version: 2025.1.8
 * Script Version: 1.1
 * About:
    # Companion to jrope_list_unused_originals.py. Reads one of its .txt reports
    # and moves every file still listed under UNUSED, plus its .akd, into
    # Originals\_unused\, recreating the folder it came from:
    #   Originals\SFX\UI\Click.wav  ->  Originals\_unused\SFX\UI\Click.wav
    # Delete a line from the report to keep that file where it is. The list
    # script never scans _unused, so parked files don't show up again.
    # Folders the move leaves empty are removed; Originals itself never is.
    #
    # Before moving it re-checks the live project: the report must come from
    # the open project's Originals folder, and any file the project references
    # now (added since the report was written) is left in place.
    #
    # Files in the whitelist (unused_originals_whitelist.txt, next to the
    # reports) are left in place even if an older report still lists them.
    #
    # A name already taken in _unused gets a numeric suffix (Click_1.wav) rather
    # than overwriting what is there.
    #
    # From a terminal: python jrope_move_unused_originals.py [report.txt]
    # With no argument it asks for the report, starting in the reports folder.
 * Changelog:
    # 1.0 - Initial Release
    # 1.1 - Whitelisted files are left in place, checked at move time.
 * To Do:
    #
'''

if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import os
import shutil
import sys
import tkinter
from datetime import datetime
from tkinter.filedialog import askopenfilename
from tkinter.messagebox import askyesno, showerror, showinfo
from waapi import WaapiClient, CannotConnectToWaapiException
from jrope_helpers import (UNUSED_ORIGINALS_DIR, WHITELIST_NAME, find_originals_dir,
                           is_whitelisted, load_whitelist, make_file_logger,
                           normalize_path, original_usage_key, raise_window,
                           referenced_original_paths)

# Must match REPORTS_DIR_NAME in jrope_list_unused_originals.py.
REPORTS_DIR_NAME = 'jrope_unused_originals_reports'

ORIGINALS_PREFIX = 'Originals: '
UNUSED_SECTION_PREFIX = '=== UNUSED'
SECTION_PREFIX = '==='


def parse_report(report_path):
    '''
    Return (originals_dir, [absolute file paths]) from a list-unused report.
    File lines sit under a "[relative dir]" header inside the UNUSED section;
    the name is everything before the tab that precedes the size.
    '''
    originals_dir = None
    files = []
    in_unused = False
    current_dir = None

    with open(report_path, encoding='utf-8') as report:
        for line_number, raw in enumerate(report, start=1):
            line = raw.rstrip('\r\n')
            stripped = line.strip()

            if originals_dir is None and line.startswith(ORIGINALS_PREFIX):
                originals_dir = line[len(ORIGINALS_PREFIX):].strip()
            elif stripped.startswith(SECTION_PREFIX):
                in_unused = stripped.startswith(UNUSED_SECTION_PREFIX)
                current_dir = None
            elif not in_unused or not stripped:
                continue
            elif stripped.startswith('[') and stripped.endswith(']'):
                current_dir = stripped[1:-1]
            elif current_dir is None:
                raise RuntimeError(f'Line {line_number} lists a file before any [folder] header:\n{stripped}')
            else:
                name = stripped.split('\t')[0].strip()
                relative = name if current_dir == '.' else os.path.join(current_dir, name)
                files.append(relative)

    if originals_dir is None:
        raise RuntimeError(f'No "{ORIGINALS_PREFIX.strip()}" line found. Is this an unused originals report?\n{report_path}')

    return originals_dir, [os.path.join(originals_dir, relative) for relative in files]


def classify(candidates, originals_dir, referenced_keys):
    '''Split report entries into (to_move, outside, now_used, already_gone).'''
    to_move, outside, now_used, gone = [], [], [], []
    unused_dir = normalize_path(os.path.join(originals_dir, UNUSED_ORIGINALS_DIR))

    for path in candidates:
        normalized = normalize_path(path)
        if (not normalized.startswith(originals_dir + os.sep)
                or normalized.startswith(unused_dir + os.sep)):
            outside.append(path)
        elif original_usage_key(normalized, originals_dir) in referenced_keys:
            now_used.append(path)
        elif not os.path.isfile(normalized):
            gone.append(path)
        else:
            # realpath gives the on-disk casing, so recreated folders keep their real names.
            to_move.append(os.path.realpath(normalized))

    return list(dict.fromkeys(to_move)), outside, now_used, gone


def free_destination(path, taken):
    '''
    `path`, or path with _1, _2... before the extension, so that neither it nor
    its .akd exists or is already claimed by this run.
    '''
    stem, extension = os.path.splitext(path)
    candidate, number = path, 0
    while any(os.path.exists(p) or os.path.normcase(p) in taken
              for p in (candidate, os.path.splitext(candidate)[0] + '.akd')):
        number += 1
        candidate = f'{stem}_{number}{extension}'
    taken.add(os.path.normcase(candidate))
    return candidate


def plan_moves(sources, originals_dir):
    '''
    [(source, destination)] for each file and its .akd. The .akd follows its
    source's final name, so a renamed Click_1.wav keeps Click_1.akd beside it.
    '''
    root = os.path.realpath(originals_dir)
    unused_root = os.path.join(root, UNUSED_ORIGINALS_DIR)
    taken = set()
    moves = []

    for source in sources:
        destination = free_destination(
            os.path.join(unused_root, os.path.relpath(source, root)), taken)
        moves.append((source, destination))

        akd = os.path.splitext(source)[0] + '.akd'
        if os.path.isfile(akd):
            akd_destination = os.path.splitext(destination)[0] + '.akd'
            taken.add(os.path.normcase(akd_destination))
            moves.append((os.path.realpath(akd), akd_destination))

    return moves


def move_files(moves):
    '''Perform the moves. Returns (moved, [(source, error)]).'''
    moved, failed = [], []
    for source, destination in moves:
        try:
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            shutil.move(source, destination)
            moved.append((source, destination))
        except OSError as error:
            failed.append((source, error))
    return moved, failed


def remove_emptied_dirs(moved_sources, originals_dir):
    '''
    Remove folders the move left empty, climbing toward Originals but never
    removing it. Only folders that held a moved file (and their parents) are
    touched; os.rmdir refuses anything that still has content.
    '''
    root = os.path.normcase(os.path.realpath(originals_dir))
    removed = []
    folders = sorted({os.path.dirname(source) for source in moved_sources},
                     key=len, reverse=True)

    for folder in folders:
        while os.path.normcase(folder) != root and os.path.normcase(folder).startswith(root + os.sep):
            try:
                os.rmdir(folder)
            except OSError:
                break
            removed.append(folder)
            folder = os.path.dirname(folder)

    return removed


def total_size(paths):
    size = 0
    for path in paths:
        try:
            size += os.path.getsize(path)
        except OSError:
            pass
    return size


def format_size(num_bytes):
    size = float(num_bytes)
    for unit in 'B', 'KB', 'MB', 'GB':
        if size < 1024.0 or unit == 'GB':
            return f'{size:.1f} {unit}'
        size /= 1024.0


def pick_report(reports_dir):
    if len(sys.argv) > 1:
        return sys.argv[1]
    raise_window(tk)
    return askopenfilename(
        parent=tk, title='Choose an unused originals report',
        initialdir=reports_dir if os.path.isdir(reports_dir) else None,
        filetypes=[('Unused originals report', '*.txt')])


def write_log_section(log, title, lines):
    log(f'\n{title} ({len(lines)})')
    for line in lines:
        log(f'  {line}')


tk = tkinter.Tk()
tk.withdraw()
tk.attributes('-topmost', True)

script_dir = os.path.dirname(os.path.realpath(__file__))
reports_dir = os.path.join(script_dir, REPORTS_DIR_NAME)
log_path = os.path.join(reports_dir, f'moved_originals_{datetime.now():%Y%m%d_%H%M%S}.log')
log = make_file_logger(log_path)

try:
    report_path = pick_report(reports_dir)
    if not report_path:
        exit(0)

    report_originals, candidates = parse_report(report_path)
    log(f'Report: {report_path}')
    log(f'Entries under UNUSED: {len(candidates)}')

    with WaapiClient() as client:
        originals_dir = find_originals_dir(client)
        if normalize_path(report_originals) != originals_dir:
            raise RuntimeError('This report is for a different Originals folder than the open project.\n\n'
                               f'Report:  {report_originals}\nProject: {originals_dir}')
        referenced_keys = {original_usage_key(p, originals_dir)
                           for p in referenced_original_paths(client)}

    to_move, outside, now_used, gone = classify(candidates, originals_dir, referenced_keys)

    # The whitelist as it is now, so files whitelisted after the report was
    # written are still left alone.
    white_files, white_folders = load_whitelist(os.path.join(reports_dir, WHITELIST_NAME),
                                                create=False)
    relative_root = os.path.realpath(originals_dir)
    whitelisted = [p for p in to_move if is_whitelisted(
        os.path.relpath(os.path.realpath(p), relative_root), white_files, white_folders)]
    whitelisted_set = set(whitelisted)
    to_move = [p for p in to_move if p not in whitelisted_set]
    moves = plan_moves(to_move, originals_dir)
    akd_count = len(moves) - len(to_move)
    unused_root = os.path.join(os.path.realpath(originals_dir), UNUSED_ORIGINALS_DIR)

    skipped_note = ''
    if whitelisted:
        skipped_note += f'\n{len(whitelisted)} whitelisted: left in place.'
    if now_used:
        skipped_note += f'\n{len(now_used)} now referenced by the project: left in place.'
    if gone:
        skipped_note += f'\n{len(gone)} already gone from disk.'
    if outside:
        skipped_note += f'\n{len(outside)} outside Originals or already in {UNUSED_ORIGINALS_DIR}: left in place.'

    if not to_move:
        raise_window(tk)
        showinfo('Move Unused Originals', 'Nothing to move.' + skipped_note)
        exit(0)

    raise_window(tk)
    proceed = askyesno(
        'Move Unused Originals',
        f'Move {len(to_move)} source files and {akd_count} .akd files '
        f'({format_size(total_size(source for source, _ in moves))}) into\n{unused_root}\n'
        f'keeping their folder structure?\n{skipped_note}\n\nReport:\n{report_path}')
    if not proceed:
        exit(0)

    moved, failed = move_files(moves)
    removed_dirs = remove_emptied_dirs([source for source, _ in moved], originals_dir)

    renamed = [f'{source}  ->  {destination}' for source, destination in moved
               if os.path.basename(destination) != os.path.basename(source)]
    write_log_section(log, 'Moved', [f'{s}  ->  {d}' for s, d in moved])
    write_log_section(log, 'Renamed to avoid a name already in _unused', renamed)
    write_log_section(log, 'Failed', [f'{s}  ({e})' for s, e in failed])
    write_log_section(log, 'Removed empty folders', removed_dirs)
    write_log_section(log, 'Left in place: now referenced by the project', now_used)
    write_log_section(log, 'Skipped: already gone', gone)
    write_log_section(log, 'Left in place: whitelisted', whitelisted)
    write_log_section(log, f'Left in place: outside Originals or already in {UNUSED_ORIGINALS_DIR}', outside)

    summary = f'Moved {len(moved)} files into\n{unused_root}'
    if renamed:
        summary += f'\n{len(renamed)} renamed to avoid overwriting a file already there.'
    if removed_dirs:
        summary += f'\nRemoved {len(removed_dirs)} folders the move left empty.'
    if failed:
        summary += f'\n{len(failed)} could not be moved (locked or in use?).'
    summary += skipped_note + f'\n\nDetails:\n{log_path}'

    raise_window(tk)
    (showerror if failed else showinfo)('Move Unused Originals', summary)

except CannotConnectToWaapiException:
    showerror('Error', 'Could not establish the WAAPI connection. Is the Wwise Authoring Tool running?')
except RuntimeError as e:
    showerror('Error', f'{e}')
except Exception as e:
    import traceback

    log(f'FAILED: {e}')
    showerror('Error', f'{e}\n\n{traceback.format_exc()}')
finally:
    tk.destroy()
