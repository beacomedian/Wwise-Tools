import os
import ctypes
from pathlib import Path

# --- Configuration ---
# Derive the Originals folder from this script's own location so the hook works
# on any checkout/drive. This file lives at
#   <WwiseProject>/Scripts/pre_soundbank_generation/jrope_hide_akd.py
# so the project root is two parents up, and Originals sits beside Scripts.
TARGET_DIR = Path(__file__).resolve().parents[2] / "Originals"

# Windows file attribute constant for "hidden"
FILE_ATTRIBUTE_HIDDEN = 0x02


def set_hidden(file_path):
    """Add the hidden attribute to a file while preserving existing attributes."""
    
    kernel32 = ctypes.windll.kernel32
    path_str = str(file_path)

    # Step 1: READ the file's current attributes before changing anything.
    # GetFileAttributesW returns an integer where each bit represents
    # a different attribute (hidden, read-only, system, etc.)
    current_attrs = kernel32.GetFileAttributesW(path_str)

    # If the file is inaccessible, Windows returns 0xFFFFFFFF (which Python
    # sees as -1 after signing). We should bail out rather than corrupt attributes.
    if current_attrs == -1:
        print(f"  WARNING: Could not read attributes for '{file_path}'")
        return

    # Step 2: Use a bitwise OR to ADD the hidden flag without disturbing
    # any other bits that are already set.
    #
    # Example with 8-bit simplified illustration:
    #   current_attrs      = 0b00000001  (read-only is set)
    #   FILE_ATTRIBUTE_HIDDEN = 0b00000010
    #   result after OR    = 0b00000011  (both bits now set)
    #
    # OR only ever turns bits ON — it never clears existing ones.
    new_attrs = current_attrs | FILE_ATTRIBUTE_HIDDEN

    # Step 3: Write the combined attributes back.
    result = kernel32.SetFileAttributesW(path_str, new_attrs)
    
    if not result:
        print(f"  WARNING: Failed to hide '{file_path}'")
    else:
        # print(f"  Hidden: '{file_path}'")
        return


def hide_akd_files(directory):
    """Find and hide all .akd files recursively under a directory."""

    # Convert the string path to a Path object.
    # Path objects are smarter than plain strings — they understand
    # file system structure and have helpful built-in methods.
    target = Path(directory)

    # Check that the directory exists before doing anything.
    # This mirrors your batch script's || error handling.
    if not target.is_dir():
        print(f"ERROR: Could not find target directory:\n  {directory}")
        print("Please verify the path exists and is accessible.")
        return  # Stop the function early, like 'exit /b 1' in your .bat

    print(f"Finding and hiding all .akd files in: {target}\n")

    # Path.rglob("*.akd") is the Python equivalent of 'for /r %%F in (*.akd)'
    # It walks the entire folder tree recursively and returns matching files.
    akd_files = list(target.rglob("*.akd"))

    if not akd_files:
        print("No .akd files found.")
        return

    for file_path in akd_files:
        set_hidden(file_path)

    print(f"\nProcess completed. {len(akd_files)} file(s) processed.")


# --- Entry point ---
# This block only runs when you execute this file directly.
# It won't run if another script imports this one — a good habit to build.
if __name__ == "__main__":
    hide_akd_files(TARGET_DIR)