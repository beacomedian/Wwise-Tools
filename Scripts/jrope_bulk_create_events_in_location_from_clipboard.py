'''
 * Name: Create Events from Clipboard
 * Author: Jesse Rope
 * AI: Claude
 * Wwise: 2025.1.8
 * Script Version: 1.1
 * About:
    # Reads newline-separated names from the clipboard and creates one Event
    # per name, parented under the single object you ran the script on.
    # If any names already exist under the target, asks whether to skip the
    # existing ones or create duplicates with trailing numbers.
    # JROPE uses this workflow to create new UI actions from a spreadsheet
 * Changelog:
    # 1.0 - Initial Release
    # 1.1 - Detect existing names; prompt to skip or create numbered duplicates
'''

if __name__ != '__main__':
    print(f'error: {__file__} should not be imported, aborting script')
    exit(1)

import tkinter
from tkinter.messagebox import showinfo, showerror, askyesno
from waapi import WaapiClient, CannotConnectToWaapiException

# Object types that can legitimately parent an Event in the Events hierarchy.
VALID_PARENT_TYPES = {'WorkUnit', 'Folder'}


def ask_duplicate_policy(parent_name, names, duplicates):
    '''Modal 3-button prompt. Returns 'skip', 'rename', or 'cancel'.'''
    # A dict is used so the inner button callbacks can write back the choice
    # (a nested function can read an enclosing variable but not rebind it).
    choice = {'value': 'cancel'}  # default if the window is closed with [X]

    dialog = tkinter.Toplevel()
    dialog.title('Duplicate names found')
    dialog.resizable(False, False)

    preview = '\n'.join(duplicates[:15])
    if len(duplicates) > 15:
        preview += f'\n...and {len(duplicates) - 15} more'

    new_count = len(names) - len(duplicates)
    message = (f'{len(duplicates)} of your {len(names)} name(s) already exist '
               f'under "{parent_name}":\n\n'
               f'{preview}\n\n'
               f'Skip existing  ->  create only the {new_count} new name(s).\n'
               f'Create with numbers  ->  create all {len(names)}, '
               f'adding _01 etc. to the duplicates.')
    tkinter.Label(dialog, text=message, justify='left', padx=20, pady=15).pack()

    def choose(value):
        choice['value'] = value
        dialog.destroy()

    row = tkinter.Frame(dialog)
    row.pack(pady=(0, 15))
    tkinter.Button(row, text='Skip existing', width=16,
                   command=lambda: choose('skip')).pack(side='left', padx=5)
    tkinter.Button(row, text='Create with numbers', width=20,
                   command=lambda: choose('rename')).pack(side='left', padx=5)
    tkinter.Button(row, text='Cancel', width=10,
                   command=lambda: choose('cancel')).pack(side='left', padx=5)

    dialog.grab_set()      # make the dialog modal
    dialog.wait_window()   # block here until the dialog is destroyed
    return choice['value']


tk = tkinter.Tk()
tk.withdraw()

try:
    # --- Read and clean the clipboard ---------------------------------------
    # clipboard_get() raises TclError if the clipboard is empty or non-text,
    # so we treat that as "no names".
    try:
        clipboard = tk.clipboard_get()
    except tkinter.TclError:
        clipboard = ''

    # Split into lines, trim whitespace, drop blanks, and de-duplicate. The
    # dedupe is case-insensitive because Wwise treats sibling names that way,
    # but we keep the original casing of the first occurrence.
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
                 'Copy a list of names (one per line) and try again.')
        exit(0)

    with WaapiClient() as client:

        # --- Find the single object to parent the new events under ----------
        selection = client.call(
            'ak.wwise.ui.getSelectedObjects',
            options={'return': ['id', 'name', 'type', 'path']}
        )
        selected = selection.get('objects', [])

        if len(selected) != 1:
            showerror('Selection error',
                      f'Select exactly one parent object first '
                      f'(you currently have {len(selected)} selected).')
            exit(0)

        parent = selected[0]
        if parent['type'] not in VALID_PARENT_TYPES:
            showerror('Selection error',
                      f'"{parent["name"]}" is a {parent["type"]}.\n\n'
                      f'Please select a Work Unit or Folder in the Events hierarchy.')
            exit(0)

        # --- Detect names that already exist under the target ---------------
        # WAQL is cleaner than fetching everything and filtering in Python.
        existing = client.call('ak.wwise.core.object.get', {
            'waql': f'from object "{parent["id"]}" select children'
        }, options={'return': ['name']})
        existing_lower = {obj['name'].lower() for obj in existing.get('return', [])}

        duplicates = [name for name in names if name.lower() in existing_lower]

        # --- Decide the plan -------------------------------------------------
        # conflict_policy is what we hand to object.create:
        #   'fail'   -> error out on a clash (used when we expect none)
        #   'rename' -> let Wwise append _01, _02, ...
        skipped = []
        if duplicates:
            policy = ask_duplicate_policy(parent['name'], names, duplicates)

            if policy == 'cancel':
                exit(0)
            elif policy == 'skip':
                skipped = list(duplicates)
                names = [n for n in names if n.lower() not in existing_lower]
                conflict_policy = 'fail'
            else:  # 'rename'
                conflict_policy = 'rename'
        else:
            # No clashes: confirm as normal, and fail loudly on any surprise.
            if not askyesno('Create events?',
                            f'Create {len(names)} event(s) under:\n'
                            f'{parent["path"]}\n\nProceed?'):
                exit(0)
            conflict_policy = 'fail'

        if not names:
            showinfo('Nothing to do',
                     'All of those names already exist under the target, '
                     'so there is nothing new to create.')
            exit(0)

        # --- Create the events inside a single undo group -------------------
        requested_lower = {n.lower() for n in names}
        client.call('ak.wwise.core.undo.beginGroup')
        created = []
        failed = []
        try:
            for name in names:
                try:
                    result = client.call('ak.wwise.core.object.create', {
                        'parent': parent['id'],
                        'type': 'Event',
                        'name': name,
                        'onNameConflict': conflict_policy,
                    })
                    # Capture the name Wwise actually used, so a rename shows up
                    # correctly in the report.
                    created.append(result['name'])
                except Exception as item_error:
                    failed.append(f'{name}  ->  {item_error}')
        except Exception:
            client.call('ak.wwise.core.undo.cancelGroup')
            raise
        else:
            if created:
                client.call('ak.wwise.core.undo.endGroup',
                            {'displayName': 'Create Events from Clipboard'})
            else:
                client.call('ak.wwise.core.undo.cancelGroup')

        # --- Report ---------------------------------------------------------
        report = [f'Created {len(created)} event(s) under {parent["name"]}.']

        if skipped:
            report.append(f'\nSkipped {len(skipped)} existing:\n' + '\n'.join(skipped))

        renamed = [c for c in created if c.lower() not in requested_lower]
        if renamed:
            report.append('\nCreated with trailing numbers:\n' + '\n'.join(renamed))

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