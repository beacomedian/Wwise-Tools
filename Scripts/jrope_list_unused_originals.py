r'''
 * Script Name: List Unused Originals
 * Script Author: Jesse Rope
 * AI: Claude Opus 5
 * Wwise Version: 2025.1.8
 * Script Version: 1.1
 * About:
    # Reports every source file under Originals\ that no AudioFileSource in the
    # project points at. Read-only -- it writes a .txt report and deletes nothing.
    #
    # Three sections in the report:
    #   UNUSED          - on disk, referenced by nothing
    #   MISSING         - referenced by the project, not on disk
    #   (summary)       - counts and reclaimable size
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


def write_report(report_path, originals_dir, unused, missing, on_disk_count, referenced_count):
    unused_bytes = sum(file_size(p) for p in unused)
    akd_bytes = sum(companion_akd_size(p) for p in unused)

    with open(report_path, 'w', encoding='utf-8') as report:
        report.write('UNUSED ORIGINALS REPORT\n')
        report.write(f'Generated: {datetime.now():%Y-%m-%d %H:%M:%S}\n')
        report.write(f'Originals: {os.path.realpath(originals_dir)}\n\n')
        report.write(f'Source files on disk:        {on_disk_count}\n')
        report.write(f'Referenced by the project:   {referenced_count}\n')
        report.write(f'Unused:                      {len(unused)}\n')
        report.write(f'Referenced but missing:      {len(missing)}\n')
        report.write(f'Reclaimable:                 {format_size(unused_bytes)} '
                     f'(+ {format_size(akd_bytes)} of companion .akd files)\n')
        report.write('\nPaths are relative to the Originals folder.\n')
        report.write('To keep a file, delete its line below, save, then run\n'
                     '"Move Unused Originals From Report". Every file still listed under\n'
                     f'UNUSED, and its .akd, moves into Originals\\{UNUSED_ORIGINALS_DIR}\\ '
                     'in the same folder structure.\n')

        report.write(f'\n\n=== UNUSED ({len(unused)}) ===\n')
        # Paths are normcased (lowercase) for matching; show the on-disk casing.
        # Grouped by folder, with files directly in Originals ([.]) first.
        display_root = os.path.realpath(originals_dir)
        displayed = sorted(
            ((os.path.relpath(os.path.realpath(path), display_root), path) for path in unused),
            key=lambda item: (os.path.dirname(item[0]).casefold(), item[0].casefold()))
        current_dir = None
        for relative, path in displayed:
            directory = os.path.dirname(relative) or '.'
            if directory != current_dir:
                current_dir = directory
                report.write(f'\n[{directory}]\n')
            report.write(f'  {os.path.basename(relative)}\t{format_size(file_size(path))}\n')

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

        on_disk_set = set(on_disk)
        missing = sorted(p for p in referenced if p not in on_disk_set)

        os.makedirs(reports_dir, exist_ok=True)
        unused_bytes, akd_bytes = write_report(
            report_path, originals_dir, unused, missing, len(on_disk), len(referenced))

        log(f'Unused: {len(unused)}, missing: {len(missing)}')
        log(f'Report written to {report_path}')

        summary = (f'{len(unused)} of {len(on_disk)} source files are unused.\n\n'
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
