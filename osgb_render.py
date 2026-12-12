"""CPU triangle rasterization of terminal OSGB textures and tile-overlap sampling."""
from __future__ import annotations

from itertools import product
import math
import numpy as np
from numba import njit
from PIL import Image, ImageDraw, ImageFont
import shapely as sh

from osgb_decode import load_part


@njit
def _raster(points, uv, indices, texture, depth, rgb):
    """Orthographic Z buffer with bilinear sampling and OSG bottom-left UVs."""
    rows, cols = depth.shape
    th, tw, _ = texture.shape
    for i, j, k in indices:
        ax, ay, az = points[i]
        bx, by, bz = points[j]
        cx, cy, cz = points[k]
        det = (by-cy)*(ax-cx) + (cx-bx)*(ay-cy)
        if det == 0:
            continue
        x0 = max(0, math.ceil(min(ax, bx, cx)))
        x1 = min(cols - 1, math.floor(max(ax, bx, cx)))
        y0 = max(0, math.ceil(min(ay, by, cy)))
        y1 = min(rows - 1, math.floor(max(ay, by, cy)))
        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                a = ((by-cy)*(x-cx) + (cx-bx)*(y-cy)) / det
                b = ((cy-ay)*(x-cx) + (ax-cx)*(y-cy)) / det
                c = 1. - a - b
                if min(a, b, c) < -1e-10:
                    continue
                z = a*az + b*bz + c*cz
                if z <= depth[y, x]:
                    continue
                depth[y, x] = z
                u = a*uv[i, 0] + b*uv[j, 0] + c*uv[k, 0]
                v = a*uv[i, 1] + b*uv[j, 1] + c*uv[k, 1]
                s = max(0., min(tw-1., u*tw-.5))
                t = max(0., min(th-1., (1.-v)*th-.5))
                u0, v0 = int(s), int(t)
                u1, v1 = min(tw-1, u0+1), min(th-1, v0+1)
                l, m = s-u0, t-v0
                for ch in range(3):
                    first = texture[v0, u0, ch]*(1.-l) + texture[v0, u1, ch]*l
                    last = texture[v1, u0, ch]*(1.-l) + texture[v1, u1, ch]*l
                    rgb[y, x, ch] = round(first*(1.-m) + last*m)


def _corners(bounds):
    return np.array(list(product(*zip(*bounds))))


def _frame(xy, long_side):
    """Dimension the raster from relative spans before translating its origin."""
    span = np.ptp(xy, axis=0)
    extent = float(span.max())
    if not math.isfinite(extent) or extent <= 0 or long_side <= 64:
        raise ValueError('Degenerate view extent')
    step = extent / (long_side - 64)
    # The longest normalized span is exactly 1. Subtracting the padded
    # origin first can round above an integer, adding a spurious pixel.
    width, height = np.ceil(span / extent * (long_side - 64)).astype(int) + 64
    return xy.min(axis=0) - 32 * step, step, int(width), int(height)


def _view(scene, dest, long_side, tilted=False):
    if tilted:
        camera = np.array([.85, -.95, 1.1])
        camera /= np.linalg.norm(camera)
        right = np.cross([0, 0, 1], camera)
        right /= np.linalg.norm(right)
        axes = np.column_stack((right, np.cross(right, camera), camera))
    else:
        axes = np.diag([1., -1., 1.])
    corners = _corners(scene['bounds']) @ axes
    start, step, width, height = _frame(corners[:, :2], long_side)
    image = np.empty((height, width, 3), dtype='u1')
    image[:] = [16, 25, 34]
    depth = np.full((height, width), -np.inf, dtype='f4')
    grids = {}
    for tile in scene['tiles']:
        if not tile['leaf']:
            continue
        projected = ((_corners(tile['bounds']) @ axes)[:, :2] - start) / step
        x0, y0 = np.floor(projected.min(axis=0)).astype(int)
        x1, y1 = np.ceil(projected.max(axis=0)).astype(int) + 1
        zbuf = np.full((y1-y0, x1-x0), -np.inf, dtype='f4')
        rgb = np.zeros((y1-y0, x1-x0, 3), dtype='u1')
        for part in tile['leaf']:
            data, indices = load_part(dest, part)
            with Image.open(dest / part['texture']) as texture:
                pixels = np.asarray(texture.convert('RGB'))
            points = data[:, :3] @ axes
            points[:, :2] = (points[:, :2] - start) / step - [x0, y0]
            _raster(points, data[:, 3:], indices, pixels, zbuf, rgb)
        current = depth[y0:y1, x0:x1]
        visible = zbuf > current
        current[visible] = zbuf[visible]
        image[y0:y1, x0:x1][visible] = rgb[visible]
        if not tilted:
            grids[tile['tile']] = (x0, y0, x1, y1, zbuf)
    if not np.isfinite(depth).any():
        raise ValueError('No triangles intersected the view')
    return Image.fromarray(image), start, step, grids


def _overlap_samples(pairs, grids, start, step):
    for pair in pairs:
        a, b = (grids[name] for name in pair['tiles'])
        x0, y0 = max(a[0], b[0]), max(a[1], b[1])
        x1, y1 = min(a[2], b[2]), min(a[3], b[3])
        pair['z_samples'] = 0
        if x0 >= x1 or y0 >= y1:
            continue
        z1, z2 = (grid[4][y0-grid[1]:y1-grid[1], x0-grid[0]:x1-grid[0]] for grid in (a, b))
        valid = np.isfinite(z1) & np.isfinite(z2)
        if not valid.any():
            continue
        dz = np.abs(z1[valid] - z2[valid])
        m = int(dz.argmax())
        y, x = np.nonzero(valid)
        point = start + np.array([x0+x[m], y0+y[m]]) * step
        pair.update(z_samples=len(dz), z_abs_median=float(np.median(dz)),
                    z_abs_p95=float(np.percentile(dz, 95)), z_abs_max=float(dz[m]),
                    z_max_xy=[float(point[0]), -float(point[1])])
        if pair['z_abs_p95'] > step * 3:
            pair['flag_for_visual_review'] = True


def _map(image, start, step, polygons, holes, record):
    """Highlight exact hole contours, discontinuous pairs, extreme overlap deltas."""
    image = image.copy()
    image.thumbnail((2304, 2304), Image.Resampling.LANCZOS)
    scale = max(image.size) / record['preview']['long_side']
    draw = ImageDraw.Draw(image, 'RGBA')
    font = ImageFont.load_default(size=19)

    def pixel(loc):
        x, y = loc[:2]
        return ((x - start[0]) / step * scale, (-y - start[1]) / step * scale)

    def badge(x, y, text, color):
        w = draw.textlength(text, font=font) + 16
        x = min(max(x, w/2+2), image.width-w/2-2)
        y = min(max(y, 17), image.height-17)
        draw.rounded_rectangle((x-w/2, y-15, x+w/2, y+15), 5, (10, 24, 34, 226), color, 1)
        draw.text((x, y), text, fill=color, font=font, anchor='mm')

    for blank in record.get('empty_diagnostics', []):
        if 'estimated_xy' in blank:
            x, y = pixel(blank['estimated_xy'])
            radius = blank['nominal_size'] * .5 * scale / step
            draw.rectangle((x-radius, y-radius, x+radius, y+radius), (245, 177, 88, 18),
                           '#f3b253', 2)
            badge(x, y, 'EMPTY*  ' + blank['tile'].removeprefix('Tile_'), '#ffc56e')
    for name, poly in polygons.items():
        for fragment in sh.get_parts(poly):
            draw.line([pixel(p) for p in fragment.exterior.coords], (101, 234, 227, 195), 2)
    for hole in holes:
        draw.polygon([pixel(p) for p in hole.exterior.coords], (255, 156, 47, 175), '#ffe2a8', 2)
    for name, poly in polygons.items():
        p = poly.representative_point()
        badge(*pixel((p.x, p.y)), name.removeprefix('Tile_'), '#83fff5')
    for gap in record['adjacent_tiles']:
        if gap.get('nearest_xy'):
            a, b = map(pixel, gap['nearest_xy'])
            draw.line([a, b], '#ff4464', 6)
            badge(a[0]-64, (a[1]+b[1])/2, f"{gap['xy_distance']:.2f}", '#ff9aa9')
        elif gap['flag_for_visual_review'] and gap.get('z_max_xy'):
            x, y = pixel(gap['z_max_xy'])
            draw.ellipse([x-9, y-9, x+9, y+9], '#ee62cf', '#ffffff', 2)
    for hole in record['holes'][:8]:
        x, y = pixel(hole['xy'])
        draw.line([x, y, x+40, y-32], '#ffbf64', 2)
        badge(x+59, y-38, hole['id'], '#ffcd83')
    return image


def render(scene, dest, leaf):
    record, _, polygons, holes = leaf
    image, start, step, grids = _view(scene, dest, long_side=4096)
    record['preview'] = {
        'long_side': max(image.size), 'size': list(image.size), 'xy_step': step,
        'top_left_xy': [float(start[0]), -float(start[1])], 'axis': '+X right, +Y up'
    }
    _overlap_samples(record['adjacent_tiles'], grids, start, step)
    image.save(dest / 'preview.png')
    _map(image, start, step, polygons, holes, record).save(dest / 'issues.png')
    del grids, image
    oblique, *_ = _view(scene, dest, long_side=3200, tilted=True)
    oblique.save(dest / 'oblique.png')
