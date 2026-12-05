# Project settings: .print-check.json

Put this file in the project root. The script uses the nearest one found by
searching up from the first input, or the file given with `--config`.
Command-line options override it.

```json
{
  "layer_height": 0.2,
  "nozzle": 0.4,
  "line_width": 0.45,
  "min_wall": 1.6,
  "min_floor": 0.6,
  "overhang_angle": 45,
  "max_bridge": 10,
  "max_cantilever": 1.0,
  "orca": {
    "printer": "Voron 2.4 350 Revo 0.4 HF brass nozzle",
    "process": "0.20mm Standard @Voron 2.4 350 Revo 0.4 HF",
    "filament": "Bambu ABS White @ X1C 0.4"
  }
}
```

Every key is optional; missing ones use the defaults in `checks.md`.

`orca` keys:

| Key | Meaning |
|---|---|
| `printer`, `process`, `filament` | Preset names as Orca shows them, or paths to JSON files |
| `exe` | Path to the Orca executable, when it is not found automatically |
| `datadir` | Orca's data folder, when it is not in the standard place |
| `enabled` | `false` to skip the Orca step for this project |

Keep `layer_height` equal to the process preset's layer height, and `nozzle`
equal to the printer's, so both halves of the check agree.

Commit the file. Add the report folder to `.gitignore`.
