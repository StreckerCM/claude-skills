#!/usr/bin/env python3
"""Printability check for FDM parts.

Reads STL, 3MF or OBJ files that are already in print orientation (Z up, the
face to print on at the bottom), slices them into layers, and reports:

- mesh integrity (watertight, consistent winding, positive volume)
- floating islands: material in a layer with nothing under it
- cantilevers: flat ledges that stick out from one side into mid-air
- bridges: spans anchored on two sides, with their length
- thin walls: features in a layer narrower than the minimum wall
- thin floors and roofs: horizontal skins thinner than the minimum

Optionally slices each part with the OrcaSlicer command line and reports its
exit status, warnings and print statistics.

Writes an HTML report for people, a JSON report for tools, and a summary to
the terminal. Exit code: 0 all pass, 1 a warning, 2 a failure, 3 an error.
"""
from __future__ import annotations

import argparse
import base64
import datetime as _dt
import glob
import html
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field, asdict
from pathlib import Path

try:
    import numpy as np
    import shapely
    import trimesh
    from shapely.geometry import LineString, MultiPolygon, Point, Polygon
    from shapely.ops import linemerge, nearest_points, unary_union
except ImportError as exc:  # pragma: no cover - reported to the user
    sys.stderr.write(
        f"print_check: missing dependency ({exc}). Run it through scripts/run.sh, "
        "which creates the virtual environment, or install scripts/requirements.txt.\n"
    )
    sys.exit(3)

SEVERITY_ORDER = {"pass": 0, "info": 0, "warn": 1, "fail": 2}

DEFAULTS = {
    "layer_height": 0.2,
    "nozzle": 0.4,
    "line_width": 0.45,
    "min_wall": 1.6,
    "min_floor": 0.6,
    "overhang_angle": 45.0,
    "max_bridge": 10.0,
    "max_cantilever": 1.0,
}

KIND_TEXT = {
    "island": (
        "Floating island",
        "Material in this layer has nothing under it, so it would be printed in mid-air.",
        "Add support material under it, split the part so it prints flat, or reorient it.",
    ),
    "cantilever": (
        "Cantilever ledge",
        "A flat ledge sticks out from one side with nothing under it.",
        "Add a 45 degree chamfer or gusset under it, shorten it, or split the part.",
    ),
    "bridge": (
        "Bridge",
        "A span anchored on two sides with nothing under it. Slicers print these as bridges.",
        "Short bridges are normal. For long ones, shorten the span, add a rib, or reorient.",
    ),
    "thin_wall": (
        "Thin wall",
        "A feature in this layer is narrower than the minimum wall, so it gets few or no perimeters.",
        "Thicken the wall, move the hole or pocket away from the edge, or enlarge the body around it.",
    ),
    "thin_floor": (
        "Thin floor or roof",
        "A horizontal skin is thinner than the minimum floor, so it gets too few solid layers.",
        "Thicken it to at least the minimum floor, or accept that it may be weak or show gaps.",
    ),
    "integrity": (
        "Mesh problem",
        "The mesh is not a clean closed solid, so slicers may guess at its inside.",
        "Re-export from CAD, or repair it (for example in PrusaSlicer, Orca or MeshLab).",
    ),
}


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Finding:
    id: str
    kind: str
    severity: str
    title: str
    detail: str
    advice: str
    z_min: float
    z_max: float
    layers: int
    bbox: list  # [xmin, ymin, xmax, ymax] in print coordinates
    metric_name: str
    metric_value: float
    location: list  # [x, y, z] of the worst point
    svg: str = ""


@dataclass
class OrcaResult:
    status: str
    exe: str = ""
    command: list = field(default_factory=list)
    exit_code: int | None = None
    seconds: float | None = None
    warnings: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    note: str = ""


@dataclass
class PartReport:
    name: str
    path: str
    status: str
    size: list
    volume: float
    triangles: int
    layers: int
    integrity: dict
    findings: list
    orca: dict | None
    glb_b64: str = ""
    note: str = ""
    bed: list = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Geometry helpers
# --------------------------------------------------------------------------- #
def _polys(geom):
    """Yield the polygons of a geometry."""
    if geom is None or geom.is_empty:
        return
    if isinstance(geom, Polygon):
        yield geom
    elif isinstance(geom, MultiPolygon):
        yield from geom.geoms
    elif hasattr(geom, "geoms"):
        for g in geom.geoms:
            yield from _polys(g)


def _clean(geom):
    if geom is None or geom.is_empty:
        return Polygon()
    if not geom.is_valid:
        geom = shapely.make_valid(geom)
    parts = list(_polys(geom))
    return unary_union(parts) if parts else Polygon()


def _sample_points(poly: Polygon, target: int = 400) -> np.ndarray:
    """Points inside a polygon and on its boundary, for distance queries."""
    xmin, ymin, xmax, ymax = poly.bounds
    area = max(poly.area, 1e-9)
    step = max(0.03, min(0.25, math.sqrt(area / target)))
    xs = np.arange(xmin + step / 2, xmax, step)
    ys = np.arange(ymin + step / 2, ymax, step)
    pts = np.empty((0, 2))
    if len(xs) and len(ys):
        gx, gy = np.meshgrid(xs, ys)
        cand = np.column_stack([gx.ravel(), gy.ravel()])
        inside = shapely.contains_xy(poly, cand[:, 0], cand[:, 1])
        pts = cand[inside]
    boundary = poly.exterior.segmentize(step)
    bpts = np.asarray(boundary.coords)[:, :2]
    return np.vstack([pts, bpts]) if len(pts) else bpts


def _max_distance(points: np.ndarray, target) -> tuple[float, np.ndarray]:
    if target is None or target.is_empty or len(points) == 0:
        return 0.0, points[0] if len(points) else np.zeros(2)
    d = shapely.distance(shapely.points(points), target)
    i = int(np.argmax(d))
    return float(d[i]), points[i]


def _inscribed_width(poly: Polygon, reference) -> float:
    """Twice the largest distance from inside `poly` to `reference`'s boundary."""
    pts = _sample_points(poly, 300)
    dist, _ = _max_distance(pts, reference.boundary)
    return 2.0 * dist


# --------------------------------------------------------------------------- #
# Loading and slicing
# --------------------------------------------------------------------------- #
def load_parts(path: Path) -> list[tuple[str, trimesh.Trimesh]]:
    loaded = trimesh.load(str(path), force=None)
    if isinstance(loaded, trimesh.Scene):
        meshes = []
        for name, geom in loaded.geometry.items():
            if isinstance(geom, trimesh.Trimesh) and len(geom.faces):
                # Apply the scene transform of the first node using this geometry.
                nodes = loaded.graph.geometry_nodes.get(name, [])
                if nodes:
                    tf, _ = loaded.graph[nodes[0]]
                    geom = geom.copy()
                    geom.apply_transform(tf)
                meshes.append((f"{path.stem}:{name}", geom))
        if len(meshes) == 1:
            meshes = [(path.stem, meshes[0][1])]
        return meshes
    return [(path.stem, loaded)]


def slice_layers(mesh: trimesh.Trimesh, layer_h: float):
    """Cross-section the mesh at the middle of every layer.

    Returns (layers, errors). A layer that cannot be sliced is recorded in
    `errors` and never silently treated as empty, because an empty layer
    would make every check below it pass.
    """
    zmax = float(mesh.bounds[1][2])
    n = max(1, int(math.ceil(zmax / layer_h - 1e-6)))
    layers, errors = [], []
    to_planar = "to_2D" if hasattr(trimesh.path.Path3D, "to_2D") else "to_planar"
    for k in range(n):
        z = min((k + 0.5) * layer_h, zmax - 1e-4)
        geom = Polygon()
        try:
            sec = mesh.section(plane_origin=[0, 0, z], plane_normal=[0, 0, 1])
            if sec is not None:
                to_2d = np.eye(4)
                to_2d[2, 3] = -z
                planar, _ = getattr(sec, to_planar)(to_2D=to_2d, check=False)
                geom = _clean(unary_union(list(planar.polygons_full)))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"layer {k} at Z {z:.2f}: {type(exc).__name__}: {exc}")
        layers.append((z, geom))
    return layers, errors


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #
@dataclass
class LayerHit:
    kind: str
    severity: str
    layer: int
    z: float
    poly: Polygon
    metric_name: str
    metric_value: float
    worst_xy: tuple
    prev: Polygon = None
    layer_geom: Polygon = None


def _ray_exit(poly: Polygon, start: np.ndarray, direction: np.ndarray, length: float = 1000.0):
    """Where a ray from `start` along `direction` first leaves `poly`."""
    end = start + direction * length
    ray = LineString([tuple(start), tuple(end)])
    inter = ray.intersection(poly.buffer(1e-6))
    best = None
    for g in getattr(inter, "geoms", [inter]):
        if g.is_empty or not hasattr(g, "coords"):
            continue
        coords = np.asarray(g.coords)[:, :2]
        if len(coords) < 2:
            continue
        # Use the piece of the ray that contains the start point.
        if LineString(coords).distance(Point(start)) < 1e-4:
            best = coords[np.argmax(np.linalg.norm(coords - start, axis=1))]
    return best


def check_supports(layers, cfg) -> list[LayerHit]:
    hits = []
    allow = cfg["layer_height"] * math.tan(math.radians(cfg["overhang_angle"]))
    lw = cfg["line_width"]
    min_area = (0.5 * lw) ** 2
    for i in range(1, len(layers)):
        z, cur = layers[i]
        _, prev = layers[i - 1]
        if cur.is_empty:
            continue
        support = prev.buffer(allow) if not prev.is_empty else Polygon()
        unsupported = _clean(cur.difference(support))
        for comp in _polys(unsupported):
            if comp.area < min_area:
                continue
            # Drop slivers thinner than a line: normal steep slopes and facets.
            if comp.buffer(-0.25 * lw).is_empty:
                continue
            contact = comp.boundary.intersection(support.buffer(1e-3)) if not support.is_empty else None
            contact_len = 0.0 if contact is None or contact.is_empty else contact.length
            pts = _sample_points(comp, 400)
            if contact_len < 1e-3:
                cx, cy = comp.representative_point().coords[0]
                sev = "fail" if comp.area > 0.1 else "warn"
                hits.append(LayerHit("island", sev, i, z, comp, "area_mm2", round(comp.area, 2),
                                     (cx, cy), prev, cur))
                continue
            depth, p_star = _max_distance(pts, contact)
            if depth <= lw:
                continue
            q1 = np.asarray(nearest_points(contact, Point(p_star))[0].coords[0])
            vec = p_star - q1
            norm = np.linalg.norm(vec)
            direction = vec / norm if norm > 1e-9 else np.array([1.0, 0.0])
            exit_pt = _ray_exit(comp, p_star, direction)
            anchored_far = False
            reach = depth
            if exit_pt is not None:
                anchored_far = support.boundary.distance(Point(exit_pt)) < max(0.05, 0.25 * lw)
                reach = float(np.linalg.norm(exit_pt - q1))
            if anchored_far:
                span = reach
                if span > 2 * cfg["max_bridge"]:
                    sev = "fail"
                elif span > cfg["max_bridge"]:
                    sev = "warn"
                elif span > 3.0:
                    sev = "info"
                else:
                    continue
                hits.append(LayerHit("bridge", sev, i, z, comp, "span_mm", round(span, 2),
                                     tuple(p_star), prev, cur))
            else:
                length = reach
                limit = cfg["max_cantilever"]
                if length <= limit:
                    continue
                sev = "fail" if length > 2 * limit else "warn"
                hits.append(LayerHit("cantilever", sev, i, z, comp, "length_mm", round(length, 2),
                                     tuple(p_star), prev, cur))
    return hits


def _opening_loss(geom, r: float):
    """What a morphological opening of radius r removes: features narrower than 2r."""
    opened = geom.buffer(-r, join_style="round").buffer(r, join_style="round")
    return _clean(geom.difference(opened.buffer(1e-3)))


def check_thin_walls(layers, cfg) -> list[LayerHit]:
    """Features in a layer narrower than the minimum wall.

    The width reported is the thinnest neck: the smallest opening radius whose
    removal takes a real area out of the region, times two. Measuring the widest
    point of the removed region instead overstates it, because the region also
    holds the corners where the thin wall meets thicker material.
    """
    hits = []
    r_max = cfg["min_wall"] / 2.0
    tol = 0.05  # half a sampling step: walls this close to the limit pass
    min_area = 0.2
    steps = np.round(np.arange(0.05, r_max + 1e-9, 0.05), 3)
    for i, (z, cur) in enumerate(layers):
        if cur.is_empty:
            continue
        thin = _opening_loss(cur, r_max - tol / 2)
        comps = [c for c in _polys(thin) if c.area >= min_area]
        if not comps:
            continue
        losses = {}
        for comp in comps:
            width = None
            for r in steps:
                if r not in losses:
                    losses[r] = _opening_loss(cur, float(r))
                lost = losses[r].intersection(comp)
                if lost.area >= max(0.1, 0.15 * comp.area):
                    width = 2.0 * float(r)
                    break
            if width is None or width >= cfg["min_wall"] - tol:
                continue
            # Corner residue: short, chunky regions where two walls meet at an angle.
            if comp.length < 2.5 * cfg["min_wall"] and width > 0.75 * cfg["min_wall"]:
                continue
            p = comp.representative_point().coords[0]
            sev = "fail" if width < 2 * cfg["nozzle"] else "warn"
            hits.append(LayerHit("thin_wall", sev, i, z, comp, "width_mm", round(width, 2),
                                 tuple(p), None, cur))
    return hits


def check_floors(mesh: trimesh.Trimesh, cfg) -> list[dict]:
    """Thickness of horizontal skins, measured along Z by ray casting."""
    out = []
    normals = mesh.face_normals
    zmax = mesh.bounds[1][2]
    horiz = np.where(np.abs(normals[:, 2]) > 0.999)[0]
    if len(horiz) == 0:
        return out
    centers = mesh.triangles_center[horiz]
    keep = (centers[:, 2] > 1e-3) & (centers[:, 2] < zmax - 1e-3)
    horiz, centers = horiz[keep], centers[keep]
    if len(horiz) == 0:
        return out
    if len(horiz) > 4000:
        sel = np.random.default_rng(0).choice(len(horiz), 4000, replace=False)
        horiz, centers = horiz[sel], centers[sel]
    dirs = -normals[horiz]
    origins = centers + dirs * 1e-4
    locs, ray_idx, _ = mesh.ray.intersects_location(origins, dirs, multiple_hits=False)
    thick = np.full(len(horiz), np.inf)
    if len(ray_idx):
        d = np.linalg.norm(locs - origins[ray_idx], axis=1)
        np.minimum.at(thick, ray_idx, d)
    for j, t in enumerate(thick):
        if np.isfinite(t) and t < cfg["min_floor"] - 1e-3:
            out.append({"face": int(horiz[j]), "thickness": float(t),
                        "center": centers[j].tolist(), "up": bool(normals[horiz[j], 2] > 0)})
    return out


def check_integrity(mesh: trimesh.Trimesh) -> dict:
    degenerate = int((mesh.area_faces < 1e-10).sum())
    return {
        "watertight": bool(mesh.is_watertight),
        "winding_consistent": bool(mesh.is_winding_consistent),
        "is_volume": bool(mesh.is_volume),
        "volume_mm3": float(mesh.volume) if mesh.is_volume else None,
        "bodies": int(mesh.body_count) if hasattr(mesh, "body_count") else None,
        "degenerate_faces": degenerate,
    }


# --------------------------------------------------------------------------- #
# Clustering per-layer hits into findings
# --------------------------------------------------------------------------- #
def cluster_hits(hits: list[LayerHit], cfg) -> list[list[LayerHit]]:
    clusters: list[list[LayerHit]] = []
    open_by_kind: dict[str, list[list[LayerHit]]] = {}
    for hit in sorted(hits, key=lambda h: (h.kind, h.layer)):
        cands = open_by_kind.setdefault(hit.kind, [])
        grown = hit.poly.buffer(cfg["line_width"])
        target = None
        for cl in cands:
            last = cl[-1]
            if hit.layer - last.layer <= 1 and last.poly.buffer(cfg["line_width"]).intersects(grown):
                target = cl
                break
        if target is None:
            target = [hit]
            cands.append(target)
            clusters.append(target)
        else:
            target.append(hit)
    return clusters


def _worst(cluster: list[LayerHit]) -> LayerHit:
    kind = cluster[0].kind
    if kind == "thin_wall":
        return min(cluster, key=lambda h: h.metric_value)
    return max(cluster, key=lambda h: h.metric_value)


def findings_from(part: str, mesh, layers, hits, floors, integrity, cfg) -> list[Finding]:
    findings: list[Finding] = []
    n = 0

    def next_id():
        nonlocal n
        n += 1
        return f"{part}#{n}"

    if not (integrity["watertight"] and integrity["winding_consistent"] and integrity["is_volume"]):
        t, d, a = KIND_TEXT["integrity"]
        probs = [k for k in ("watertight", "winding_consistent", "is_volume") if not integrity[k]]
        b = mesh.bounds
        findings.append(Finding(next_id(), "integrity", "fail", t, f"{d} Failed: {', '.join(probs)}.",
                                a, 0.0, float(b[1][2]), 0, [float(b[0][0]), float(b[0][1]),
                                float(b[1][0]), float(b[1][1])], "problems", float(len(probs)),
                                [0.0, 0.0, 0.0]))

    for cl in cluster_hits(hits, cfg):
        worst = _worst(cl)
        sev = max((h.severity for h in cl), key=lambda s: SEVERITY_ORDER.get(s, 0))
        union = unary_union([h.poly for h in cl])
        t, d, a = KIND_TEXT[worst.kind]
        zmin = min(h.z for h in cl) - cfg["layer_height"] / 2
        zmax = max(h.z for h in cl) + cfg["layer_height"] / 2
        findings.append(Finding(
            id=next_id(), kind=worst.kind, severity=sev, title=t, detail=d, advice=a,
            z_min=round(max(0.0, zmin), 2), z_max=round(zmax, 2), layers=len({h.layer for h in cl}),
            bbox=[round(v, 2) for v in union.bounds], metric_name=worst.metric_name,
            metric_value=worst.metric_value,
            location=[round(worst.worst_xy[0], 2), round(worst.worst_xy[1], 2), round(worst.z, 2)],
            svg=render_layer_svg(worst),
        ))

    if floors:
        # One finding per contiguous group of thin horizontal skin.
        pts = np.array([f["center"] for f in floors])
        groups = []
        used = np.zeros(len(floors), bool)
        for i in range(len(floors)):
            if used[i]:
                continue
            members = [i]
            used[i] = True
            frontier = [i]
            while frontier:
                j = frontier.pop()
                close = np.where((~used) & (np.linalg.norm(pts - pts[j], axis=1) < 3.0)
                                 & (np.abs(pts[:, 2] - pts[j, 2]) < 0.05))[0]
                used[close] = True
                members.extend(close.tolist())
                frontier.extend(close.tolist())
            groups.append(members)
        t, d, a = KIND_TEXT["thin_floor"]
        for members in groups:
            sub = [floors[m] for m in members]
            worst = min(sub, key=lambda f: f["thickness"])
            arr = np.array([f["center"] for f in sub])
            sev = "fail" if worst["thickness"] < 2 * cfg["layer_height"] else "warn"
            side = "roof (faces up)" if worst["up"] else "floor (faces down)"
            findings.append(Finding(
                id=next_id(), kind="thin_floor", severity=sev, title=t,
                detail=f"{d} This is a {side}.", advice=a,
                z_min=round(float(arr[:, 2].min() - worst["thickness"]), 2),
                z_max=round(float(arr[:, 2].max()), 2), layers=0,
                bbox=[round(float(arr[:, 0].min()), 2), round(float(arr[:, 1].min()), 2),
                      round(float(arr[:, 0].max()), 2), round(float(arr[:, 1].max()), 2)],
                metric_name="thickness_mm", metric_value=round(worst["thickness"], 2),
                location=[round(v, 2) for v in worst["center"]],
            ))

    findings.sort(key=lambda f: (-SEVERITY_ORDER.get(f.severity, 0), f.kind, f.z_min))
    for k, f in enumerate(findings, 1):
        f.id = f"{part}#{k}"
    return findings


# --------------------------------------------------------------------------- #
# Layer preview SVG
# --------------------------------------------------------------------------- #
def _path_d(geom, tf) -> str:
    out = []
    for poly in _polys(geom):
        for ring in [poly.exterior, *poly.interiors]:
            pts = [tf(x, y) for x, y in np.asarray(ring.coords)[:, :2]]
            if len(pts) < 2:
                continue
            out.append("M" + " L".join(f"{x:.2f},{y:.2f}" for x, y in pts) + " Z")
    return " ".join(out)


def render_layer_svg(hit: LayerHit, size: int = 320) -> str:
    """Layer preview zoomed on the problem, so a 0.3 mm wall is still visible.

    The window is the problem area grown to at least 12 mm, or the whole layer
    when that is smaller.
    """
    geom = hit.layer_geom if hit.layer_geom is not None and not hit.layer_geom.is_empty else hit.poly
    fx0, fy0, fx1, fy1 = hit.poly.bounds
    cx0, cy0 = (fx0 + fx1) / 2, (fy0 + fy1) / 2
    half = max(6.0, 1.6 * max(fx1 - fx0, fy1 - fy0) / 2)
    lx0, ly0, lx1, ly1 = geom.bounds
    if max(lx1 - lx0, ly1 - ly0) / 2 <= half:
        pad = 0.06 * max(lx1 - lx0, ly1 - ly0, 1.0)
        xmin, ymin, xmax, ymax = lx0 - pad, ly0 - pad, lx1 + pad, ly1 + pad
    else:
        xmin, ymin, xmax, ymax = cx0 - half, cy0 - half, cx0 + half, cy0 + half
    w, h = xmax - xmin, ymax - ymin
    scale = size / max(w, h)
    vw, vh = w * scale, h * scale

    def tf(x, y):
        return (x - xmin) * scale, (ymax - y) * scale

    colors = {"fail": "#d33", "warn": "#e08a00", "info": "#5a67d8"}
    col = colors.get(hit.severity, "#d33")
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vw:.1f} {vh:.1f}" '
             f'width="{vw:.0f}" height="{vh:.0f}" role="img" '
             f'aria-label="Layer at z {hit.z:.2f} mm">']
    clip = f"clip-{hit.layer}-{abs(hash((hit.kind, round(hit.worst_xy[0], 3), round(hit.worst_xy[1], 3)))) % 10**8}"
    parts.append(f'<defs><clipPath id="{clip}"><rect width="{vw:.1f}" height="{vh:.1f}"/></clipPath></defs>'
                 f'<g clip-path="url(#{clip})">')
    parts.append(f'<path d="{_path_d(geom, tf)}" fill="var(--layer)" fill-rule="evenodd" '
                 f'stroke="var(--layer-edge)" stroke-width="1"/>')
    if hit.prev is not None and not hit.prev.is_empty:
        parts.append(f'<path d="{_path_d(hit.prev, tf)}" fill="none" stroke="var(--prev)" '
                     f'stroke-width="1.2" stroke-dasharray="4 3" fill-rule="evenodd"/>')
    parts.append(f'<path d="{_path_d(hit.poly, tf)}" fill="{col}" fill-opacity="0.75" '
                 f'stroke="{col}" stroke-width="1.5" fill-rule="evenodd"/>')
    cx, cy = tf(*hit.worst_xy)
    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="7" fill="none" stroke="var(--fg)" stroke-width="1.5"/>')
    parts.append("</g>")
    # 5 mm scale bar
    bar = 5 * scale
    parts.append(f'<line x1="8" y1="{vh - 10:.1f}" x2="{8 + bar:.1f}" y2="{vh - 10:.1f}" '
                 f'stroke="var(--fg)" stroke-width="2"/>')
    parts.append(f'<text x="{10 + bar:.1f}" y="{vh - 6:.1f}" font-size="11" fill="var(--fg)">5 mm</text>')
    parts.append("</svg>")
    return "".join(parts)


# --------------------------------------------------------------------------- #
# OrcaSlicer
# --------------------------------------------------------------------------- #
def find_orca(explicit: str | None) -> str | None:
    cands = []
    if explicit:
        cands.append(explicit)
    if os.environ.get("ORCA_SLICER"):
        cands.append(os.environ["ORCA_SLICER"])
    for name in ("orca-slicer", "OrcaSlicer", "orca-slicer.exe"):
        found = shutil.which(name)
        if found:
            cands.append(found)
    pf = [os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramW6432", "")]
    for base in pf:
        if base:
            cands.append(os.path.join(base, "OrcaSlicer", "orca-slicer.exe"))
    if os.environ.get("LOCALAPPDATA"):
        cands.append(os.path.join(os.environ["LOCALAPPDATA"], "Programs", "OrcaSlicer", "orca-slicer.exe"))
    cands += ["/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer", "/usr/bin/orca-slicer",
              "/usr/local/bin/orca-slicer"]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def find_datadir(explicit: str | None) -> str | None:
    cands = [explicit] if explicit else []
    if os.environ.get("APPDATA"):
        cands.append(os.path.join(os.environ["APPDATA"], "OrcaSlicer"))
    home = os.path.expanduser("~")
    cands += [os.path.join(home, "Library", "Application Support", "OrcaSlicer"),
              os.path.join(home, ".config", "OrcaSlicer")]
    for c in cands:
        if c and os.path.isdir(os.path.join(c, "system")):
            return c
    return None


def resolve_preset(datadir: str, kind: str, name: str) -> str | None:
    if not name:
        return None
    if os.path.isfile(name):
        return name
    for pattern in (os.path.join(datadir, "user", "*", kind, f"{name}.json"),
                    os.path.join(datadir, "system", "**", kind, f"{name}.json")):
        hits = glob.glob(pattern, recursive=True)
        if hits:
            return hits[0]
    return None


def list_presets(datadir: str) -> dict:
    out = {}
    for kind in ("machine", "process", "filament"):
        names = sorted({Path(p).stem for p in glob.glob(os.path.join(datadir, "user", "*", kind, "*.json"))})
        out[kind] = names
    return out


STAT_PATTERNS = {
    "estimated_time": r"^; estimated printing time \(normal mode\) = (.+)$",
    "layers": r"^; total layers count = (\d+)",
    "filament_mm": r"^; filament used \[mm\] = ([\d.]+)",
    "filament_cm3": r"^; filament used \[cm3\] = ([\d.]+)",
    "filament_g": r"^; total filament used \[g\] = ([\d.]+)",
    "max_z": r"^; max_z_height: ([\d.]+)",
    "printer": r"^; printer_settings_id = (.+)$",
    "process": r"^; print_settings_id = (.+)$",
    "filament": r"^; filament_settings_id = (.+)$",
}

LOG_NOISE = re.compile(r"commit_vendor_preset|set_printer_hold_alias|update_diff_values_to_child_config|"
                       r"hints\.cereal|load_preset|font", re.I)


def run_orca(stl: Path, cfg, timeout: int = 600) -> OrcaResult:
    oc = cfg.get("orca") or {}
    if oc.get("enabled") is False:
        return OrcaResult(status="skipped", note="Disabled (--no-orca or config).")
    exe = find_orca(oc.get("exe"))
    if not exe:
        return OrcaResult(status="skipped", note="OrcaSlicer was not found. Set ORCA_SLICER or --orca-exe.")
    datadir = find_datadir(oc.get("datadir"))
    if not datadir:
        return OrcaResult(status="skipped", exe=exe, note="OrcaSlicer data folder not found. Use --orca-datadir.")
    printer = resolve_preset(datadir, "machine", oc.get("printer"))
    process = resolve_preset(datadir, "process", oc.get("process"))
    filament = resolve_preset(datadir, "filament", oc.get("filament"))
    missing = [k for k, v in (("printer", printer), ("process", process)) if not v]
    if missing:
        names = list_presets(datadir)
        hint = "; ".join(f"{k}: {', '.join(v[:8])}{' ...' if len(v) > 8 else ''}" for k, v in names.items())
        return OrcaResult(status="skipped", exe=exe,
                          note=f"No {' or '.join(missing)} preset given or found. Available user presets: {hint}")
    work = Path(tempfile.mkdtemp(prefix="print-check-orca-"))
    try:
        model = work / stl.name
        shutil.copyfile(stl, model)
        out = work / "out"
        out.mkdir()
        cmd = [exe, "--datadir", datadir, "--debug", "4", "--slice", "0",
               "--load-settings", f"{printer};{process}"]
        if filament:
            cmd += ["--load-filaments", filament]
        cmd += ["--outputdir", str(out), str(model)]
        start = _dt.datetime.now()
        try:
            proc = subprocess.run(cmd, cwd=work, capture_output=True, text=True, timeout=timeout,
                                  encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            return OrcaResult(status="fail", exe=exe, command=cmd, note=f"Timed out after {timeout} s.")
        secs = (_dt.datetime.now() - start).total_seconds()
        res = OrcaResult(status="pass", exe=exe, command=cmd, exit_code=proc.returncode, seconds=round(secs, 1))
        console = (proc.stdout or "") + (proc.stderr or "")
        for line in console.splitlines():
            line = line.strip()
            if line and re.search(r"error|failed|can not|cannot|invalid", line, re.I):
                res.errors.append(line[:400])
        warn_seen = set()
        for log in sorted(work.glob("*.log")):
            for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
                if LOG_NOISE.search(line):
                    continue
                m = re.search(r"warning_step=(-?\d+), message=(.*?), message_type=(\d+)", line)
                if m and (m.group(1) != "-1" or m.group(3) != "0"):
                    msg = m.group(2).strip()
                    if msg not in warn_seen:
                        warn_seen.add(msg)
                        res.warnings.append(msg)
                    continue
                if "default_status_callback" in line or "removing top empty layers" in line:
                    continue
                if re.search(r"is_support_necessary.*true|support.*is necessary|floating region|"
                             r"empty layers? (detected|between)|non-manifold|open edges|"
                             r"exceeds the (print|build)|out of (the )?bed|outside (the )?(print|bed)", line, re.I):
                    msg = line.strip()[:300]
                    if msg not in warn_seen:
                        warn_seen.add(msg)
                        res.warnings.append(msg)
                m = re.search(r"max_cantilever_dist=([\d.]+)", line)
                if m:
                    res.stats["max_cantilever_dist"] = float(m.group(1))
        gcodes = sorted(out.glob("*.gcode"))
        if gcodes:
            text = gcodes[0].read_text(encoding="utf-8", errors="replace")
            head = "\n".join(text.splitlines()[:400] + text.splitlines()[-400:])
            for key, pat in STAT_PATTERNS.items():
                m = re.search(pat, head, re.M)
                if m:
                    res.stats[key] = m.group(1).strip().strip('"')
        if proc.returncode != 0 or not gcodes:
            res.status = "fail"
            if not gcodes:
                res.note = "Orca did not produce G-code."
        elif res.errors or res.warnings:
            res.status = "warn"
        if not filament:
            res.note = (res.note + " " if res.note else "") + (
                "No filament preset given, so Orca used its default filament; weights may be zero.")
        return res
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #
def glb_with_markers(mesh: trimesh.Trimesh) -> str:
    m = mesh.copy()
    m.visual = trimesh.visual.ColorVisuals(m, face_colors=[205, 210, 216, 255])
    data = m.export(file_type="glb")
    return base64.b64encode(data).decode("ascii")


def asdict_finding_error(part: str, errors: list[str], bounds) -> Finding:
    """A failure finding for layers the checker could not slice."""
    return Finding(
        id=f"{part}#0", kind="integrity", severity="fail", title="Check could not run",
        detail=(f"{len(errors)} layer(s) could not be sliced, so results for this part are incomplete. "
                f"First error: {errors[0]}"),
        advice="Fix the error (often a missing package or a broken mesh) and run the check again.",
        z_min=0.0, z_max=float(bounds[1][2]), layers=len(errors),
        bbox=[float(bounds[0][0]), float(bounds[0][1]), float(bounds[1][0]), float(bounds[1][1])],
        metric_name="problems", metric_value=float(len(errors)), location=[0.0, 0.0, 0.0])


def overall_status(findings: list[Finding], orca: OrcaResult | None) -> str:
    worst = 0
    for f in findings:
        worst = max(worst, SEVERITY_ORDER.get(f.severity, 0))
    if orca is not None and orca.status in ("warn", "fail"):
        worst = max(worst, SEVERITY_ORDER[orca.status])
    return {0: "pass", 1: "warn", 2: "fail"}[worst]


HTML_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Print Check Report</title>
<style>
:root { --bg:#f7f7f5; --card:#fff; --fg:#1d2024; --muted:#5d6670; --line:#dfe2e6;
  --layer:#d9dde2; --layer-edge:#8a939d; --prev:#2b6cb0;
  --pass:#2f855a; --warn:#b7791f; --fail:#c53030; --info:#4c51bf; }
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) {
  --bg:#16181b; --card:#1f2226; --fg:#e7e9ec; --muted:#9aa3ad; --line:#33383e;
  --layer:#3a4048; --layer-edge:#7d8794; --prev:#63a4ff;
  --pass:#48bb78; --warn:#ecc94b; --fail:#fc8181; --info:#a3bffa; } }
:root[data-theme="dark"] { --bg:#16181b; --card:#1f2226; --fg:#e7e9ec; --muted:#9aa3ad; --line:#33383e;
  --layer:#3a4048; --layer-edge:#7d8794; --prev:#63a4ff;
  --pass:#48bb78; --warn:#ecc94b; --fail:#fc8181; --info:#a3bffa; }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--fg);
  font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }
main { max-width:1100px; margin:0 auto; padding:24px 16px 64px; }
h1 { font-size:1.6rem; margin:0 0 4px; } h2 { font-size:1.25rem; margin:0; }
h3 { font-size:1rem; margin:0 0 6px; }
.muted { color:var(--muted); } code { font-size:.9em; }
.card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px; margin:16px 0; }
.badge { display:inline-block; padding:1px 9px; border-radius:999px; font-size:.8rem; font-weight:600;
  border:1px solid currentColor; text-transform:uppercase; letter-spacing:.03em; }
.pass { color:var(--pass); } .warn { color:var(--warn); } .fail { color:var(--fail); }
.info { color:var(--info); } .skipped { color:var(--muted); }
table { width:100%; border-collapse:collapse; font-size:.92rem; }
th, td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--line); vertical-align:top; }
th { color:var(--muted); font-weight:600; }
.table-wrap { overflow-x:auto; }
.head { display:flex; gap:12px; align-items:center; flex-wrap:wrap; }
.grid { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:16px; }
@media (max-width:760px) { .grid { grid-template-columns:1fr; } }
.viewer { width:100%; aspect-ratio:4/3; border:1px solid var(--line); border-radius:8px;
  background:var(--bg); position:relative; overflow:hidden; }
.viewer .msg { position:absolute; inset:0; display:grid; place-items:center; color:var(--muted);
  font-size:.9rem; padding:12px; text-align:center; }
.finding { border-top:1px solid var(--line); padding:14px 0; }
.finding:first-of-type { border-top:0; }
.finding .layer svg { max-width:100%; height:auto; background:var(--bg); border-radius:6px; }
.kv { display:grid; grid-template-columns:max-content 1fr; gap:2px 12px; font-size:.9rem; }
.kv dt { color:var(--muted); } .kv dd { margin:0; }
details > summary { cursor:pointer; color:var(--muted); }
.legend span { margin-right:14px; white-space:nowrap; }
.swatch { display:inline-block; width:12px; height:12px; border-radius:2px; vertical-align:-1px; margin-right:4px; }
</style>
</head>
<body>
<main>
<h1>Print Check Report</h1>
<p class="muted">__META__</p>
__SUMMARY__
__PARTS__
<p class="muted">Coordinates are print coordinates of each file as exported: millimetres, Z up, bed at Z&nbsp;0.
A finding's bounding box is drawn in the 3D view with its number. In the layer previews, the grey area is the
layer, the dashed blue line is the layer below it, and the coloured area is the problem.</p>
</main>
<script type="importmap">
{ "imports": { "three": "https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js",
  "three/addons/": "https://cdn.jsdelivr.net/npm/three@0.160.0/examples/jsm/" } }
</script>
<script type="module">
const DATA = __DATA__;
let THREE, OrbitControls, GLTFLoader;
try {
  THREE = await import('three');
  ({ OrbitControls } = await import('three/addons/controls/OrbitControls.js'));
  ({ GLTFLoader } = await import('three/addons/loaders/GLTFLoader.js'));
} catch (e) {
  document.querySelectorAll('.viewer .msg').forEach(m => m.textContent =
    '3D view needs an internet connection to load three.js. Everything else in this report works offline.');
}
const css = getComputedStyle(document.documentElement);
const sevColor = s => css.getPropertyValue('--' + (s === 'info' ? 'info' : s)).trim() || '#d33';
function b64ToBuf(b64) { const s = atob(b64); const a = new Uint8Array(s.length);
  for (let i = 0; i < s.length; i++) a[i] = s.charCodeAt(i); return a.buffer; }
function label(text, color) {
  const c = document.createElement('canvas'); c.width = 64; c.height = 64; const g = c.getContext('2d');
  g.fillStyle = color; g.beginPath(); g.arc(32, 32, 28, 0, Math.PI * 2); g.fill();
  g.fillStyle = '#fff'; g.font = 'bold 30px sans-serif'; g.textAlign = 'center'; g.textBaseline = 'middle';
  g.fillText(text, 32, 34);
  const s = new THREE.Sprite(new THREE.SpriteMaterial({ map: new THREE.CanvasTexture(c), depthTest: false }));
  s.renderOrder = 10; return s;
}
if (THREE) for (const part of DATA) {
  const el = document.getElementById('viewer-' + part.slug);
  if (!el || !part.glb) continue;
  el.querySelector('.msg')?.remove();
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  el.appendChild(renderer.domElement);
  const scene = new THREE.Scene();
  const root = new THREE.Group(); root.rotation.x = -Math.PI / 2; scene.add(root);
  scene.add(new THREE.HemisphereLight(0xffffff, 0x666666, 1.6));
  const dl = new THREE.DirectionalLight(0xffffff, 1.4); dl.position.set(1, 2, 1.5); scene.add(dl);
  const camera = new THREE.PerspectiveCamera(35, 4 / 3, 0.1, 10000);
  const controls = new OrbitControls(camera, renderer.domElement);
  new GLTFLoader().parse(b64ToBuf(part.glb), '', gltf => {
    root.add(gltf.scene);
    const [x0, y0, x1, y1] = part.bed;
    const bed = new THREE.Mesh(new THREE.PlaneGeometry(x1 - x0, y1 - y0),
      new THREE.MeshBasicMaterial({ color: 0x888888, transparent: true, opacity: 0.18, side: THREE.DoubleSide }));
    bed.position.set((x0 + x1) / 2, (y0 + y1) / 2, -0.01); root.add(bed);
    part.findings.forEach((f, i) => {
      const [bx0, by0, bx1, by1] = f.bbox; const pad = 0.3;
      const box = new THREE.Box3(new THREE.Vector3(bx0 - pad, by0 - pad, f.z_min - pad),
                                 new THREE.Vector3(bx1 + pad, by1 + pad, f.z_max + pad));
      const col = sevColor(f.severity);
      root.add(new THREE.Box3Helper(box, new THREE.Color(col)));
      const s = label(String(i + 1), col); const c = box.getCenter(new THREE.Vector3());
      s.position.set(c.x, c.y, box.max.z + 1.2); const k = Math.max(1.5, part.diag * 0.05); s.scale.set(k, k, 1);
      root.add(s);
    });
    const bb = new THREE.Box3().setFromObject(root); const ctr = bb.getCenter(new THREE.Vector3());
    const sz = bb.getSize(new THREE.Vector3()).length();
    camera.position.copy(ctr).add(new THREE.Vector3(0.9, 0.7, 1.1).multiplyScalar(sz));
    camera.near = sz / 100; camera.far = sz * 20; camera.updateProjectionMatrix();
    controls.target.copy(ctr); controls.update();
  });
  const resize = () => { const w = el.clientWidth, h = el.clientHeight; renderer.setSize(w, h, false);
    renderer.domElement.style.width = '100%'; renderer.domElement.style.height = '100%';
    camera.aspect = w / h; camera.updateProjectionMatrix(); };
  new ResizeObserver(resize).observe(el); resize();
  renderer.setAnimationLoop(() => { controls.update(); renderer.render(scene, camera); });
}
</script>
</body>
</html>
"""


def _slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower() or "part"


def _badge(status: str) -> str:
    return f'<span class="badge {html.escape(status)}">{html.escape(status)}</span>'


def _metric(f: Finding) -> str:
    names = {"span_mm": "span", "length_mm": "sticks out", "width_mm": "width",
             "thickness_mm": "thickness", "area_mm2": "area", "problems": "problems"}
    unit = " mm²" if f.metric_name.endswith("mm2") else ("" if f.metric_name == "problems" else " mm")
    return f"{names.get(f.metric_name, f.metric_name)} {f.metric_value:g}{unit}"


def write_html(reports: list[PartReport], cfg, path: Path) -> None:
    e = html.escape
    rows = []
    for r in reports:
        counts = {s: sum(1 for f in r.findings if f["severity"] == s) for s in ("fail", "warn", "info")}
        orca = r.orca["status"] if r.orca else "skipped"
        rows.append(f"<tr><td><a href='#{_slug(r.name)}'>{e(r.name)}</a></td><td>{_badge(r.status)}</td>"
                    f"<td>{counts['fail']}</td><td>{counts['warn']}</td><td>{counts['info']}</td>"
                    f"<td>{_badge(orca)}</td></tr>")
    summary = ("<section class='card'><h2>Summary</h2><div class='table-wrap'><table><thead><tr>"
               "<th>Part</th><th>Result</th><th>Fail</th><th>Warn</th><th>Info</th><th>Orca</th>"
               "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div></section>")

    parts_html = []
    data = []
    for r in reports:
        slug = _slug(r.name)
        integ = r.integrity
        integ_txt = ", ".join(f"{k.replace('_', ' ')}: {round(v, 1) if isinstance(v, float) else v}"
                              for k, v in integ.items() if v is not None)
        items = []
        for i, f in enumerate(r.findings, 1):
            loc = ", ".join(f"{v:g}" for v in f["location"])
            bb = f["bbox"]
            layers_txt = f" ({f['layers']} layers)" if f["layers"] else ""
            items.append(
                f"<div class='finding' id='{e(slug)}-{i}'><div class='grid'><div>"
                f"<h3>{i}. {e(f['title'])} {_badge(f['severity'])}</h3>"
                f"<p>{e(f['detail'])}</p><p><strong>Fix:</strong> {e(f['advice'])}</p>"
                f"<dl class='kv'><dt>Measured</dt><dd>{e(_metric(Finding(**f)))}</dd>"
                f"<dt>Height</dt><dd>Z {f['z_min']:g} to {f['z_max']:g} mm{e(layers_txt)}</dd>"
                f"<dt>Worst point</dt><dd>X, Y, Z = {e(loc)}</dd>"
                f"<dt>Area</dt><dd>X {bb[0]:g} to {bb[2]:g}, Y {bb[1]:g} to {bb[3]:g}</dd>"
                f"<dt>Id</dt><dd><code>{e(f['id'])}</code></dd></dl></div>"
                f"<div class='layer'>{f['svg']}</div></div></div>")
        findings_html = "".join(items) if items else "<p class='pass'>No findings.</p>"
        orca_html = ""
        if r.orca:
            o = r.orca
            stats = "".join(f"<dt>{e(k.replace('_', ' '))}</dt><dd>{e(str(v))}</dd>" for k, v in o["stats"].items())
            warns = "".join(f"<li>{e(w)}</li>" for w in o["warnings"]) or "<li>None</li>"
            errs = "".join(f"<li>{e(w)}</li>" for w in o["errors"]) or "<li>None</li>"
            orca_html = (f"<h3>OrcaSlicer {_badge(o['status'])}</h3>"
                         + (f"<p class='muted'>{e(o['note'])}</p>" if o.get("note") else "")
                         + (f"<dl class='kv'>{stats}</dl>" if stats else "")
                         + (f"<p>Warnings:</p><ul>{warns}</ul><p>Errors:</p><ul>{errs}</ul>"
                            if o["status"] != "skipped" else "")
                         + (f"<details><summary>Command</summary><code>{e(' '.join(o['command']))}</code></details>"
                            if o.get("command") else ""))
        sx, sy, sz = r.size
        parts_html.append(
            f"<section class='card' id='{e(slug)}'><div class='head'><h2>{e(r.name)}</h2>{_badge(r.status)}</div>"
            f"<p class='muted'>{e(r.path)} &middot; {sx:g} x {sy:g} x {sz:g} mm &middot; "
            f"{r.layers} layers &middot; {r.triangles:,} triangles"
            f"{(' &middot; ' + e(r.note)) if r.note else ''}</p>"
            f"<div class='grid'><div><div class='viewer' id='viewer-{e(slug)}'><div class='msg'>Loading 3D view...</div></div>"
            f"<p class='legend muted'><span><i class='swatch' style='background:var(--fail)'></i>fail</span>"
            f"<span><i class='swatch' style='background:var(--warn)'></i>warn</span>"
            f"<span><i class='swatch' style='background:var(--info)'></i>info</span></p></div>"
            f"<div><h3>Mesh</h3><p class='muted'>{e(integ_txt)}</p>{orca_html}</div></div>"
            f"<h3 style='margin-top:12px'>Findings</h3>{findings_html}</section>")
        data.append({"slug": slug, "glb": r.glb_b64, "bed": r.bed,
                     "diag": float(math.sqrt(sx * sx + sy * sy + sz * sz)),
                     "findings": [{"bbox": f["bbox"], "z_min": f["z_min"], "z_max": f["z_max"],
                                   "severity": f["severity"]} for f in r.findings]})

    meta = (f"Generated {_dt.datetime.now():%Y-%m-%d %H:%M} &middot; layer {cfg['layer_height']} mm &middot; "
            f"nozzle {cfg['nozzle']} mm &middot; min wall {cfg['min_wall']} mm &middot; min floor {cfg['min_floor']} mm "
            f"&middot; overhang {cfg['overhang_angle']}&deg; &middot; max bridge {cfg['max_bridge']} mm "
            f"&middot; max cantilever {cfg['max_cantilever']} mm")
    page = (HTML_TEMPLATE.replace("__META__", meta).replace("__SUMMARY__", summary)
            .replace("__PARTS__", "".join(parts_html))
            .replace("__DATA__", json.dumps(data).replace("</", "<\\/")))
    path.write_text(page, encoding="utf-8")


# --------------------------------------------------------------------------- #
# Driver
# --------------------------------------------------------------------------- #
def load_config(args) -> dict:
    cfg = dict(DEFAULTS)
    cfg["orca"] = {}
    cfg_path = None
    if args.config:
        cfg_path = Path(args.config)
    else:
        start = Path(args.inputs[0]).resolve() if args.inputs else Path.cwd()
        start = start if start.is_dir() else start.parent
        for d in [start, *start.parents]:
            if (d / ".print-check.json").is_file():
                cfg_path = d / ".print-check.json"
                break
    if cfg_path:
        user = json.loads(cfg_path.read_text(encoding="utf-8"))
        for k, v in user.items():
            if k == "orca" and isinstance(v, dict):
                cfg["orca"].update(v)
            elif k in DEFAULTS:
                cfg[k] = float(v)
        cfg["config_file"] = str(cfg_path)
    for k in DEFAULTS:
        v = getattr(args, k, None)
        if v is not None:
            cfg[k] = float(v)
    for k in ("exe", "datadir", "printer", "process", "filament"):
        v = getattr(args, f"orca_{k}", None)
        if v:
            cfg["orca"][k] = v
    if args.no_orca:
        cfg["orca"]["enabled"] = False
    return cfg


def collect_inputs(inputs: list[str]) -> list[Path]:
    files = []
    for item in inputs:
        p = Path(item)
        if p.is_dir():
            for ext in ("*.stl", "*.STL", "*.3mf", "*.obj"):
                files += sorted(p.glob(ext))
        elif p.is_file():
            files.append(p)
        else:
            files += [Path(x) for x in sorted(glob.glob(item))]
    seen, out = set(), []
    for f in files:
        key = str(f.resolve()).lower()
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def analyze(path: Path, name: str, mesh: trimesh.Trimesh, cfg, use_orca: bool) -> PartReport:
    note = ""
    zmin = float(mesh.bounds[0][2])
    if abs(zmin) > 1e-3:
        mesh = mesh.copy()
        mesh.apply_translation([0, 0, -zmin])
        note = f"Moved down {zmin:g} mm to sit on the bed."
    integrity = check_integrity(mesh)
    layers, slice_errors = slice_layers(mesh, cfg["layer_height"])
    hits = check_supports(layers, cfg) + check_thin_walls(layers, cfg)
    try:
        floors = check_floors(mesh, cfg)
    except Exception as exc:  # noqa: BLE001 - reported, never hidden
        floors = []
        slice_errors.append(f"floor thickness check: {type(exc).__name__}: {exc}")
    findings = findings_from(name, mesh, layers, hits, floors, integrity, cfg)
    if slice_errors:
        b = mesh.bounds
        findings.insert(0, asdict_finding_error(name, slice_errors, b))
    orca = None
    if use_orca:
        if path.suffix.lower() == ".stl" and name == path.stem:
            orca = run_orca(path, cfg)
        else:
            orca = OrcaResult(status="skipped", note="Orca runs on single-part STL files only.")
    status = overall_status(findings, orca)
    ext = mesh.extents
    return PartReport(
        name=name, path=str(path), status=status, size=[round(float(v), 2) for v in ext],
        volume=round(float(mesh.volume), 1) if mesh.is_volume else 0.0, triangles=int(len(mesh.faces)),
        layers=len(layers), integrity=integrity, findings=[asdict(f) for f in findings],
        orca=asdict(orca) if orca else None, glb_b64=glb_with_markers(mesh), note=note,
        bed=[round(float(v), 2) for v in (mesh.bounds[0][0] - 5, mesh.bounds[0][1] - 5,
                                          mesh.bounds[1][0] + 5, mesh.bounds[1][1] + 5)])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Check 3D-printable parts for printing problems.")
    ap.add_argument("inputs", nargs="*", help="STL/3MF/OBJ files, folders or glob patterns")
    ap.add_argument("--report", help="HTML report path (default: ./print-check-report.html)")
    ap.add_argument("--json", dest="json_out", help="JSON report path (default: next to the HTML)")
    ap.add_argument("--config", help="Config file (default: nearest .print-check.json)")
    for k, v in DEFAULTS.items():
        ap.add_argument(f"--{k.replace('_', '-')}", dest=k, type=float, default=None,
                        help=f"default {v}")
    ap.add_argument("--no-orca", action="store_true", help="Skip the OrcaSlicer check")
    ap.add_argument("--orca-exe")
    ap.add_argument("--orca-datadir")
    ap.add_argument("--orca-printer", help="Printer (machine) preset name or JSON path")
    ap.add_argument("--orca-process", help="Process preset name or JSON path")
    ap.add_argument("--orca-filament", help="Filament preset name or JSON path")
    ap.add_argument("--list-orca-presets", action="store_true", help="List Orca user presets and exit")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    cfg = load_config(args)
    if args.list_orca_presets:
        dd = find_datadir(cfg["orca"].get("datadir"))
        if not dd:
            print("OrcaSlicer data folder not found.")
            return 3
        print(json.dumps({"datadir": dd, "exe": find_orca(cfg["orca"].get("exe")), **list_presets(dd)}, indent=2))
        return 0

    if not args.inputs:
        ap.error("give at least one STL/3MF/OBJ file, folder or glob")
    files = collect_inputs(args.inputs)
    if not files:
        print("print_check: no model files found.", file=sys.stderr)
        return 3
    use_orca = cfg["orca"].get("enabled") is not False

    reports: list[PartReport] = []
    for f in files:
        try:
            parts = load_parts(f)
        except Exception as exc:  # noqa: BLE001
            print(f"print_check: cannot read {f}: {exc}", file=sys.stderr)
            continue
        for name, mesh in parts:
            print(f"Checking {name} ...", file=sys.stderr)
            reports.append(analyze(f, name, mesh, cfg, use_orca))
    if not reports:
        return 3

    html_path = Path(args.report or "print-check-report.html").resolve()
    html_path.parent.mkdir(parents=True, exist_ok=True)
    json_path = Path(args.json_out).resolve() if args.json_out else html_path.with_suffix(".json")
    write_html(reports, cfg, html_path)
    slim = [{k: v for k, v in asdict(r).items() if k != "glb_b64"} for r in reports]
    for r in slim:
        for f in r["findings"]:
            f.pop("svg", None)
    json_path.write_text(json.dumps({"config": cfg, "parts": slim}, indent=2), encoding="utf-8")

    worst = 0
    print()
    for r in reports:
        worst = max(worst, SEVERITY_ORDER[r.status])
        counts = {s: sum(1 for f in r.findings if f["severity"] == s) for s in ("fail", "warn", "info")}
        orca = r.orca["status"] if r.orca else "skipped"
        print(f"{r.status.upper():5} {r.name}: {counts['fail']} fail, {counts['warn']} warn, "
              f"{counts['info']} info; orca {orca}")
        for f in r.findings:
            if f["severity"] in ("fail", "warn"):
                print(f"      [{f['severity']}] {f['title']}: {_metric(Finding(**f))} "
                      f"at Z {f['z_min']:g}-{f['z_max']:g} (X,Y {f['location'][0]:g},{f['location'][1]:g})")
        if r.orca and r.orca.get("note"):
            print(f"      orca: {r.orca['note']}")
    print(f"\nHTML report: {html_path}\nJSON report: {json_path}")
    return worst


if __name__ == "__main__":
    sys.exit(main())
