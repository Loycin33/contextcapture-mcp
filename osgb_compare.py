"""Slow second implementation of the XY projection check for a finished audit."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import time

import shapely as sh

from osgb_decode import load_part


def compare(directory: Path):
    start = time.monotonic()
    scene = json.loads((directory / 'scene.json').read_text(encoding='utf-8'))
    audit = json.loads((directory / 'audit.json').read_text(encoding='utf-8'))

    def direct(tile):
        parts = []
        for part in tile['leaf']:
            data, indices = load_part(directory, part)
            triangles = sh.polygons(data[indices, :2].astype('f8'))
            parts.append(sh.union_all(triangles[sh.area(triangles) > 0]))
        return tile['tile'], sh.union_all(parts)

    with ThreadPoolExecutor(max_workers=2) as pool:
        polygons = dict(pool.map(direct, [t for t in scene['tiles'] if t['leaf']]))
    site = sh.union_all(list(polygons.values()))
    gaps = [polygons[a].distance(polygons[b]) for a, b in (p['tiles'] for p in audit['adjacent_tiles'])]
    # Interior rings include islands. Subtract site geometry from the enclosing box
    # so an island inside a hole is excluded from its uncovered area.
    extent = sh.box(*site.bounds).buffer(1)
    holes = sorted(p.area for p in sh.get_parts(extent.difference(site))
                   if not p.intersects(extent.boundary) and p.area > audit['sliver_area_cutoff'])
    expected = sorted(h['area'] for h in audit['holes'])
    diffs = [abs(h-k) for h, k in zip(holes, expected)]
    areas = [abs(t['projected_area'] - polygons[t['tile']].area) for t in audit['tile_metrics']]
    distances = [abs(g-p['xy_distance']) for g, p in zip(gaps, audit['adjacent_tiles'])]
    max_area = max([*areas, *diffs, abs(site.area-audit['projected_area'])])
    max_distance = max(distances, default=0.)
    return dict(scope='Direct GEOS union on the same decoded mesh cache',
                area=site.area, holes=len(holes), adjacent_pairs=len(gaps),
                max_area_error=max_area, max_distance_error=max_distance,
                elapsed_seconds=round(time.monotonic()-start, 3),
                consistent=len(holes)==len(expected) and max_area <= 1e-6 and max_distance <= 1e-7)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    result = compare(parser.parse_args().directory)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result['consistent'] else 1)
