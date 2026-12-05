---
name: print-check
description: Check 3D-printable parts (STL, 3MF, OBJ) for FDM printing problems and write an HTML report. Finds floating islands, cantilevers and mid-air ledges, long bridges, walls and floors too thin to print, and broken meshes, then optionally slices each part with the OrcaSlicer command line as a final check. Use after exporting printable parts from CAD (SolidCraft, Fusion 360 or any other), before handing STLs to the user or committing them, when the user asks whether a part will print, asks for a print or printability check, or reports a part that printed badly.
---

# Print check

Slices each part into layers and checks every layer against the one below it,
the way a slicer sees the part. Then, when OrcaSlicer is installed, slices it
for real with the user's own printer presets and reports Orca's warnings,
print time and filament use.

The two halves catch different things. Orca will slice a 0.3 mm wall without a
warning; the layer checks will not. Orca catches problems specific to the
printer profile that the geometry checks know nothing about. Run both.

## Skill root

Bundled files live in `~/.claude/skills/print-check/`. Paths below are
relative to it; expand them to the full path in shell commands. If the skill
was installed into a project's `.claude/skills/` instead, use that directory.

## Workflow

1. **Get the files in print orientation.** The check assumes Z is up and the
   print face is at the bottom. Export from CAD laid on the print face (in
   SolidCraft: `body.print_face`, then export with `lay_on_print_faces`). A
   part floating above Z 0 is moved down and noted. A part in the wrong
   orientation gives wrong results.

2. **Find the settings.** The script reads the nearest `.print-check.json`,
   searching up from the first input. If there is none and the user wants the
   Orca check, list their presets and ask which printer, process and filament
   they print with:

   ```bash
   bash ~/.claude/skills/print-check/scripts/run.sh --list-orca-presets
   ```

   Offer to save the answer as `.print-check.json` in the project root
   (format in `references/config.md`), so later runs need no flags. A process
   preset's layer height should match `layer_height`.

3. **Run it.**

   ```bash
   bash ~/.claude/skills/print-check/scripts/run.sh STLs --report reports/print-check.html
   ```

   Inputs are files, folders or globs. The first run creates a virtual
   environment and installs `scripts/requirements.txt`, which needs internet
   access and takes a minute. Say so before running it. Pass `--no-orca` to
   skip the slicer, and `--help` for every option.

4. **Read the JSON, not the HTML.** The run writes `<report>.json` next to the
   HTML. Read it for the findings; the HTML is for the user.

5. **Report to the user.** Give the path to the HTML report and offer to open
   it (`start "" <path>` on Windows, `open` on macOS). Summarise per part:
   result, each fail and warn with its measurement and height, and the Orca
   result. Refer to findings by their number in the report (`arm#2`), so you
   and the user mean the same spot.

6. **Fix and re-run.** Re-run after every change to a part. Never hand over a
   part with a `fail` without the user's agreement. Explain each `warn` and
   let the user decide. `info` items are context, such as a normal 6 mm bridge.

## Results

| Result | Meaning |
|---|---|
| `fail` | Will not print as designed: a floating island, a cantilever over twice the limit, a wall under two nozzle widths, a broken mesh, or Orca refusing to slice. |
| `warn` | Likely to print badly: a wall under the minimum, a cantilever over the limit, a bridge over the limit, a thin floor, or an Orca warning. |
| `info` | Worth knowing, not a problem: bridges between 3 mm and the limit. |

Exit code: 0 all pass, 1 any warning, 2 any failure, 3 the check could not run.

## Before trusting a pass

A pass means none of the checks below found anything. It does not prove the
part prints well: strength, warping, adhesion, dimensional accuracy and
anything specific to the material are out of scope. Read
`references/checks.md` for how each check works and its known limits before
explaining a surprising result. Read `references/orca.md` when the Orca step is
skipped, fails, or reports something unexpected.

If a check reports `Check could not run`, results for that part are
incomplete. Fix the cause and run again; never report that part as passing.
