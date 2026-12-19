r'''
 * Script Name: List Unused Originals
 * Script Author: Jesse Rope
 * AI: Claude Opus 5
 * Wwise Version: 2025.1.8
 * Script Version: 1.2
 * About:
    # Reports every source file under Originals\ that no AudioFileSource in the
    # project points at. Read-only -- it writes a .txt report and deletes nothing.
    #
    # Sections in the report:
    #   UNUSED          - on disk, referenced by nothing
    #   WHITELISTED     - unused, but kept out of UNUSED by the whitelist
    #   MISSING         - referenced by the project, not on disk
    #   (summary)       - counts and reclaimable size
    #
    # Whitelist: unused_originals_whitelist.txt in the reports folder (created on
    # the first run). Paste lines from a report into it to stop them being listed.
    #
    # Voices are matched per-language-relative-path: WAAPI reports the path for
    # one language only, so Originals\Voices\<lang>\Foo.wav counts as used for
    # every <lang> as soon as any language's copy is referenced. Without that,
    # 12 of the 13 localized copies of every line would be reported as unused.
 * Changelog:
    # 1.0 - Initial Release
    # 1.1 - Report explains how to drive jrope_move_unused_originals.py, and
    #       Originals\_unused (where that script parks files) is never scanned.
    #       Originals lookup moved into jrope_helpers to share with it.
    # 1.2 - Whitelist file for unused originals to ignore in future reports.
 * To Do:
    #
'''

if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import os
import tkinter
from tkinter.messagebox import showinfo, showerror
from waapi import WaapiClient, CannotConnectToWaapiException
from jrope_helpers import (UNUSED_ORIGINALS_DIR, find_originals_dir, make_file_logger,
                           normalize_path, original_usage_key, raise_window,
                           referenced_original_paths)

from datetime import datetime

# Extensions treated as source media. .akd files are Wwise analysis sidecars, not
# sources -- they are counted alongside the wav they belong to, never listed alone.
SOURCE_EXTENSIONS = {'.wav', '.mp3', '.m4a', '.flac', '.ogg', '.aif', '.aiff', '.wem'}

# Subfolders of Originals that hold no authored sources, including the folder
# jrope_move_unused_originals.py parks unused files in.
SKIPPED_TOP_LEVEL_DIRS = {'plugins', UNUSED_ORIGINALS_DIR.casefold()}

REPORTS_DIR_NAME = 'jrope_unused_originals_reports'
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


def load_whitelist(path):
    '''(files, folders) to ignore, as casefolded paths relative to Originals.
    Creates the file with instructions if it doesn't exist yet.'''
    if not os.path.exists(path):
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


def scan_originals(originals_dir) -> list:
    """All source-media files on disk under Originals, skipping non-source folders."""
    files = []

    for dirpath, dirnames, filenames in os.walk(originals_dir):
        if normalize_path(dirpath) == originals_dir:
            dirnames[:] = [d for d in dirnames if d.casefold() not in SKIPPED_TOP_LEVEL_DIRS]

        for filename in filenames:
            if os.path.splitext(filename)[1].casefold() in SOURCE_EXTENSIONS:
                files.append(normalize_path(os.path.join(dirpath, filename)))

    return files


def file_size(path) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def companion_akd_size(path) -> int:
    return file_size(os.path.splitext(path)[0] + '.akd')


def format_size(num_bytes) -> str:
    size = float(num_bytes)
    for unit in 'B', 'KB', 'MB', 'GB':
        if size < 1024.0 or unit == 'GB':
            return f'{size:.1f} {unit}'
        size /= 1024.0


def write_grouped(report, paths, originals_dir):
    '''One "[relative dir]" header per folder, then its files with sizes. Paths are
    normcased for matching; this shows the on-disk casing, [.] (Originals itself)
    first.'''
    display_root = os.path.realpath(originals_dir)
    displayed = sorted(
        ((os.path.relpath(os.path.realpath(path), display_root), path) for path in paths),
        key=lambda item: (os.path.dirname(item[0]).casefold(), item[0].casefold()))
    current_dir = None
    for relative, path in displayed:
        directory = os.path.dirname(relative) or '.'
        if directory != current_dir:
            current_dir = directory
            report.write(f'\n[{directory}]\n')
        report.write(f'  {os.path.basename(relative)}\t{format_size(file_size(path))}\n')


def write_report(report_path, originals_dir, unused, whitelisted, missing, on_disk_count,
                 referenced_count, whitelist_path):
    unused_bytes = sum(file_size(p) for p in unused)
    akd_bytes = sum(companion_akd_size(p) for p in unused)

    with open(report_path, 'w', encoding='utf-8') as report:
        report.write('UNUSED ORIGINALS REPORT\n')
        report.write(f'Generated: {datetime.now():%Y-%m-%d %H:%M:%S}\n')
        report.write(f'Originals: {os.path.realpath(originals_dir)}\n\n')
        report.write(f'Source files on disk:        {on_disk_count}\n')
        report.write(f'Referenced by the project:   {referenced_count}\n')
        report.write(f'Unused:                      {len(unused)}\n')
        report.write(f'Whitelisted (not listed):    {len(whitelisted)}\n')
        report.write(f'Referenced but missing:      {len(missing)}\n')
        report.write(f'Reclaimable:                 {format_size(unused_bytes)} '
                     f'(+ {format_size(akd_bytes)} of companion .akd files)\n')
        report.write('\nPaths are relative to the Originals folder.\n')
        report.write('To keep a file, delete its line below, save, then run\n'
                     '"Move Unused Originals From Report". Every file still listed under\n'
                     f'UNUSED, and its .akd, moves into Originals\\{UNUSED_ORIGINALS_DIR}\\ '
                     'in the same folder structure.\n')
        report.write('To ignore files in future reports, paste their lines (with their\n'
                     f'[folder] line) into the whitelist:\n{whitelist_path}\n')

        report.write(f'\n\n=== UNUSED ({len(unused)}) ===\n')
        write_grouped(report, unused, originals_dir)

        report.write(f'\n\n=== WHITELISTED, NOT MOVED ({len(whitelisted)}) ===\n')
        if not whitelisted:
            report.write('\n  (none)\n')
        write_grouped(report, whitelisted, originals_dir)

        report.write(f'\n\n=== REFERENCED BUT MISSING ON DISK ({len(missing)}) ===\n')
        if not missing:
            report.write('\n  (none)\n')
        for path in missing:
            report.write(f'  {path}\n')

    return unused_bytes, akd_bytes


tk = tkinter.Tk()
tk.withdraw()
tk.attributes('-topmost', True)

script_dir = os.path.dirname(os.path.realpath(__file__))
reports_dir = os.path.join(script_dir, REPORTS_DIR_NAME)
timestamp = f'{datetime.now():%Y%m%d_%H%M%S}'
report_path = os.path.join(reports_dir, f'unused_originals_{timestamp}.txt')
whitelist_path = os.path.join(reports_dir, WHITELIST_NAME)
log = make_file_logger(os.path.join(reports_dir, f'unused_originals_{timestamp}.log'))

try:
    with WaapiClient() as client:
        log('Connected to WAAPI')

        originals_dir = find_originals_dir(client)
        log(f'Originals folder: {originals_dir}')

        referenced = referenced_original_paths(client)
        log(f'AudioFileSource references: {len(referenced)}')

        referenced_keys = {original_usage_key(p, originals_dir) for p in referenced}

        on_disk = scan_originals(originals_dir)
        log(f'Source files on disk: {len(on_disk)}')

        unused = sorted(p for p in on_disk
                        if original_usage_key(p, originals_dir) not in referenced_keys)

        os.makedirs(reports_dir, exist_ok=True)
        white_files, white_folders = load_whitelist(whitelist_path)
        relative_root = os.path.realpath(originals_dir)
        whitelisted = [p for p in unused if is_whitelisted(
            os.path.relpath(os.path.realpath(p), relative_root), white_files, white_folders)]
        whitelisted_set = set(whitelisted)
        unused = [p for p in unused if p not in whitelisted_set]
        log(f'Whitelist: {len(white_files)} file(s), {len(white_folders)} folder(s); '
            f'{len(whitelisted)} unused file(s) whitelisted')

        on_disk_set = set(on_disk)
        missing = sorted(p for p in referenced if p not in on_disk_set)

        unused_bytes, akd_bytes = write_report(
            report_path, originals_dir, unused, whitelisted, missing, len(on_disk),
            len(referenced), whitelist_path)

        log(f'Unused: {len(unused)}, missing: {len(missing)}')
        log(f'Report written to {report_path}')

        summary = (f'{len(unused)} of {len(on_disk)} source files are unused'
                   f'{f" ({len(whitelisted)} more whitelisted)" if whitelisted else ""}.\n\n'
                   f'Reclaimable: {format_size(unused_bytes)}\n'
                   f'Companion .akd files: {format_size(akd_bytes)}\n'
                   f'Referenced but missing on disk: {len(missing)}\n\n'
                   f'Report:\n{report_path}')

        raise_window(tk)
        showinfo('Unused Originals', summary)

        try:
            os.startfile(report_path)
        except OSError:
            pass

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
