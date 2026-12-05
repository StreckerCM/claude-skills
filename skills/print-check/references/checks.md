# How the checks work

Load this when a result needs explaining, a threshold needs changing, or a
pass looks too good.

## Layers

The mesh is cut with a horizontal plane at the middle of every layer
(`layer_height`, default 0.2 mm). Each cut becomes a set of polygons with
holes, using trimesh and shapely. Every geometry check below works on those
polygons, which is how a slicer sees the part.

A layer that cannot be cut is reported as a `Check could not run` failure.
It is never treated as empty, because an empty layer would make every check
above it pass. This was a real bug in the first version: a missing package
made every layer empty and every part passed.

## Support: islands, cantilevers and bridges

For each layer, the supported area is the layer below grown by the overhang
allowance: `layer_height x tan(overhang_angle)`, which is 0.2 mm at the default
45 degrees. Whatever is left of the current layer outside that is
unsupported. Pieces smaller than a quarter of a line width squared, or thinner
than half a line, are ignored as facet noise.

Each unsupported piece is classified:

| Kind | Test | Result |
|---|---|---|
| Island | Touches no supported material at all | `fail` (`warn` under 0.1 mm²) |
| Cantilever | From the point farthest from support, a ray pointing away from the nearest support leaves the piece through a free edge | Length from support to that edge: `warn` over `max_cantilever` (1 mm), `fail` over twice that |
| Bridge | That ray leaves through supported material | Span between the two anchors: `info` over 3 mm, `warn` over `max_bridge` (10 mm), `fail` over twice that |

Pieces whose farthest point is within one line width of support are normal
overhangs and are not reported.

Known limits:

- A ledge anchored on three sides, such as a pocket's end wall, is usually
  reported as a cantilever, while a slicer prints it as a bridge. Treat that
  as a warning to look, not a certain failure.
- The tops of round horizontal holes show up as very short bridges and are
  filtered out below 3 mm. Larger holes appear as `info` bridges, which is
  correct.

## Thin walls

For each layer, a morphological opening removes every feature narrower than
`min_wall` (default 1.6 mm, four lines of a 0.4 mm nozzle). Each removed region
is a candidate. Its width is the thinnest neck: the smallest opening radius, in
0.05 mm steps, whose removal takes a real area out of the region, times two.

Measuring the widest point of the removed region instead overstates the
width, because the region also holds the corners where the thin wall meets
thicker material. That method reported a 0.26 mm wall as 1.54 mm. The
thinnest-neck method reports it as 0.3 mm.

- `fail` under two nozzle widths (0.8 mm): one or two lines, no infill.
- `warn` under `min_wall`.
- Walls within 0.05 mm of `min_wall` pass, to absorb the sampling step.
- Short, chunky regions where two walls meet at an angle are skipped as
  corner residue.

## Thin floors and roofs

For each horizontal face that is not on the bed or the top, a ray is cast
straight into the part. The distance to the opposite surface is the skin
thickness. `warn` under `min_floor` (default 0.6 mm, three layers), `fail`
under two layers.

## Mesh integrity

The mesh must be watertight, have consistent winding and enclose a positive
volume. A failure here means a slicer has to guess at the inside, so every
other result is suspect.

## Validation

These results were checked against parts with known answers. Re-run them after
changing a check.

| Part | Expected | Got |
|---|---|---|
| Arm printed with a 0.26 mm counterbore wall, which broke | Thin wall `fail` | `fail`, width 0.3 mm, on both counterbores |
| Same arm, 1.0 mm rear walls | Thin wall `warn` | `warn`, 1.1 mm |
| Tray printed standing up, pocket starting in mid-air | Cantilevers at the three spots the slicer showed | Three `fail` cantilevers at those heights |
| Block floating above a base | Island | `fail`; Orca also refused it |
| 0.5 mm fin | Thin wall | `fail`; Orca sliced it with no warning |
| Corrected arm | Clean | `pass`, one `info` 6.6 mm bridge |

## Thresholds

All are options and `.print-check.json` keys. Change them to match the
printer and nozzle: for a 0.6 mm nozzle, raise `nozzle`, `line_width` and
`min_wall` (four lines is about 2.4 mm).

| Key | Default | Meaning |
|---|---|---|
| `layer_height` | 0.2 | Slice spacing, mm |
| `nozzle` | 0.4 | Nozzle diameter, mm |
| `line_width` | 0.45 | Extrusion width, mm |
| `min_wall` | 1.6 | Narrowest acceptable wall, mm |
| `min_floor` | 0.6 | Thinnest acceptable horizontal skin, mm |
| `overhang_angle` | 45 | Steepest unsupported overhang, degrees from vertical |
| `max_bridge` | 10 | Longest acceptable bridge, mm |
| `max_cantilever` | 1.0 | Longest acceptable flat cantilever, mm |
