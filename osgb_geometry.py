"""Continuous XY coverage and mesh checks at two independent cuts of a PagedLOD tree."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import re

import numpy as np
import shapely as sh

from osgb_decode import load_part


def _weld(points):
    """Exact bitwise weld. Only signed zeros are normalized, no snap tolerance."""
    xyz = np.array(points, dtype='<f4', order='C', copy=True)
    xyz[xyz == 0] = 0
    keys = xyz.view(f'V{xyz.strides[0]}').ravel()
    _, first, ids = np.unique(keys, return_index=True, return_inverse=True)
    return xyz[first], ids.astype(np.uint32)


def _halfedges(faces):
    start, end = faces.ravel().astype('u8'), np.roll(faces, -1, axis=1).ravel().astype('u8')
    return (start << 32) | end, (end << 32) | start


def footprint(vertices, indices):
    """Union of nonzero XY triangles, including overlapping and reversed surfaces.

    An edge with triangles on both sides cannot bound the union. Remove exactly
    matched opposite half-edges, node the remaining segments at crossings and
    test the interior of each resulting region against the original triangles.
    This avoids dissolving millions of adjacent polygons individually.
    """
    xy, ids = _weld(vertices[:, :2])
    xy = xy.astype('f8')
    faces = ids[indices]
    a, b, c = xy[faces].transpose(1, 0, 2)
    u, v = (b - a).T
    s, t = (c - a).T
    area2 = u * t - v * s
    faces[area2 < 0] = faces[area2 < 0, ::-1]
    faces = faces[area2 != 0]
    triangles = sh.polygons(xy[faces])
    if len(faces) < 3000:
        return sh.union_all(triangles)
    forward, reverse = _halfedges(faces)
    exposed = np.unique(forward[~np.isin(reverse, forward)])
    segments = xy[np.column_stack((exposed >> 32, exposed & 0xFFFFFFFF))]
    lines = sh.get_parts(sh.node(sh.multilinestrings(segments)))
    regions = sh.get_parts(sh.polygonize(lines))
    covered, _ = sh.STRtree(triangles).query(sh.point_on_surface(regions), predicate='intersects')
    result = sh.union_all(regions[np.unique(covered)])
    if not result.is_valid or result.is_empty:
        raise ValueError('Failed to recover the projected coverage boundary')
    return result


def _tile(dest, tile, level):
    parts = tile[level]
    if not parts:
        return None
    polygons, xyz, faces = [], [], []
    offset = 0
    for part in parts:
        data, idx = load_part(dest, part)
        polygons.append(footprint(data, idx))
        xyz.append(data[:, :3])
        faces.append(idx + offset)
        offset += len(data)
    coords, weld = _weld(np.concatenate(xyz))
    indices = weld[np.concatenate(faces)]
    a, b, c = coords[indices].astype('f8').transpose(1, 0, 2)
    area = np.linalg.norm(np.cross(b - a, c - a), axis=1) / 2
    good = area > 0
    fw, rv = _halfedges(indices[good])
    _, counts = np.unique(np.minimum(fw, rv), return_counts=True)
    poly = sh.union_all(polygons)
    summary = {
        'tile': tile['tile'], 'faces': len(indices), 'vertices': offset,
        'unique_xyz': len(coords), 'degenerate_faces': int((~good).sum()),
        'boundary_edges': int((counts == 1).sum()), 'nonmanifold_edges': int((counts > 2).sum()),
        'surface_area': float(area.sum()), 'projected_area': poly.area, 'textures': len(parts),
        'uv_outside': sum(p['uv_outside'] for p in parts),
        'depth': [min(p['depth'] for p in parts), max(p['depth'] for p in parts)]
    }
    # _weld sorts the XYZ byte keys, giving a canonical winding-independent
    # key for each face even across texture charts, page and tile boundaries.
    keys = coords[np.sort(indices[good], axis=1)].reshape(-1, 9).view('V36').ravel()
    return summary, poly, keys


def _holes(coverage):
    if coverage.is_empty or not coverage.is_valid:
        raise ValueError('Empty or invalid site projection')
    x0, y0, x1, y1 = coverage.bounds
    pad = max(x1-x0, y1-y0) * .01
    extent = sh.box(x0-pad, y0-pad, x1+pad, y1+pad)
    components = sh.get_parts(extent.difference(coverage))
    voids = components[~sh.intersects(components, extent.boundary)]
    # Ignore floating point slivers smaller than 1e-14 of the site bounding box.
    epsilon = (x1-x0) * (y1-y0) * 1e-14
    holes = sorted((g for g in voids if g.area > epsilon), key=lambda x: -x.area)
    return holes, len(voids), epsilon


def neighbors(polygons):
    grid = {}
    for name in polygons:
        match = re.fullmatch(r'Tile_([+-]?\d+)_([+-]?\d+)', name)
        if match:
            grid[tuple(map(int, match.groups()))] = name
    pairs = []
    for (x, y), name in sorted(grid.items()):
        for axis, key in enumerate(((x+1, y), (x, y+1))):
            if key not in grid:
                continue
            other = grid[key]
            a, b = polygons[name], polygons[other]
            distance = a.distance(b)
            pair = {'tiles': [name, other], 'normal_axis': axis,
                    'xy_distance': distance, 'overlap_area': a.intersection(b).area,
                    'flag_for_visual_review': bool(distance > 0)}
            if distance > 0:
                pair['nearest_xy'] = sh.get_coordinates(sh.shortest_line(a, b)).tolist()
            pairs.append(pair)
    return pairs


def analyze(scene, dest, level):
    metrics, polygons, keys = [], {}, []
    with ThreadPoolExecutor(max_workers=2) as pool:
        for item in pool.map(lambda tile: _tile(dest, tile, level), scene['tiles']):
            if item is None:
                continue
            stats, coverage, face_keys = item
            if coverage.is_empty:
                raise ValueError(f"{stats['tile']}: no nonvertical projected faces")
            metrics.append(stats)
            polygons[stats['tile']] = coverage
            keys.append(face_keys)
    if not polygons:
        raise ValueError(f'No geometry in {level} cut')
    all_keys = np.concatenate(keys)
    keys.clear()
    all_keys.sort()
    equal = all_keys[1:] == all_keys[:-1]
    duplicates = int(equal.sum())
    examples = all_keys[np.flatnonzero(equal)[:12]].view('<f4').reshape(-1, 3, 3).mean(axis=1)
    union = sh.union_all(list(polygons.values()))
    holes, raw_count, epsilon = _holes(union)
    hole_records = []
    for i, hole in enumerate(holes, 1):
        center = hole.representative_point()
        hole_records.append({
            'id': f'H{i:04d}', 'area': hole.area, 'xy': [center.x, center.y],
            'bounds': list(hole.bounds),
            'tiles': [n for n, p in polygons.items() if hole.boundary.intersects(p)]
        })
    record = {
        'level': level, 'tiles': metrics,
        'projected_area': union.area, 'components': int(sh.get_num_geometries(union)),
        'covered_bounds': list(union.bounds), 'holes': hole_records,
        'raw_void_count': raw_count, 'sliver_area_cutoff': epsilon,
        'hole_area': sum(g.area for g in holes), 'hole_count': len(holes),
        'adjacent_tiles': neighbors(polygons), 'duplicate_faces': duplicates,
        'duplicate_examples_xyz': examples.tolist()
    }
    for key in ('vertices', 'faces', 'degenerate_faces', 'nonmanifold_edges',
                'boundary_edges', 'surface_area', 'textures', 'uv_outside'):
        record[key] = sum(tile[key] for tile in metrics)
    return record, union, polygons, holes


def compare_cuts(coarse, leaf):
    """Account for each coarse void. Remaining area may now connect to the exterior."""
    root_stats, _, _, root_holes = coarse
    _, coverage, _, high_holes = leaf
    if not root_holes:
        return
    tree = sh.STRtree(high_holes)
    for record, shape in zip(root_stats['holes'], root_holes):
        outside = shape.difference(coverage)
        record['uncovered_on_leaf'] = outside.area
        record['overlapping_leaf_holes'] = [
            f'H{i+1:04d}' for i in sorted(tree.query(shape))
            if high_holes[i].intersection(shape).area > root_stats['sliver_area_cutoff']
        ]
