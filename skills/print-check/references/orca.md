# OrcaSlicer check

Load this when the Orca step is skipped, fails, or reports something unexpected.

## What it does

Each single-part STL is copied to a temporary folder and sliced with:

```
orca-slicer --datadir <data folder> --debug 4 --slice 0
            --load-settings "<printer.json>;<process.json>"
            [--load-filaments <filament.json>]
            --outputdir <tmp>/out <model.stl>
```

The script then reads:

- the exit code (non-zero, or no G-code, is a `fail`);
- console lines mentioning an error;
- the debug log Orca writes in the working folder: status messages with a
  warning type, and lines about floating regions, empty layers, support being
  necessary, or the model being outside the bed;
- the G-code header: estimated time, layers, filament length, volume and
  weight, and the preset names actually used.

Multi-part 3MF files and multi-body inputs are checked by the geometry checks
but not sliced.

## Finding Orca

In order: `--orca-exe`, the `ORCA_SLICER` environment variable, `PATH`, then
the standard install folders (`C:\Program Files\OrcaSlicer\orca-slicer.exe`,
`%LOCALAPPDATA%\Programs\OrcaSlicer`, `/Applications/OrcaSlicer.app`,
`/usr/bin`). If none is found, the step is skipped and the report says so.

The data folder (`%APPDATA%\OrcaSlicer`, `~/Library/Application
Support/OrcaSlicer`, `~/.config/OrcaSlicer`, or `--orca-datadir`) must be
passed with `--datadir`. Without it Orca cannot find its system presets and
fails with `can not resolve preset ... "system"`.

## Presets

Preset names resolve to the user's saved presets in
`<datadir>/user/<id>/<machine|process|filament>/<name>.json`. A full path to a
JSON file also works. Run `--list-orca-presets` to see the names.

User presets store only their differences from a system preset (`inherits`).
Orca resolves that itself when given `--datadir`. In recent versions the
system presets are packed in `.opc` files, not plain JSON, so the script
cannot load a system preset by name: only presets the user has saved
themselves. To use a system preset, save it as a user preset in Orca first.

Without a filament preset Orca uses its default (PLA) and reports zero grams.
Pass the user's real filament for accurate weight and temperature-dependent
behaviour. A filament saved for a different printer is accepted.

## What Orca does and does not catch

Catches: floating regions, empty layers, a model off the bed, slicing
failures, and anything profile-specific such as the plate size.

Does not catch: thin walls. In testing, Orca sliced a 0.5 mm fin and an arm
whose counterbore wall was 0.26 mm thick without a single warning; that wall
broke when printed. It also prints short mid-air ledges as bridges without
comment. That is why the geometry checks run first.

## Windows notes

`orca-slicer.exe` is a GUI-subsystem program. `--help` prints nothing, but
errors still reach the console, and the run's exit code is reliable. A slice
of a small part takes 2 to 4 seconds.
