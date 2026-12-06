# Pickle Patcher

Windows console tool that applies a [bsdiff](https://www.daemonology.net/bsdiff/) patch to an executable. `bspatch.exe` is embedded, so the compiled exe needs nothing else.

[![download](https://media3.giphy.com/media/v1.Y2lkPTc5MGI3NjExMTQ3dWJvM2FmbGw4aDFpeWJsdndkbGt2aHNvNXYwZWNwZGZveTg0OCZlcD12MV9pbnRlcm5hbF9naWZfYnlfaWQmY3Q9Zw/M8XjiywvziIq2cSU8k/giphy.gif)](https://github.com/honeybugserial/picklepatcher/releases/tag/latest)

**[Download Pickle Patcher](https://github.com/honeybugserial/picklepatcher/releases/tag/latest)**

## Requirements

- Windows
- Python 3.8+ with tkinter
- `pip install rich`

## Usage

```
python picklePatcher.py
```

On start, the patcher scans its own folder for `<name>.bsdiff` files with a matching `.exe` (exact, case/punctuation-insensitive, or partial name match) and offers to apply them. Otherwise it prompts for the binary and patch via file dialogs.

## Behavior

- Patch is applied to a temp file; the original is replaced only on success.
- Original is backed up as `<name>.exe.bak-orig` (`.bak-orig.2`, `.3`, … if taken). Existing files are never overwritten.
- Warns if a backup exists and the binary differs from it (likely already patched).
- If the target is locked/running, the result is saved as `<name>_patched.exe` and the original is left unchanged.
- `bspatch.exe` is extracted to a temp folder, SHA-1 verified, and removed on exit.

To revert: delete the patched exe and rename `.bak-orig` back.

## Configuration

Top of `picklePatcher.py`:

| Setting | Default | Description |
| --- | --- | --- |
| `PATCH_EXT` | `.bsdiff` | Patch file extension |
| `BACKUP_SUFFIX` | `.bak-orig` | Backup suffix |
| `PATCH_IN_PLACE` | `True` | `False` writes `<name>_patched.exe` and leaves the original untouched (no backup) |
| `OUTPUT_SUFFIX` | `_patched` | Output suffix when not patching in place |

## Creating a patch

```
bsdiff original.exe modified.exe name.bsdiff
```

A patch only applies to the exact file it was generated from.

## Building

```
pyinstaller --onefile --console --collect-submodules rich picklePatcher.py
```

`unwrap_bspatch_exe.py` must be in the same folder; it is bundled via import.

## Updating the embedded bspatch

```
python wrapUP.py path\to\bspatch.exe -t Windows
```

Replace `unwrap_bspatch_exe.py` with the generated file.

## Credits

- [bsdiff/bspatch](https://www.daemonology.net/bsdiff/) — Colin Percival
- [wrapin-py](https://github.com/DK26/wrapin-py) — David Krasnitsky
- [rich](https://github.com/Textualize/rich) — Textualize

## License

<!-- TODO -->
